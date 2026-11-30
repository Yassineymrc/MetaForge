"""Native ISO Base Media File Format / QuickTime container parser and lossless rewriter.

The media payload (``mdat``) is never loaded into memory and never altered: it is
stream-copied. When box sizes change, every absolute offset that refers into the
moved data is recalculated (``stco``, ``co64``, ``saio`` in ``moov``; ``tfhd``
base-data-offset and ``tfra`` for fragmented files). Unknown boxes are preserved
verbatim.
"""
from __future__ import annotations

import bisect
import hashlib
import itertools
import struct
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterator, Optional

from app.core.models import MalformedFile, UnsupportedOperation, Cancelled

CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"udta", b"edts", b"dinf", b"mvex",
              b"moof", b"traf", b"mfra", b"meco", b"ilst", b"meta", b"gmhd", b"tapt", b"clip", b"matt"}
XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
C2PA_UUID = bytes.fromhex("d8fec3d61b0e483c92975828877ec481")
KNOWN_UUIDS = {
    XMP_UUID: "XMP packet",
    C2PA_UUID: "C2PA / Content Credentials manifest",
    bytes.fromhex("55534d5421d24fcebb88695cfac9c740"): "Sony PSP USMT user media tags",
    bytes.fromhex("50524f4621d24fcebb88695cfac9c740"): "Sony PROF profile",
    bytes.fromhex("ffcc8263f8554a938814587a02521fdd"): "Spherical video (V1) metadata",
    bytes.fromhex("6d1d9b0542d544e680e2141daff757b2"): "tfxd (Smooth Streaming)",
    bytes.fromhex("a5d40b30e81411ddba2f0800200c9a66"): "Smooth Streaming manifest",
}
QT_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
MAX_BOXES = 50_000_000      # denial-of-service guard only; real files stay far below
MAX_DEPTH = 24
MAX_MOOV = 1 << 62           # bounded by available memory, not by a fixed cap
MAX_LOAD = 1 << 31           # metadata leaf boxes up to 2 GiB are loaded for editing
CHUNK = 4 * 1024 * 1024


def fourcc(b: bytes) -> str:
    return b.decode("latin-1")


class Box:
    __slots__ = ("type", "offset", "size", "hdr", "uuid", "children", "prefix", "suffix", "raw",
                 "parent", "ext", "new_payload", "is_new", "to_end")

    def __init__(self, typ: bytes, offset: Optional[int], size: int, hdr: int, uuid: Optional[bytes] = None,
                 ext: bool = False):
        self.type, self.offset, self.size, self.hdr, self.uuid, self.ext = typ, offset, size, hdr, uuid, ext
        self.children: Optional[list[Box]] = None
        self.prefix = b""
        self.suffix = b""
        self.raw: Optional[bytes] = None        # payload for loaded leaf boxes
        self.parent: Optional[Box] = None
        self.new_payload: Optional[bytes] = None  # replacement payload for top-level leaves
        self.is_new = False
        self.to_end = False                       # header says "extends to the end of the file" (size 0)

    # -- navigation -------------------------------------------------------------
    @property
    def name(self) -> str:
        return fourcc(self.type)

    def find(self, *types: bytes) -> Optional["Box"]:
        node: Optional[Box] = self
        for t in types:
            if node is None or node.children is None:
                return None
            node = next((c for c in node.children if c.type == t), None)
        return node

    def find_all(self, typ: bytes) -> list["Box"]:
        return [c for c in (self.children or []) if c.type == typ]

    def walk(self) -> Iterator["Box"]:
        yield self
        for c in self.children or []:
            yield from c.walk()

    def path(self) -> str:
        parts = []
        node: Optional[Box] = self
        while node is not None:
            label = node.name
            sibs = node.parent.children if node.parent is not None else None
            if sibs is not None:
                same = [s for s in sibs if s.type == node.type]
                if len(same) > 1:
                    label += f"[{same.index(node) + 1}]"
            parts.append(label)
            node = node.parent
        return "/" + "/".join(reversed(parts))

    @property
    def payload_offset(self) -> Optional[int]:
        return None if self.offset is None else self.offset + self.hdr

    @property
    def payload_size(self) -> int:
        return self.size - self.hdr


def _header_bytes(box: Box, payload_len: int) -> bytes:
    ulen = 16 if box.uuid else 0
    total = 8 + ulen + payload_len
    if box.ext or total > 0xFFFFFFFF:
        return struct.pack(">I4sQ", 1, box.type, total + 8) + (box.uuid or b"")
    return struct.pack(">I4s", total, box.type) + (box.uuid or b"")


def serialize(box: Box) -> bytes:
    if box.children is None:
        payload = box.new_payload if box.new_payload is not None else (box.raw or b"")
    else:
        payload = box.prefix + b"".join(serialize(c) for c in box.children) + box.suffix
    return _header_bytes(box, len(payload)) + payload


def make_box(typ: bytes, payload: bytes = b"", uuid: Optional[bytes] = None,
             children: Optional[list[Box]] = None, prefix: bytes = b"") -> Box:
    b = Box(typ, None, 0, 8 + (16 if uuid else 0), uuid)
    b.is_new = True
    if children is not None:
        b.children = children
        b.prefix = prefix
        for c in children:
            c.parent = b
    else:
        b.raw = payload
    return b


class _Counter:
    def __init__(self):
        self.n = 0

    def tick(self):
        self.n += 1
        if self.n > MAX_BOXES:
            raise MalformedFile("Too many boxes; file refused")


def _parse_children(buf: memoryview, base: int, start: int, end: int, parent: Box, depth: int,
                    counter: _Counter) -> None:
    """Parse child boxes of `parent` from buf[start:end]. `base` = absolute offset of buf[0]."""
    parent.children = []
    pos = start
    if depth > MAX_DEPTH:
        parent.suffix = bytes(buf[start:end])
        return
    while pos < end:
        if end - pos < 8:
            break
        size, typ = struct.unpack_from(">I4s", buf, pos)
        hdr, ext = 8, False
        if size == 1:
            if end - pos < 16:
                break
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr, ext = 16, True
        elif size == 0:
            # In a buffer a zero size means either "to end" or a QuickTime terminator.
            if typ == b"\x00\x00\x00\x00" or end - pos <= 8:
                break
            size = end - pos
        uuid = None
        if typ == b"uuid":
            if pos + hdr + 16 > end:
                break
            uuid = bytes(buf[pos + hdr:pos + hdr + 16])
            hdr += 16
        if size < hdr or pos + size > end:
            break
        counter.tick()
        box = Box(typ, base + pos, size, hdr, uuid, ext)
        box.parent = parent
        pstart, pend = pos + hdr, pos + size
        if typ in CONTAINERS and uuid is None:
            cstart = pstart
            if typ == b"meta":
                # ISO 'meta' is a FullBox; QuickTime 'meta' may not be.
                if pend - pstart >= 8 and bytes(buf[pstart + 4:pstart + 8]) in (b"hdlr", b"keys", b"ilst", b"free"):
                    cstart = pstart
                else:
                    cstart = min(pstart + 4, pend)
                    box.prefix = bytes(buf[pstart:cstart])
            _parse_children(buf, base, cstart, pend, box, depth + 1, counter)
        else:
            box.raw = bytes(buf[pstart:pend])
        parent.children.append(box)
        pos += size
    parent.suffix = bytes(buf[pos:end])


class Mp4File:
    """Parsed top-level view of an ISO BMFF / QuickTime file."""

    def __init__(self, path: str):
        self.path = str(path)
        self.size = Path(path).stat().st_size
        self.top: list[Box] = []
        self.trailing: tuple[int, int] = (self.size, self.size)   # unparsable tail range
        self.warnings: list[str] = []
        self.damaged = False
        self.relocations: list[tuple] = []
        self._parse()
        self.snapshot()

    # ------------------------------------------------------------------ parsing
    def _parse(self) -> None:
        counter = _Counter()
        with open(self.path, "rb") as f:
            pos = 0
            while pos < self.size:
                if self.size - pos < 8:
                    self.trailing = (pos, self.size)
                    self.warnings.append(f"{self.size - pos} trailing byte(s) after the last box at offset {pos}")
                    break
                f.seek(pos)
                head = f.read(32)
                size, typ = struct.unpack_from(">I4s", head, 0)
                hdr, ext, to_end = 8, False, False
                if size == 1:
                    if len(head) < 16:
                        self._damage(pos, "truncated extended-size header")
                        break
                    size = struct.unpack_from(">Q", head, 8)[0]
                    hdr, ext = 16, True
                elif size == 0:
                    size, to_end = self.size - pos, True
                uuid = None
                if typ == b"uuid":
                    uuid = head[hdr:hdr + 16]
                    hdr += 16
                if size < hdr or pos + size > self.size or not all(32 <= c < 127 or c == 0xA9 for c in typ):
                    self._tail(pos, f"invalid box header (type {typ!r}, size {size})")
                    break
                counter.tick()
                box = Box(typ, pos, size, hdr, uuid, ext)
                box.to_end = to_end
                if typ in (b"moov", b"moof", b"mfra", b"meta") and uuid is None:
                    if size > MAX_MOOV:
                        self.warnings.append(f"'{fourcc(typ)}' box is larger than {MAX_MOOV} bytes; not parsed")
                        self.damaged = True
                    else:
                        f.seek(pos)
                        data = f.read(size)
                        if len(data) != size:
                            self._damage(pos, "truncated box")
                            break
                        mv = memoryview(data)
                        cstart = hdr
                        if typ == b"meta":
                            cstart = hdr + 4
                            box.prefix = data[hdr:cstart]
                        _parse_children(mv, pos, cstart, size, box, 1, counter)
                elif typ != b"mdat" and size - hdr <= MAX_LOAD:
                    f.seek(pos + hdr)
                    box.raw = f.read(size - hdr)
                self.top.append(box)
                pos += size
        if not any(b.type == b"ftyp" for b in self.top) and not any(b.type in (b"moov", b"mdat") for b in self.top):
            self.damaged = True
            self.warnings.append("Not an ISO BMFF / QuickTime file (no ftyp, moov or mdat box)")
        if getattr(self, "tail_reason", "") and not self.damaged and self.trailing[1] > self.trailing[0]:
            moov = self.moov
            start = self.trailing[0]
            try:
                inside = any(off + size > start for trak in (moov.find_all(b"trak") if moov is not None else [])
                             if track_is_self_contained(trak) for off, size in chunk_ranges(trak))
            except (MalformedFile, struct.error):
                inside = True
            if inside:
                self.damaged = True
                self.warnings.append("Sample tables point into the unreadable end of the file (a truncated recording); "
                                     "native editing is refused to avoid damage")

    def _damage(self, pos: int, why: str) -> None:
        self.damaged = True
        self.trailing = (pos, self.size)
        self.warnings.append(f"Malformed container at offset {pos}: {why}")

    def _tail(self, pos: int, why: str) -> None:
        """What follows `pos` is not a box. With the movie structure complete in front of it, it is trailing data
        (padding, an appended blob) that is copied verbatim; only a file whose tables point into it is damaged."""
        self.trailing = (pos, self.size)
        self.tail_reason = why
        if not any(b.type == b"moov" for b in self.top):
            self.damaged = True
            self.warnings.append(f"Malformed container at offset {pos}: {why}")
            return
        self.warnings.append(f"{self.size - pos} bytes after the last box at offset {pos} are not a box ({why}); "
                             "they are kept unchanged")

    # ---------------------------------------------------------------- accessors
    @property
    def moov(self) -> Optional[Box]:
        return next((b for b in self.top if b.type == b"moov"), None)

    @property
    def fragmented(self) -> bool:
        return any(b.type == b"moof" for b in self.top)

    def all_boxes(self) -> Iterator[Box]:
        for b in self.top:
            yield from b.walk()

    def top_path(self, box: Box) -> str:
        same = [b for b in self.top if b.type == box.type]
        return "/" + box.name + (f"[{same.index(box) + 1}]" if len(same) > 1 else "")

    def box_path(self, box: Box) -> str:
        node = box
        while node.parent is not None:
            node = node.parent
        tp = self.top_path(node) if node in self.top else "/" + node.name
        sub = box.path()
        first = sub.split("/")[1]
        return tp + sub[len(first) + 1:]

    def brands(self) -> tuple[str, list[str]]:
        ft = next((b for b in self.top if b.type == b"ftyp"), None)
        if ft is None or not ft.raw or len(ft.raw) < 8:
            return "", []
        major = ft.raw[:4].decode("latin-1")
        compat = [ft.raw[i:i + 4].decode("latin-1") for i in range(8, len(ft.raw) - 3, 4)]
        return major, compat

    # ------------------------------------------------------------------ editing
    def remove(self, box: Box) -> None:
        if box.parent is not None:
            if any(c is box for c in box.parent.children):
                box.parent.children = [c for c in box.parent.children if c is not box]
        elif box in self.top:
            if box.type in (b"mdat", b"moov", b"ftyp", b"moof"):
                raise UnsupportedOperation(f"Refusing to remove essential box '{box.name}'")
            self.top.remove(box)

    def add_top(self, box: Box) -> None:
        """Insert a new top-level box at the safest position."""
        if self.fragmented:
            moov = self.moov
            idx = self.top.index(moov) + 1 if moov is not None else len(self.top)
            self.top.insert(idx, box)
        else:
            self.top.append(box)

    # ------------------------------------------------------------------ writing
    _OFFSET_BOXES = (b"stco", b"co64", b"saio", b"iloc", b"tfhd", b"trun", b"tfra")

    def _capture_originals(self) -> None:
        """Remember the untouched bytes of every offset-bearing box (patching is always done from these)."""
        if hasattr(self, "_orig_raw"):
            return
        self._orig_raw: dict[int, tuple[Box, bytes, bytes]] = {}
        for top in self.top:
            if top.children is not None:
                for box in top.walk():
                    if box.type in self._OFFSET_BOXES and box.raw is not None:
                        self._orig_raw[id(box)] = (box, box.type, box.raw)
            elif top.type == b"sidx" and top.raw is not None and top.offset is not None:
                self._orig_raw[id(top)] = (top, top.type, top.raw)

    def _restore_originals(self) -> None:
        for box, typ, raw in self._orig_raw.values():
            if box.type == b"sidx":
                box.new_payload = None
            else:
                box.raw = raw

    def write(self, dst: str, progress: Optional[Callable[[int, int], None]] = None,
              cancel: Optional[Callable[[], bool]] = None) -> list[str]:
        """Write the (possibly modified) file to `dst`. Returns structural change notes."""
        if self.damaged:
            raise UnsupportedOperation("The container is malformed; native editing is refused to avoid damage")
        notes: list[str] = []
        self._capture_originals()
        layout: list[tuple[Box, int]] = []
        rendered: dict[int, bytes] = {}
        shifted = upgraded = False
        pos = 0
        for _attempt in range(8):
            self._restore_originals()
            notes = []
            sizes = {id(b): len(serialize(b)) for b in self.top
                     if b.children is not None or b.is_new or b.new_payload is not None}
            ranges, layout, pos = [], [], 0
            custom: dict[int, tuple[bytes, list[tuple[int, int]]]] = {}
            cuts = self.cut_ranges()
            for n, b in enumerate(self.top):
                stream_copied = b.offset is not None and not b.is_new and id(b) not in sizes
                segs = self._kept_segments(b, cuts) if stream_copied and b.type == b"mdat" else None
                if segs is None and stream_copied and b.to_end and n != len(self.top) - 1:
                    segs = [(b.offset + b.hdr, b.offset + b.size)]      # "to end of file" no longer holds
                if segs is not None:
                    # media box written with a new header: only the kept segments of its payload are copied
                    payload = sum(e - s for s, e in segs)
                    head = struct.pack(">I4sQ", 1, b.type, payload + 16) if b.ext or payload + 8 > 0xFFFFFFFF \
                        else struct.pack(">I4s", payload + 8, b.type)
                    custom[id(b)] = (head, segs)
                    ranges.append((b.offset, b.offset + b.hdr, pos))
                    p = pos + len(head)
                    for s, e in segs:
                        ranges.append((s, e, p))
                        p += e - s
                    sizes[id(b)] = p - pos
                elif b.offset is not None and not b.is_new:
                    ranges.append((b.offset, b.offset + b.size, pos))
                layout.append((b, pos))
                pos += sizes.get(id(b), b.size)
            ranges.sort()
            starts = [r[0] for r in ranges]
            total_new = pos

            def delta_for(off: int, _r=ranges, _s=starts) -> Optional[int]:
                i = bisect.bisect_right(_s, off) - 1
                if i < 0 or off >= _r[i][1]:
                    return None
                return _r[i][2] - _r[i][0]

            def map_point(off: int, _r=ranges, _s=starts, _t=total_new) -> int:
                """New position of an old boundary (start of a box, or a point inside a surviving box)."""
                i = bisect.bisect_right(_s, off) - 1
                if i >= 0 and off < _r[i][1]:
                    return off + _r[i][2] - _r[i][0]
                j = bisect.bisect_left(_s, off)
                return _r[j][2] if j < len(_r) else _t

            shifted = any(n != s for s, _e, n in ranges)
            self.last_delta_for = delta_for
            newpos = {id(b): n for b, n in layout}
            self.last_newpos = newpos
            overflow = self._patch_offsets(delta_for, map_point, newpos, notes) if shifted else []
            if not overflow:
                # items whose data moved into a newly appended box get their final location now
                for iloc, item_id, box, setter in self.relocations:
                    iloc.raw = setter(iloc.raw, item_id, newpos[id(box)] + box.hdr, None)
                break
            for box in overflow:                       # 32-bit chunk offsets no longer fit: upgrade to co64
                _b, _t, raw = self._orig_raw[id(box)]
                n = struct.unpack_from(">I", raw, 4)[0]
                wide = raw[:8] + struct.pack(">%dQ" % n, *struct.unpack_from(">%dI" % n, raw, 8))
                box.type = b"co64"
                self._orig_raw[id(box)] = (box, b"co64", wide)
            upgraded = True
            notes = []
        else:
            raise UnsupportedOperation("Container layout did not converge")
        for b in self.top:
            if id(b) not in custom and (b.children is not None or b.is_new or b.new_payload is not None):
                rendered[id(b)] = serialize(b)
        if upgraded:
            notes.append("Chunk offset table upgraded from 32-bit (stco) to 64-bit (co64) because offsets exceed 4 GiB")
        overlays = self._overlays()
        total = pos + (self.trailing[1] - self.trailing[0])
        done = 0
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            for b, _ in layout:
                if id(b) in custom:
                    head, segs = custom[id(b)]
                    out.write(head)
                    done += len(head)
                    for s, e in segs:
                        done = self._copy(src, out, s, e - s, overlays, done, total, progress, cancel)
                elif id(b) in rendered:
                    out.write(rendered[id(b)])
                    done += len(rendered[id(b)])
                else:
                    done = self._copy(src, out, b.offset, b.size, overlays, done, total, progress, cancel)
            if self.trailing[1] > self.trailing[0]:
                done = self._copy(src, out, self.trailing[0], self.trailing[1] - self.trailing[0], [], done, total,
                                  progress, cancel)
            out.flush()
        if shifted:
            notes.append("Box sizes changed: media data was relocated inside the container (bytes unchanged)")
        if cuts:
            notes.append(f"{sum(e - s for s, e in cuts)} bytes of unreferenced media data were cut out of the file; "
                         "every offset of the remaining data was recalculated")
        return notes

    # -- cuts: byte ranges of the media data that are physically removed (the file gets smaller)
    def add_cut(self, start: int, end: int) -> None:
        if not hasattr(self, "_cut_list"):
            self._cut_list: list[tuple[int, int]] = []
        if end > start:
            self._cut_list.append((start, end))

    def cut_ranges(self) -> list[tuple[int, int]]:
        """Merged cut ranges, clipped to the payload of the 'mdat' boxes."""
        out: list[tuple[int, int]] = []
        wanted = sorted(getattr(self, "_cut_list", []))
        if not wanted:
            return out
        for b in self.top:
            if b.type != b"mdat" or b.offset is None:
                continue
            lo, hi = b.offset + b.hdr, b.offset + b.size
            for s, e in wanted:
                s, e = max(s, lo), min(e, hi)
                if s >= e:
                    continue
                if out and s <= out[-1][1]:
                    out[-1] = (out[-1][0], max(out[-1][1], e))
                else:
                    out.append((s, e))
        return out

    @staticmethod
    def _kept_segments(b: Box, cuts: list[tuple[int, int]]) -> Optional[list[tuple[int, int]]]:
        """Payload segments of a media box that survive the cuts; None when no cut touches the box."""
        lo, hi = b.offset + b.hdr, b.offset + b.size
        mine = [(s, e) for s, e in cuts if s < hi and e > lo]
        if not mine:
            return None
        segs, cur = [], lo
        for s, e in mine:
            if s > cur:
                segs.append((cur, s))
            cur = max(cur, e)
        if cur < hi:
            segs.append((cur, hi))
        return segs

    # -- overlays: in-place byte replacements inside stream-copied regions (never changes sizes)
    def add_overlay(self, offset: int, data: Optional[bytes] = None, size: int = 0) -> None:
        """Replace bytes at absolute source `offset` with `data`, or zero-fill `size` bytes when data is None."""
        if not hasattr(self, "_overlay_list"):
            self._overlay_list: list[tuple[int, int, Optional[bytes]]] = []
        n = len(data) if data is not None else size
        if n > 0:
            self._overlay_list.append((offset, offset + n, data))

    def _overlays(self) -> list[tuple[int, int, Optional[bytes]]]:
        return sorted(getattr(self, "_overlay_list", []))

    def overlay_ranges(self) -> list[tuple[int, int]]:
        return [(s, e) for s, e, _d in self._overlays()]

    @staticmethod
    def _copy(src, out, offset: int, size: int, overlays: list, done: int, total: int, progress, cancel) -> int:
        src.seek(offset)
        remaining = size
        pos = offset
        ov_starts = [o[0] for o in overlays] if overlays else []
        while remaining > 0:
            if cancel and cancel():
                raise Cancelled("Operation cancelled")
            chunk = src.read(min(CHUNK, remaining))
            if not chunk:
                raise MalformedFile("Unexpected end of file while copying media data")
            if overlays:
                end = pos + len(chunk)
                i = max(bisect.bisect_right(ov_starts, pos) - 1, 0)
                ba = None
                while i < len(overlays) and overlays[i][0] < end:
                    s0, e0, data = overlays[i]
                    lo, hi = max(s0, pos), min(e0, end)
                    if lo < hi:
                        if ba is None:
                            ba = bytearray(chunk)
                        ba[lo - pos:hi - pos] = data[lo - s0:hi - s0] if data is not None else bytes(hi - lo)
                    i += 1
                if ba is not None:
                    chunk = bytes(ba)
            out.write(chunk)
            remaining -= len(chunk)
            pos += len(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
        return done

    def _patch_offsets(self, delta_for, map_point, newpos: dict, notes: list[str]) -> list[Box]:
        """Recalculate every absolute offset after a layout change. Returns stco boxes that overflowed."""
        changed = orphan = frag = items = 0
        overflow: list[Box] = []
        for box, typ, raw in list(self._orig_raw.values()):
            if box.type in (b"stco", b"co64") and len(raw) >= 8:
                n = struct.unpack_from(">I", raw, 4)[0]
                wide = box.type == b"co64"
                fmt, width, limit = (">%dQ", 8, 2 ** 64 - 1) if wide else (">%dI", 4, 0xFFFFFFFF)
                if 8 + n * width > len(raw):
                    raise MalformedFile("Corrupt chunk offset table")
                vals = list(struct.unpack_from(fmt % n, raw, 8))
                too_big = False
                for i, v in enumerate(vals):
                    d = delta_for(v)
                    if d is None:
                        orphan += 1
                    elif d:
                        vals[i] = v + d
                        changed += 1
                        too_big |= vals[i] > limit or vals[i] < 0
                if too_big:
                    if wide:
                        raise UnsupportedOperation("Chunk offset exceeds 64 bits")
                    overflow.append(box)
                    continue
                box.raw = raw[:8] + struct.pack(fmt % n, *vals) + raw[8 + n * width:]
            elif box.type == b"saio" and len(raw) >= 8 and self._in_moov(box):
                ver, flags = raw[0], int.from_bytes(raw[1:4], "big")
                p = 4 + (8 if flags & 1 else 0)
                n = struct.unpack_from(">I", raw, p)[0]
                p += 4
                width = 8 if ver == 1 else 4
                ba = bytearray(raw)
                for i in range(n):
                    o = p + i * width
                    if o + width > len(ba):
                        break
                    v = int.from_bytes(ba[o:o + width], "big")
                    d = delta_for(v)
                    if d:
                        if v + d >= 1 << (8 * width):
                            raise UnsupportedOperation("Auxiliary-information offset overflows its field")
                        ba[o:o + width] = (v + d).to_bytes(width, "big")
                        changed += 1
                box.raw = bytes(ba)
            elif box.type == b"iloc":
                box.raw, n = _patch_iloc(raw, delta_for)
                items += n
            elif box.type == b"tfra" and len(raw) >= 16:
                ver = raw[0]
                lens = struct.unpack_from(">I", raw, 8)[0]
                l_traf, l_trun, l_samp = ((lens >> 4) & 3) + 1, ((lens >> 2) & 3) + 1, (lens & 3) + 1
                n = struct.unpack_from(">I", raw, 12)[0]
                w = 8 if ver == 1 else 4
                ba = bytearray(raw)
                p = 16
                for _ in range(n):
                    if p + 2 * w + l_traf + l_trun + l_samp > len(ba):
                        break
                    v = int.from_bytes(ba[p + w:p + 2 * w], "big")
                    nv = map_point(v)
                    if nv != v:
                        if nv >= 1 << (8 * w):
                            raise UnsupportedOperation("Fragment random-access offset overflows 32 bits")
                        ba[p + w:p + 2 * w] = nv.to_bytes(w, "big")
                        frag += 1
                    p += 2 * w + l_traf + l_trun + l_samp
                box.raw = bytes(ba)
            elif box.type == b"sidx" and len(raw) >= 24:
                ver = raw[0]
                p = 12 + (16 if ver else 8)
                first = struct.unpack_from(">Q" if ver else ">I", raw, p - (8 if ver else 4))[0]
                count = struct.unpack_from(">H", raw, p + 2)[0]
                old_end = box.offset + box.size
                new_end = newpos[id(box)] + box.size
                ba = bytearray(raw)
                cur = old_end + first
                nfirst = map_point(cur) - new_end
                struct.pack_into(">Q" if ver else ">I", ba, p - (8 if ver else 4), nfirst)
                q = p + 4
                for _ in range(count):
                    if q + 12 > len(ba):
                        break
                    word = struct.unpack_from(">I", ba, q)[0]
                    size = word & 0x7FFFFFFF
                    nsize = map_point(cur + size) - map_point(cur)
                    if nsize != size:
                        struct.pack_into(">I", ba, q, (word & 0x80000000) | nsize)
                        frag += 1
                    cur += size
                    q += 12
                if bytes(ba) != raw:
                    box.new_payload = bytes(ba)
                    frag += nfirst != first
        # movie fragments: base offsets and data offsets
        for top in self.top:
            if top.type != b"moof" or top.offset is None or top.children is None:
                continue
            m_old, m_new = top.offset, newpos[id(top)]
            first_traf = True
            for traf in top.find_all(b"traf"):
                tfhd = traf.find(b"tfhd")
                if tfhd is None or id(tfhd) not in self._orig_raw:
                    continue
                raw = self._orig_raw[id(tfhd)][2]
                flags = int.from_bytes(raw[1:4], "big")
                implicit = False
                if flags & 0x1 and len(raw) >= 16:
                    base_old = struct.unpack_from(">Q", raw, 8)[0]
                    d = delta_for(base_old)
                    base_new = base_old + (d or 0)
                    if d:
                        tfhd.raw = raw[:8] + struct.pack(">Q", base_new) + raw[16:]
                        frag += 1
                elif flags & 0x020000 or first_traf:
                    base_old, base_new = m_old, m_new
                else:
                    implicit, base_old, base_new = True, 0, 0     # continues after the previous traf's data
                first_traf = False
                if implicit:
                    continue
                for saio in traf.find_all(b"saio"):
                    if id(saio) not in self._orig_raw:
                        continue
                    sraw = self._orig_raw[id(saio)][2]
                    p = 4 + (8 if int.from_bytes(sraw[1:4], "big") & 1 else 0)
                    if len(sraw) < p + 4:
                        continue
                    n = struct.unpack_from(">I", sraw, p)[0]
                    p += 4
                    w = 8 if sraw[0] == 1 else 4
                    edits = getattr(self, "moof_edits", {}).get(id(top), [])
                    ba = bytearray(sraw)
                    for i in range(n):
                        o = p + i * w
                        if o + w > len(ba):
                            break
                        target = base_old + int.from_bytes(ba[o:o + w], "big")
                        if m_old <= target < m_old + top.size:          # points into the fragment itself (senc)
                            moved = m_new + (target - m_old) + sum(dl for pt, dl in edits if pt <= target)
                        else:
                            d = delta_for(target)
                            if d is None:
                                continue
                            moved = target + d
                        value = moved - base_new
                        if value != target - base_old:
                            if not 0 <= value < 1 << (8 * w):
                                raise UnsupportedOperation("Auxiliary-information offset overflows its field")
                            ba[o:o + w] = value.to_bytes(w, "big")
                            frag += 1
                    saio.raw = bytes(ba)
                for trun in traf.find_all(b"trun"):
                    if id(trun) not in self._orig_raw:
                        continue
                    traw = self._orig_raw[id(trun)][2]
                    if not int.from_bytes(traw[1:4], "big") & 0x1 or len(traw) < 12:
                        continue
                    off = struct.unpack_from(">i", traw, 8)[0]
                    d = delta_for(base_old + off)
                    if d is None:
                        continue
                    noff = base_old + off + d - base_new
                    if noff != off:
                        if not -2 ** 31 <= noff < 2 ** 31:
                            raise UnsupportedOperation("Fragment data offset overflows 32 bits")
                        trun.raw = traw[:8] + struct.pack(">i", noff) + traw[12:]
                        frag += 1
        if changed:
            notes.append(f"Recalculated {changed} chunk offset(s) (stco/co64/saio) after container layout change")
        if frag:
            notes.append(f"Updated {frag} fragment offset reference(s) (sidx/tfhd/trun/tfra)")
        if items:
            notes.append(f"Updated {items} item location offset(s) (iloc)")
        if orphan:
            notes.append(f"{orphan} chunk offset(s) point outside any top-level box and were left unchanged")
        return overflow

    @staticmethod
    def _in_moov(box: Box) -> bool:
        node = box
        while node.parent is not None:
            node = node.parent
        return node.type == b"moov"

    @property
    def _orig_top(self) -> list[Box]:
        if not hasattr(self, "_orig_cache"):
            self._orig_cache = list(self.top)
        return self._orig_cache

    def snapshot(self) -> None:
        """Remember the original top-level layout (call before editing)."""
        self._orig_cache = list(self.top)

    def note_iloc_change(self, iloc: Box) -> None:
        """Keep the offset bookkeeping in sync when an item location box is edited after a write started."""
        if hasattr(self, "_orig_raw") and id(iloc) in self._orig_raw:
            self._orig_raw[id(iloc)] = (iloc, iloc.type, iloc.raw)

    def read_at(self, offset: int, size: int) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(offset)
            return f.read(size)

    # ------------------------------------------------------------------ hashing
    def mdat_sha256(self, cancel=None, exclude: Optional[list[tuple[int, int]]] = None) -> Optional[str]:
        """SHA-256 over the payload of every mdat box, skipping the absolute byte ranges in `exclude`."""
        mdats = [b for b in self.top if b.type == b"mdat"]
        if not mdats:
            return None
        ex = sorted(exclude or [])
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for b in mdats:
                segs, cur, end = [], b.offset + b.hdr, b.offset + b.size
                for s0, e0 in ex:
                    if e0 <= cur or s0 >= end:
                        continue
                    if s0 > cur:
                        segs.append((cur, s0))
                    cur = max(cur, e0)
                if cur < end:
                    segs.append((cur, end))
                for s0, e0 in segs:
                    f.seek(s0)
                    remaining = e0 - s0
                    while remaining > 0:
                        if cancel and cancel():
                            raise Cancelled("Operation cancelled")
                        chunk = f.read(min(CHUNK, remaining))
                        if not chunk:
                            break
                        h.update(chunk)
                        remaining -= len(chunk)
        return h.hexdigest()


# =========================================================================== helpers
def qt_time_to_iso(v: int) -> str:
    if v == 0:
        return "0 (not set)"
    try:
        return (QT_EPOCH + timedelta(seconds=v)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError:
        return f"{v} (out of range)"


def iso_to_qt_time(text: str) -> int:
    t = text.strip()
    if t in ("", "0", "0 (not set)"):
        return 0
    t = t.replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        raise UnsupportedOperation(f"'{text}' is not a valid ISO-8601 date/time (e.g. 2026-03-01T12:00:00Z)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    secs = int((dt - QT_EPOCH).total_seconds())
    if secs < 0:
        raise UnsupportedOperation("Date is before 1904 and cannot be stored in this container")
    return secs


_TIME_BOXES = (b"mvhd", b"tkhd", b"mdhd")


def get_times(box: Box) -> Optional[tuple[int, int]]:
    r = box.raw
    if box.type not in _TIME_BOXES or not r or len(r) < 12:
        return None
    if r[0] == 1:
        if len(r) < 20:
            return None
        return struct.unpack_from(">QQ", r, 4)
    return struct.unpack_from(">II", r, 4)


def set_time(box: Box, which: int, value: int) -> None:
    """which: 0 = creation, 1 = modification."""
    r = bytearray(box.raw)
    if r[0] == 0 and value > 0xFFFFFFFF:
        # version 0 stores 32-bit times (they end in 2040): switch the box to version 1 with 64-bit fields
        ctime, mtime = struct.unpack_from(">II", r, 4)
        if box.type == b"tkhd":                 # track id, reserved, duration
            track, reserved, duration = struct.unpack_from(">III", r, 12)
            body = struct.pack(">QQIIQ", ctime, mtime, track, reserved, 2 ** 64 - 1 if duration == 0xFFFFFFFF else duration)
        else:                                   # mvhd, mdhd: timescale, duration
            scale, duration = struct.unpack_from(">II", r, 12)
            body = struct.pack(">QQIQ", ctime, mtime, scale, 2 ** 64 - 1 if duration == 0xFFFFFFFF else duration)
        r = bytearray(b"\x01" + bytes(r[1:4]) + body + bytes(r[24 if box.type == b"tkhd" else 20:]))
    if r[0] == 1:
        struct.pack_into(">Q", r, 4 + 8 * which, value)
    else:
        struct.pack_into(">I", r, 4 + 4 * which, value)
    box.raw = bytes(r)


def hdlr_info(box: Box) -> Optional[dict]:
    r = box.raw
    if box.type != b"hdlr" or not r or len(r) < 24:
        return None
    comp_type, subtype, manu = r[4:8], r[8:12], r[12:16]
    name_raw = r[24:]
    style = "c"
    name = name_raw
    if name_raw and name_raw[0] == len(name_raw) - 1 and not name_raw.endswith(b"\x00"):
        style, name = "pascal", name_raw[1:]
    elif comp_type in (b"mhlr", b"dhlr") and name_raw and name_raw[0] <= len(name_raw) - 1 and name_raw[0] > 0 \
            and b"\x00" not in name_raw[1:1 + name_raw[0]]:
        style, name = "pascal", name_raw[1:1 + name_raw[0]]
    else:
        name = name_raw.split(b"\x00", 1)[0]
    return {"component_type": comp_type.decode("latin-1").strip("\x00"),
            "subtype": subtype.decode("latin-1"),
            "manufacturer": manu.decode("latin-1").strip("\x00"),
            "name": name.decode("utf-8", errors="replace"), "style": style}


def set_hdlr_name(box: Box, name: str) -> None:
    info = hdlr_info(box)
    if info is None:
        raise UnsupportedOperation("Not a valid hdlr box")
    data = name.encode("utf-8")
    if info["style"] == "pascal":
        if len(data) > 255:
            raise UnsupportedOperation("Handler name is too long (255 bytes max)")
        tail = bytes([len(data)]) + data
    else:
        tail = data + b"\x00"
    box.raw = box.raw[:24] + tail


def key_entries(keys: Optional[Box]) -> list[bytes]:
    """The entries of a 'keys' table exactly as stored (size, namespace, name)."""
    out: list[bytes] = []
    if keys is None or not keys.raw or len(keys.raw) < 8:
        return out
    n = struct.unpack_from(">I", keys.raw, 4)[0]
    p = 8
    for _ in range(n):
        if p + 8 > len(keys.raw):
            break
        size = struct.unpack_from(">I", keys.raw, p)[0]
        if size < 8 or p + size > len(keys.raw):
            break
        out.append(keys.raw[p:p + size])
        p += size
    return out


def parse_keys(keys: Optional[Box]) -> list[str]:
    return [e[8:].decode("utf-8", errors="replace") for e in key_entries(keys)]


def _sub_boxes(raw: bytes) -> list[tuple[bytes, int, int]]:
    """(type, payload_start, payload_end) of the boxes directly inside `raw`."""
    out = []
    p = 0
    while p + 8 <= len(raw):
        size, typ = struct.unpack_from(">I4s", raw, p)
        if size < 8 or p + size > len(raw):
            break
        out.append((typ, p + 8, p + size))
        p += size
    return out


def ilst_item(item: Box) -> dict:
    """Decode an ilst item: {'text': str|None, 'type': int, 'mean':..., 'name':..., 'binary': n}."""
    info: dict = {"text": None, "dtype": None, "mean": None, "name": None, "binary": 0}
    for typ, s, e in _sub_boxes(item.raw or b""):
        body = item.raw[s:e]
        if typ == b"data" and len(body) >= 8 and info["dtype"] is None:
            dtype = struct.unpack_from(">I", body, 0)[0] & 0xFFFFFF
            val = body[8:]
            info["dtype"] = dtype
            if dtype == 1:
                info["text"] = val.decode("utf-8", errors="replace")
            elif dtype == 2:
                info["text"] = val.decode("utf-16-be", errors="replace")
            elif dtype in (21, 22) and 0 < len(val) <= 8:
                info["text"] = str(int.from_bytes(val, "big", signed=(dtype == 21)))
                info["numeric"] = len(val)
            elif dtype == 0 and item.type in (b"trkn", b"disk") and len(val) >= 6:
                info["text"] = f"{int.from_bytes(val[2:4], 'big')}/{int.from_bytes(val[4:6], 'big')}"
                info["binary"] = len(val)
            else:
                info["binary"] = len(val)
        elif typ == b"mean":
            info["mean"] = body[4:].decode("utf-8", errors="replace")
        elif typ == b"name":
            info["name"] = body[4:].decode("utf-8", errors="replace")
    return info


def set_ilst_item_text(item: Box, text: str) -> None:
    raw = item.raw or b""
    for typ, s, e in _sub_boxes(raw):
        if typ == b"data":
            body = raw[s:e]
            dtype = struct.unpack_from(">I", body, 0)[0] & 0xFFFFFF
            if dtype == 1:
                val = text.encode("utf-8")
            elif dtype == 2:
                val = text.encode("utf-16-be")
            else:
                raise UnsupportedOperation("Only text items can be edited")
            new_data = struct.pack(">I4s", 16 + len(val), b"data") + body[:8] + val
            item.raw = raw[:s - 8] + new_data + raw[e:]
            return
    raise UnsupportedOperation("Item has no data atom")


def make_ilst_text_item(typ: bytes, text: str) -> Box:
    val = text.encode("utf-8")
    data = struct.pack(">I4sII", 16 + len(val), b"data", 1, 0) + val
    return make_box(typ, data)


def udta_text(box: Box) -> Optional[dict]:
    """Decode QuickTime international text (©xxx) or 3GPP text atoms in udta."""
    r = box.raw or b""
    if box.type[:1] == b"\xa9":
        records = []                    # one (language, text) record per language version
        p = 0
        while p + 4 <= len(r):
            ln, lang = struct.unpack_from(">HH", r, p)
            if p + 4 + ln > len(r):
                break
            data = r[p + 4:p + 4 + ln]
            enc = "utf-8"
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                # language codes below 0x400 are Macintosh script codes: text is MacRoman
                enc = "mac_roman" if lang < 0x400 else "latin-1"
                text = data.decode(enc, errors="replace")
            if not records or ln:
                records.append((lang, text, enc))
            p += 4 + ln
        if not records:
            return None
        texts = []
        for _lang, text, _enc in records:
            if text not in texts:
                texts.append(text)
        return {"style": "qt", "text": " / ".join(texts), "lang": records[0][0], "enc": records[0][2],
                "records": len(records)}
    if box.type in (b"titl", b"dscp", b"cprt", b"auth", b"perf", b"gnre", b"albm", b"yrrc", b"kywd"):
        if box.type == b"yrrc" and len(r) >= 6:
            return {"style": "3gp-year", "text": str(struct.unpack_from(">H", r, 4)[0])}
        if len(r) >= 6:
            body = r[6:]
            if body[:2] in (b"\xfe\xff", b"\xff\xfe"):
                txt = body.decode("utf-16", errors="replace")
            else:
                txt = body.decode("utf-8", errors="replace")
            return {"style": "3gp", "text": txt.rstrip("\x00")}
    return None


def set_udta_text(box: Box, text: str) -> None:
    info = udta_text(box)
    if info is None:
        raise UnsupportedOperation("This user-data item cannot be edited as text")
    data = text.encode("utf-8")
    if info["style"] == "qt":
        lang = info["lang"]
        if lang < 0x400 and not text.isascii():
            try:                                   # keep the Macintosh encoding the atom declares
                data = text.encode("mac_roman")
            except UnicodeEncodeError:             # not representable: switch the atom to UTF-8 ('und')
                lang = 0x55C4
        if len(data) > 0xFFFF:
            raise UnsupportedOperation("Text too long")
        box.raw = struct.pack(">HH", len(data), lang) + data
    elif info["style"] == "3gp":
        box.raw = box.raw[:6] + data + b"\x00"
    else:
        raise UnsupportedOperation("This user-data item cannot be edited as text")


def stsd_entries(stsd: Box) -> list[dict]:
    """Read-only summary of sample descriptions (codec fourcc, vendor, compressor name)."""
    out = []
    r = stsd.raw or b""
    if len(r) < 8:
        return out
    n = struct.unpack_from(">I", r, 4)[0]
    p = 8
    for _ in range(min(n, 64)):
        if p + 16 > len(r):
            break
        size, fmt = struct.unpack_from(">I4s", r, p)
        if size < 16 or p + size > len(r):
            break
        e = {"format": fmt.decode("latin-1"), "offset": p}
        body = r[p + 8:p + size]
        if len(body) >= 78:    # visual sample entry
            vendor = body[12:16]
            clen = body[42]
            cname = body[43:43 + min(clen, 31)]
            if all(32 <= c < 127 for c in vendor) and vendor.strip(b"\x00 "):
                e["vendor"] = vendor.decode("latin-1")
            if clen and all(32 <= c < 127 for c in cname):
                e["compressor"] = cname.decode("latin-1")
            e["width"], e["height"] = struct.unpack_from(">HH", body, 24)
        out.append(e)
        p += size
    return out


def printable_preview(data: bytes, limit: int = 160) -> str:
    """Human-readable preview of the text contained in an opaque block."""
    if not data:
        return ""
    if not any(data[:65536]):
        return ""
    import re
    runs = re.findall(rb"[\x20-\x7e]{4,}", data[:65536])
    wide = re.findall(rb"(?:[\x20-\x7e]\x00){4,}", data[:65536])
    parts = [r.decode("ascii") for r in runs] + [w.decode("utf-16-le") for w in wide]
    txt = " | ".join(parts)
    return txt[:limit] + ("..." if len(txt) > limit else "")


def _patch_iloc(raw: bytes, delta_for) -> tuple[bytes, int]:
    """Shift file offsets stored in an item location box (construction method 0, same file)."""
    if len(raw) < 8:
        return raw, 0
    ver = raw[0]
    offset_size, length_size = raw[4] >> 4, raw[4] & 15
    base_size, index_size = raw[5] >> 4, (raw[5] & 15) if ver in (1, 2) else 0
    ba = bytearray(raw)
    p = 6
    count = int.from_bytes(ba[p:p + (4 if ver == 2 else 2)], "big")
    p += 4 if ver == 2 else 2
    patched = 0
    try:
        for _ in range(count):
            p += 4 if ver == 2 else 2
            method = 0
            if ver in (1, 2):
                method = int.from_bytes(ba[p:p + 2], "big") & 15
                p += 2
            dref = int.from_bytes(ba[p:p + 2], "big")
            p += 2
            base_pos = p
            base = int.from_bytes(ba[p:p + base_size], "big") if base_size else 0
            p += base_size
            extents = int.from_bytes(ba[p:p + 2], "big")
            p += 2
            ext_pos = []
            for _e in range(extents):
                p += index_size
                ext_pos.append((p, int.from_bytes(ba[p:p + offset_size], "big") if offset_size else 0))
                p += offset_size + length_size
            if method != 0 or dref != 0 or not ext_pos:
                continue
            if base_size and base:
                d = delta_for(base + ext_pos[0][1])
                if d:
                    if base + d >= 1 << (8 * base_size):
                        raise UnsupportedOperation("Item location offset overflows its field")
                    ba[base_pos:base_pos + base_size] = (base + d).to_bytes(base_size, "big")
                    patched += 1
            elif offset_size:
                for pos, off in ext_pos:
                    d = delta_for(off)
                    if d:
                        if off + d >= 1 << (8 * offset_size):
                            raise UnsupportedOperation("Item location offset overflows its field")
                        ba[pos:pos + offset_size] = (off + d).to_bytes(offset_size, "big")
                        patched += 1
    except (IndexError, ValueError):
        raise MalformedFile("Corrupt item location box") from None
    return bytes(ba), patched


# ---------------------------------------------------------------- tracks and samples
def track_id(trak: Box) -> Optional[int]:
    tkhd = trak.find(b"tkhd")
    if tkhd is None or not tkhd.raw or len(tkhd.raw) < 24:
        return None
    return struct.unpack_from(">I", tkhd.raw, 20 if tkhd.raw[0] == 1 else 12)[0]


def track_handler(trak: Box) -> str:
    info = hdlr_info(trak.find(b"mdia", b"hdlr")) if trak.find(b"mdia", b"hdlr") is not None else None
    return info["subtype"] if info else ""


class SampleSizes:
    """Sample sizes of a track. A constant size is kept as (size, count) instead of a list with one entry per
    sample: uncompressed audio has hundreds of millions of samples."""

    def __init__(self, fixed: int = 0, count: int = 0, table: Optional[list[int]] = None, scale: Fraction = Fraction(1)):
        self.fixed, self.count, self.table, self.scale = fixed, count, table, scale
        self._prefix: Optional[list[int]] = None

    def __len__(self) -> int:
        return self.count if self.table is None else len(self.table)

    def size(self, i: int) -> int:
        return int(self.fixed * self.scale) if self.table is None else self.table[i]

    def total(self, start: int, n: int) -> int:
        """Bytes of `n` samples from sample `start`."""
        n = max(0, min(n, len(self) - start))
        if self.table is None:
            return -(-(self.fixed * n * self.scale.numerator) // self.scale.denominator)     # rounded up
        if self._prefix is None:
            self._prefix = [0, *itertools.accumulate(self.table)]
        return self._prefix[start + n] - self._prefix[start]


def _sound_scale(trak: Optional[Box]) -> Optional[Fraction]:
    """Bytes per sample of a classic QuickTime sound track whose size table only says "1".

    Old-style sound descriptions (version 0 and 1) count samples, not bytes: the real size is the frame size of
    the description. None when it cannot be derived.
    """
    stsd = trak.find(b"mdia", b"minf", b"stbl", b"stsd") if trak is not None else None
    raw = stsd.raw if stsd is not None else None
    if not raw or len(raw) < 44:
        return None
    version, channels, bits = struct.unpack_from(">H", raw, 24)[0], *struct.unpack_from(">HH", raw, 32)
    if version == 1 and len(raw) >= 60:
        per_packet, _bpp, per_frame = struct.unpack_from(">III", raw, 44)
        if per_packet and per_frame:
            return Fraction(per_frame, per_packet)
    if version in (0, 1) and channels and bits and bits % 8 == 0:
        return Fraction(channels * bits // 8)
    return None


def _sample_sizes(stbl: Box, trak: Optional[Box] = None) -> SampleSizes:
    stsz = stbl.find(b"stsz")
    if stsz is not None and stsz.raw and len(stsz.raw) >= 12:
        fixed, n = struct.unpack_from(">II", stsz.raw, 4)
        if fixed:
            scale = Fraction(1)
            if fixed == 1 and trak is not None and track_handler(trak) == "soun":
                found = _sound_scale(trak)
                if found is None:
                    raise MalformedFile("The sample sizes of this sound track cannot be determined")
                scale = found
            return SampleSizes(fixed, n, None, scale)
        n = min(n, (len(stsz.raw) - 12) // 4)
        return SampleSizes(table=list(struct.unpack_from(">%dI" % n, stsz.raw, 12)))
    stz2 = stbl.find(b"stz2")
    if stz2 is not None and stz2.raw and len(stz2.raw) >= 12:
        bits, n = stz2.raw[7], struct.unpack_from(">I", stz2.raw, 8)[0]
        body = stz2.raw[12:]
        if bits == 16:
            return SampleSizes(table=list(struct.unpack_from(">%dH" % min(n, len(body) // 2), body)))
        if bits == 8:
            return SampleSizes(table=list(body[:n]))
        if bits == 4:
            out = []
            for byte in body:
                out += [byte >> 4, byte & 15]
            return SampleSizes(table=out[:n])
    return SampleSizes()


def _chunk_layout(stbl: Box) -> tuple[list[int], list[int]]:
    """(chunk offsets, samples per chunk)."""
    co = stbl.find(b"co64") or stbl.find(b"stco")
    stsc = stbl.find(b"stsc")
    if co is None or not co.raw or stsc is None or not stsc.raw or len(co.raw) < 8 or len(stsc.raw) < 8:
        return [], []
    n = struct.unpack_from(">I", co.raw, 4)[0]
    w, fmt = (8, "Q") if co.type == b"co64" else (4, "I")
    n = min(n, (len(co.raw) - 8) // w)
    offsets = list(struct.unpack_from(">%d%s" % (n, fmt), co.raw, 8))
    m = min(struct.unpack_from(">I", stsc.raw, 4)[0], (len(stsc.raw) - 8) // 12)
    runs = [struct.unpack_from(">III", stsc.raw, 8 + 12 * i) for i in range(m)]
    per = [0] * n
    for i, (first, spc, _sdi) in enumerate(runs):
        last = runs[i + 1][0] - 1 if i + 1 < len(runs) else n
        for c in range(max(first, 1) - 1, min(last, n)):
            per[c] = spc
    return offsets, per


def chunk_ranges(trak: Box) -> list[tuple[int, int]]:
    """Absolute (offset, size) of every chunk of a track, adjacent chunks merged."""
    stbl = trak.find(b"mdia", b"minf", b"stbl")
    if stbl is None:
        return []
    sizes = _sample_sizes(stbl, trak)
    offsets, per = _chunk_layout(stbl)
    out: list[tuple[int, int]] = []
    s = 0
    for off, spc in zip(offsets, per):
        size = sizes.total(s, spc)
        s += spc
        if size <= 0:
            continue
        if out and out[-1][0] + out[-1][1] == off:
            out[-1] = (out[-1][0], out[-1][1] + size)
        else:
            out.append((off, size))
    return out


def sample_locations(trak: Box, wanted: list[int]) -> dict[int, tuple[int, int]]:
    """{sample index (0-based): (absolute offset, size)} for the requested samples."""
    stbl = trak.find(b"mdia", b"minf", b"stbl")
    if stbl is None:
        return {}
    sizes = _sample_sizes(stbl, trak)
    offsets, per = _chunk_layout(stbl)
    want = sorted(set(i for i in wanted if 0 <= i < len(sizes)))
    out: dict[int, tuple[int, int]] = {}
    s = w = 0
    for off, spc in zip(offsets, per):
        while w < len(want) and want[w] < s + spc:
            i = want[w]
            out[i] = (off + sizes.total(s, i - s), sizes.size(i))
            w += 1
        s += spc
        if w >= len(want):
            break
    return out


def sync_samples(trak: Box) -> list[int]:
    stss = trak.find(b"mdia", b"minf", b"stbl", b"stss")
    if stss is None or not stss.raw or len(stss.raw) < 8:
        return []
    n = min(struct.unpack_from(">I", stss.raw, 4)[0], (len(stss.raw) - 8) // 4)
    return [v - 1 for v in struct.unpack_from(">%dI" % n, stss.raw, 8)]


def remove_track_references(moov: Box, tid: int) -> None:
    """Drop references to track `tid` from the tref boxes of the remaining tracks."""
    for trak in moov.find_all(b"trak"):
        tref = trak.find(b"tref")
        if tref is None or not tref.raw:
            continue
        out, p, raw = b"", 0, tref.raw
        while p + 8 <= len(raw):
            size, typ = struct.unpack_from(">I4s", raw, p)
            if size < 8 or p + size > len(raw):
                out += raw[p:]
                break
            ids = [raw[i:i + 4] for i in range(p + 8, p + size, 4)]
            keep = [i for i in ids if i != struct.pack(">I", tid)]
            if keep:
                out += struct.pack(">I4s", 8 + 4 * len(keep), typ) + b"".join(keep)
            p += size
        if out:
            tref.raw = out
        else:
            trak.children = [c for c in trak.children if c is not tref]


# ---------------------------------------------------------------------------------- Windows 'Xtra' and 3GPP 'loci'
def xtra_entries(raw: bytes) -> list[dict]:
    """Entries of a Windows Media 'Xtra' box: name, display value, whether it is text, and its byte range."""
    out, p = [], 0
    while p + 8 <= len(raw):
        size, nlen = struct.unpack_from(">II", raw, p)
        if size < 12 or p + size > len(raw) or 8 + nlen + 4 > size:
            raise MalformedFile("Corrupt Xtra box")
        name = raw[p + 8:p + 8 + nlen].decode("latin-1")
        q = p + 8 + nlen
        count = struct.unpack_from(">I", raw, q)[0]
        q += 4
        values, text = [], True
        for _ in range(count):
            if q + 6 > p + size:
                raise MalformedFile("Corrupt Xtra value")
            vsize, vtype = struct.unpack_from(">IH", raw, q)
            if vsize < 6 or q + vsize > p + size:
                raise MalformedFile("Corrupt Xtra value")
            data = raw[q + 6:q + vsize]
            if vtype == 8:
                values.append(data.decode("utf-16-le", "replace").rstrip("\x00"))
            elif vtype == 21 and len(data) == 8:
                ticks = struct.unpack("<Q", data)[0]
                try:
                    stamp = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
                    values.append(stamp.strftime("%Y-%m-%dT%H:%M:%SZ"))
                except OverflowError:
                    values.append(str(ticks))
                text = False
            elif vtype == 19 and len(data) in (4, 8):
                values.append(str(int.from_bytes(data, "little")))
                text = False
            elif vtype == 72 and len(data) == 16:
                values.append(data.hex())
                text = False
            else:
                values.append(f"(type {vtype}, {len(data)} bytes)")
                text = False
            q += vsize
        out.append({"name": name, "value": "; ".join(values), "text": text and count == 1, "start": p, "end": p + size})
        p += size
    if any(raw[p:]):
        raise MalformedFile("Unexpected data after the Xtra entries")
    return out


def xtra_text_entry(name: str, text: str) -> bytes:
    data = text.encode("utf-16-le") + b"\x00\x00"
    nm = name.encode("latin-1", "replace")
    body = struct.pack(">I", len(nm)) + nm + struct.pack(">I", 1) + struct.pack(">IH", 6 + len(data), 8) + data
    return struct.pack(">I", 4 + len(body)) + body


def loci_info(raw: bytes) -> Optional[str]:
    """Readable form of a 3GPP location box: place name and coordinates."""
    try:
        end = raw.index(b"\x00", 6)
        name = raw[6:end].decode("utf-8", "replace")
        lon, lat, alt = struct.unpack_from(">iii", raw, end + 2)
    except (ValueError, struct.error):
        return None
    place = f"{name}: " if name else ""
    return f"{place}{lat / 65536:+.6f}, {lon / 65536:+.6f}, altitude {alt / 65536:.1f} m"


# ---------------------------------------------------------------------------------- movie fragments
def trex_default_sizes(moov: Optional[Box]) -> dict[int, int]:
    """{track id: default sample size} from the movie-extends box."""
    out: dict[int, int] = {}
    mvex = moov.find(b"mvex") if moov is not None else None
    for trex in (mvex.find_all(b"trex") if mvex is not None else []):
        if trex.raw and len(trex.raw) >= 24:
            out[struct.unpack_from(">I", trex.raw, 4)[0]] = struct.unpack_from(">I", trex.raw, 16)[0]
    return out


def traf_track_id(traf: Box) -> Optional[int]:
    tfhd = traf.find(b"tfhd")
    if tfhd is None or not tfhd.raw or len(tfhd.raw) < 8:
        return None
    return struct.unpack_from(">I", tfhd.raw, 4)[0]


def _merge_ranges(samples: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for off, size in samples:
        if size <= 0:
            continue
        if out and out[-1][0] + out[-1][1] == off:
            out[-1] = (out[-1][0], out[-1][1] + size)
        else:
            out.append((off, size))
    return out


def fragment_layout(moof: Box, default_sizes: dict[int, int]) -> list[dict]:
    """Where every track fragment of a movie fragment keeps its samples (absolute offsets, file order).

    Each entry: traf, track, base (data origin), implicit (origin = end of the previous traf's data),
    samples [(offset, size)], end.
    """
    out: list[dict] = []
    prev_end = moof.offset or 0
    first = True
    for traf in moof.find_all(b"traf"):
        tfhd = traf.find(b"tfhd")
        if tfhd is None or not tfhd.raw or len(tfhd.raw) < 8:
            raise MalformedFile("Track fragment without a header")
        raw = tfhd.raw
        flags = int.from_bytes(raw[1:4], "big")
        tid = struct.unpack_from(">I", raw, 4)[0]
        p, implicit = 8, False
        try:
            if flags & 0x1:
                base = struct.unpack_from(">Q", raw, p)[0]
                p += 8
            elif flags & 0x020000 or first:
                base = moof.offset or 0
            else:
                base, implicit = prev_end, True
            p += 4 * (bool(flags & 0x2) + bool(flags & 0x8))
            default = struct.unpack_from(">I", raw, p)[0] if flags & 0x10 else default_sizes.get(tid, 0)
            pos = base
            samples: list[tuple[int, int]] = []
            for trun in traf.find_all(b"trun"):
                t = trun.raw or b""
                tf = int.from_bytes(t[1:4], "big")
                n = struct.unpack_from(">I", t, 4)[0]
                q = 8
                if tf & 0x1:
                    pos = base + struct.unpack_from(">i", t, q)[0]
                    q += 4
                if tf & 0x4:
                    q += 4
                step = 4 * (bool(tf & 0x100) + bool(tf & 0x200) + bool(tf & 0x400) + bool(tf & 0x800))
                if tf & 0x200:
                    if q + n * step > len(t):
                        raise MalformedFile("Truncated track run")
                    q += 4 if tf & 0x100 else 0
                    sizes = [struct.unpack_from(">I", t, q + i * step)[0] for i in range(n)]
                else:
                    sizes = [default] * n
                for size in sizes:
                    samples.append((pos, size))
                    pos += size
        except struct.error:
            raise MalformedFile("Corrupt track fragment") from None
        out.append({"traf": traf, "track": tid, "base": base, "implicit": implicit, "samples": samples, "end": pos})
        prev_end, first = pos, False
    return out


def fragment_index(mp4: "Mp4File") -> dict[int, dict]:
    """{track id: {"ranges": merged sample data ranges, "firsts": first sample of every fragment, "count": trafs}}."""
    cached = getattr(mp4, "_frag_index", None)
    if cached is not None:
        return cached
    defaults = trex_default_sizes(mp4.moov)
    index: dict[int, dict] = {}
    for top in mp4.top:
        if top.type != b"moof" or top.children is None or top.offset is None:
            continue
        for info in fragment_layout(top, defaults):
            entry = index.setdefault(info["track"], {"ranges": [], "firsts": [], "count": 0})
            entry["count"] += 1
            if info["samples"]:
                entry["firsts"].append(info["samples"][0])
            for rng in _merge_ranges(info["samples"]):
                if entry["ranges"] and entry["ranges"][-1][0] + entry["ranges"][-1][1] == rng[0]:
                    entry["ranges"][-1] = (entry["ranges"][-1][0], entry["ranges"][-1][1] + rng[1])
                else:
                    entry["ranges"].append(rng)
    mp4._frag_index = index
    return index


def remove_fragment_tracks(mp4: "Mp4File", tids: set[int]) -> dict:
    """Remove every trace of the given tracks from the fragmented part of a movie.

    Their track fragments leave each 'moof', their 'trex' leaves 'mvex', their segment index ('sidx') and
    random-access table ('tfra') are dropped, and the tables of the remaining tracks are kept consistent
    (fragment numbers in 'tfra', the size in 'mfro', implicit data origins). The caller removes the 'trak'
    boxes and decides what happens to the sample data.

    Returns {"wiped": {track id: [(offset, size)]}, "kept": [(offset, size)], "trafs": n}.
    """
    defaults = trex_default_sizes(mp4.moov)
    wiped: dict[int, list[tuple[int, int]]] = {t: [] for t in tids}
    kept: list[tuple[int, int]] = []
    gone_numbers: dict[int, list[int]] = {}          # old moof offset -> removed traf numbers (1-based)
    edits: dict[int, list[tuple[int, int]]] = {}
    count = 0
    for top in mp4.top:
        if top.type != b"moof" or top.children is None or top.offset is None:
            continue
        doomed: list[Box] = []
        prev_removed = False
        for number, info in enumerate(fragment_layout(top, defaults), 1):
            traf = info["traf"]
            if info["track"] in tids:
                wiped[info["track"]] += _merge_ranges(info["samples"])
                gone_numbers.setdefault(top.offset, []).append(number)
                edits.setdefault(id(top), []).append((traf.offset, -traf.size))
                doomed.append(traf)
                prev_removed = True
                continue
            kept += _merge_ranges(info["samples"])
            if prev_removed and info["implicit"]:
                # its data origin was "where the removed fragment's data ended": state that position explicitly
                tfhd = traf.find(b"tfhd")
                raw = tfhd.raw
                flags = int.from_bytes(raw[1:4], "big") | 0x1
                tfhd.raw = raw[:1] + flags.to_bytes(3, "big") + raw[4:8] + struct.pack(">Q", info["base"]) + raw[8:]
                edits.setdefault(id(top), []).append((tfhd.offset + tfhd.size, 8))
            prev_removed = False
        if doomed:
            top.children = [c for c in top.children if not any(c is d for d in doomed)]
            count += len(doomed)
    mp4.moof_edits = edits
    moov = mp4.moov
    mvex = moov.find(b"mvex") if moov is not None else None
    if mvex is not None:
        mvex.children = [c for c in mvex.children if not (
            c.type == b"trex" and c.raw and len(c.raw) >= 8 and struct.unpack_from(">I", c.raw, 4)[0] in tids)]
    for top in list(mp4.top):
        if top.type == b"sidx" and top.raw and len(top.raw) >= 8 and struct.unpack_from(">I", top.raw, 4)[0] in tids:
            mp4.top.remove(top)
    for top in mp4.top:
        if top.type != b"mfra" or top.children is None:
            continue
        for tfra in list(top.children):
            raw = tfra.raw
            if tfra.type != b"tfra" or not raw or len(raw) < 16:
                continue
            if struct.unpack_from(">I", raw, 4)[0] in tids:
                top.children = [c for c in top.children if c is not tfra]
                continue
            lens = struct.unpack_from(">I", raw, 8)[0]
            l_traf, l_trun, l_samp = ((lens >> 4) & 3) + 1, ((lens >> 2) & 3) + 1, (lens & 3) + 1
            n = struct.unpack_from(">I", raw, 12)[0]
            w = 8 if raw[0] == 1 else 4
            ba = bytearray(raw)
            p = 16
            for _ in range(n):
                if p + 2 * w + l_traf + l_trun + l_samp > len(ba):
                    break
                gone = gone_numbers.get(int.from_bytes(ba[p + w:p + 2 * w], "big"))
                if gone:
                    q = p + 2 * w
                    number = int.from_bytes(ba[q:q + l_traf], "big")
                    ba[q:q + l_traf] = (number - sum(1 for g in gone if g < number)).to_bytes(l_traf, "big")
                p += 2 * w + l_traf + l_trun + l_samp
            tfra.raw = bytes(ba)
        mfro = top.find(b"mfro")
        if mfro is not None and mfro.raw and len(mfro.raw) >= 8:
            mfro.raw = mfro.raw[:4] + struct.pack(">I", len(serialize(top))) + mfro.raw[8:]
    mp4._frag_index = None
    return {"wiped": wiped, "kept": kept, "trafs": count}


def track_is_self_contained(trak: Box) -> bool:
    """False when the track's samples live in another file (QuickTime reference movie, external 'dref' entry)."""
    dref = trak.find(b"mdia", b"minf", b"dinf", b"dref")
    if dref is None or not dref.raw or len(dref.raw) < 8:
        return True
    raw, p = dref.raw, 8
    for _ in range(struct.unpack_from(">I", raw, 4)[0]):
        if p + 12 > len(raw):
            break
        size = struct.unpack_from(">I", raw, p)[0]
        if size < 12:
            break
        if not raw[p + 11] & 1:                      # flag "media data is in the same file" not set
            return False
        p += size
    return True


def unreferenced_ranges(mp4: "Mp4File") -> Optional[list[tuple[int, int]]]:
    """Byte ranges inside 'mdat' payloads that no sample of any track or fragment refers to.

    None when the references cannot all be resolved here (item locations, sample auxiliary information stored in
    the media data, damaged tables): such files are never offered for this kind of compaction.
    """
    moov = mp4.moov
    if moov is None or mp4.damaged:
        return None
    if any(b.type in (b"iloc", b"saio") for b in mp4.all_boxes()):
        return None
    refs: list[tuple[int, int]] = []
    try:
        for trak in moov.find_all(b"trak"):
            if track_is_self_contained(trak):
                refs += chunk_ranges(trak)
        if mp4.fragmented:
            for entry in fragment_index(mp4).values():
                refs += entry["ranges"]
    except (MalformedFile, struct.error):
        return None
    refs.sort()
    out: list[tuple[int, int]] = []
    i = 0
    for b in mp4.top:
        if b.type != b"mdat" or b.offset is None:
            continue
        cur, end = b.offset + b.hdr, b.offset + b.size
        while i < len(refs) and refs[i][0] + refs[i][1] <= cur:
            i += 1
        j = i
        while j < len(refs) and refs[j][0] < end:
            off, size = refs[j]
            if off > cur:
                out.append((cur, off))
            cur = max(cur, off + size)
            j += 1
        if cur < end:
            out.append((cur, end))
        i = max(i, j - 1)
    return out


def nal_length_size(stsd: Box) -> tuple[str, int]:
    """('h264' | 'hevc' | '', NAL length field size) from the codec configuration in a sample description."""
    raw = stsd.raw or b""
    i = raw.find(b"avcC")
    if i >= 0 and i + 9 <= len(raw):
        return "h264", (raw[i + 8] & 3) + 1
    i = raw.find(b"hvcC")
    if i >= 0 and i + 26 <= len(raw):
        return "hevc", (raw[i + 25] & 3) + 1
    return "", 0


SEI_BLANK = 0x20      # never produces a start-code emulation pattern


def find_user_data_sei(sample: bytes, codec: str, nal_len: int) -> list[tuple[int, int, bytes]]:
    """Locate user_data_unregistered SEI payloads (after their 16-byte UUID) in the first access unit.

    Returns [(offset in sample, length, uuid)]. Only payloads that contain no emulation-prevention
    bytes are returned, so they can be overwritten in place without changing any size.
    """
    out = []
    p, n = 0, len(sample)
    while p + nal_len <= n:
        size = int.from_bytes(sample[p:p + nal_len], "big")
        start = p + nal_len
        if size <= 0 or start + size > n:
            break
        nal = sample[start:start + size]
        if codec == "h264":
            ntype, hdr = nal[0] & 0x1F, 1
            is_sei, is_vcl = ntype == 6, ntype in (1, 5)
        else:
            ntype, hdr = (nal[0] >> 1) & 0x3F, 2
            is_sei, is_vcl = ntype in (39, 40), ntype < 32
        if is_vcl:
            break
        if is_sei and b"\x00\x00\x03" not in nal:
            q = hdr
            while q + 2 < len(nal):
                ptype = 0
                while q < len(nal) and nal[q] == 0xFF:
                    ptype += 255
                    q += 1
                ptype += nal[q]
                q += 1
                psize = 0
                while q < len(nal) and nal[q] == 0xFF:
                    psize += 255
                    q += 1
                if q >= len(nal):
                    break
                psize += nal[q]
                q += 1
                if q + psize > len(nal):
                    break
                if ptype == 5 and psize > 16:
                    out.append((start + q + 16, psize - 16, nal[q:q + 16]))
                q += psize
                if q < len(nal) and nal[q] == 0x80:
                    break
        p = start + size
    return out


def find_annexb_sei(buf: bytes, codec: str) -> list[tuple[int, int, bytes]]:
    """The same for a raw (Annex B, start-code separated) stream: [(offset in buf, length, uuid)] of the
    user-data SEI payloads in front of the first coded picture."""
    out: list[tuple[int, int, bytes]] = []
    starts = []
    p = buf.find(b"\x00\x00\x01")
    while p >= 0:
        starts.append(p + 3)
        p = buf.find(b"\x00\x00\x01", p + 3)
    for i, start in enumerate(starts):
        end = starts[i + 1] - 3 if i + 1 < len(starts) else len(buf)
        nal = buf[start:end].rstrip(b"\x00")
        if not nal:
            continue
        vcl = (nal[0] & 0x1F) in (1, 5) if codec == "h264" else ((nal[0] >> 1) & 0x3F) < 32
        if vcl:
            break
        for off, length, uuid in find_user_data_sei(len(nal).to_bytes(4, "big") + nal, codec, 4):
            out.append((start + off - 4, length, uuid))
    return out


def set_stsd_string(stsd: Box, entry_offset: int, which: str, text: str) -> None:
    """Overwrite the fixed-size vendor (4 bytes) or compressor name (31 chars) of a sample description."""
    raw = bytearray(stsd.raw)
    body = entry_offset + 8
    data = text.encode("latin-1", errors="replace")
    if which == "vendor":
        raw[body + 12:body + 16] = data[:4].ljust(4, b"\x00")
    else:
        data = data[:31]
        raw[body + 42:body + 74] = bytes([len(data)]) + data.ljust(31, b"\x00")
    stsd.raw = bytes(raw)


def set_language(mdhd: Box, code: str) -> None:
    code = code.strip().lower()
    if len(code) != 3 or not all("a" <= c <= "z" for c in code):
        raise UnsupportedOperation("Language must be a three-letter ISO 639-2 code such as 'eng' or 'und'")
    off = 20 if mdhd.raw[0] == 0 else 32
    packed = ((ord(code[0]) - 0x60) << 10) | ((ord(code[1]) - 0x60) << 5) | (ord(code[2]) - 0x60)
    mdhd.raw = mdhd.raw[:off] + struct.pack(">H", packed) + mdhd.raw[off + 2:]


def compact_keys(meta: Box) -> None:
    """After key-based items were removed: drop unused entries from 'keys' and renumber the items."""
    keys, ilst = meta.find(b"keys"), meta.find(b"ilst")
    if keys is None or ilst is None or not keys.raw:
        return
    entries = key_entries(keys)
    if len(entries) != struct.unpack_from(">I", keys.raw, 4)[0]:
        return                      # the table could not be read completely: it is left exactly as it is
    used = sorted({int.from_bytes(i.type, "big") for i in ilst.children or []
                   if 1 <= int.from_bytes(i.type, "big") <= len(entries)})
    if len(used) == len(entries):
        return
    remap = {old: new for new, old in enumerate(used, 1)}
    for item in ilst.children or []:
        idx = int.from_bytes(item.type, "big")
        if idx in remap:
            item.type = struct.pack(">I", remap[idx])
    # surviving entries are copied verbatim: their namespace and the exact bytes of their name are kept
    keys.raw = keys.raw[:4] + struct.pack(">I", len(used)) + b"".join(entries[i - 1] for i in used)


def add_key_item(meta: Box, key: str, text: str) -> None:
    keys, ilst = meta.find(b"keys"), meta.find(b"ilst")
    names = parse_keys(keys)
    if key in names:
        idx = names.index(key) + 1
    else:
        entry = key.encode("utf-8")
        keys.raw = keys.raw[:4] + struct.pack(">I", len(names) + 1) + keys.raw[8:] + \
            struct.pack(">I4s", 8 + len(entry), b"mdta") + entry
        idx = len(names) + 1
    typ = struct.pack(">I", idx)
    existing = ilst.find(typ)
    if existing is not None:
        set_ilst_item_text(existing, text)
        return
    item = make_ilst_text_item(typ, text)
    item.parent = ilst
    ilst.children.append(item)


def make_qt_text(typ: bytes, text: str) -> Box:
    data = text.encode("utf-8")
    if len(data) > 0xFFFF:
        raise UnsupportedOperation("A QuickTime user-data text item holds at most 65535 bytes; use an XMP property "
                                   "for longer text")
    return make_box(typ, struct.pack(">HH", len(data), 0x55C4) + data)      # 0x55C4 = packed 'und', UTF-8
