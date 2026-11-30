"""Native Matroska / WebM (EBML) container editor.

Metadata elements (Info, Tracks, Tags, Chapters, Attachments) are edited in memory; the
Clusters, which hold the encoded audio / video, are stream-copied byte for byte. After an
edit every position that refers to a moved element is recalculated: SeekHead entries,
Cue cluster positions and the optional Position element inside each Cluster.
"""
from __future__ import annotations

import hashlib
import os
import zlib
from dataclasses import dataclass, field
from typing import Optional

from app.core.models import Cancelled, MalformedFile, UnsupportedOperation

ID_EBML, ID_SEGMENT = 0x1A45DFA3, 0x18538067
ID_SEEKHEAD, ID_SEEK, ID_SEEKID, ID_SEEKPOS = 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC
ID_INFO, ID_TRACKS, ID_TRACKENTRY = 0x1549A966, 0x1654AE6B, 0xAE
ID_CUES, ID_CUEPOINT, ID_CUETRACKPOS, ID_CUECLUSTERPOS = 0x1C53BB6B, 0xBB, 0xB7, 0xF1
ID_CLUSTER, ID_CL_POSITION = 0x1F43B675, 0xA7
ID_CHAPTERS, ID_ATTACHMENTS, ID_ATTACHED, ID_TAGS, ID_TAG, ID_TARGETS, ID_SIMPLETAG = \
    0x1043A770, 0x1941A469, 0x61A7, 0x1254C367, 0x7373, 0x63C0, 0x67C8
ID_VOID, ID_CRC = 0xEC, 0xBF
LEVEL1 = {ID_SEEKHEAD, ID_INFO, ID_TRACKS, ID_CUES, ID_CLUSTER, ID_CHAPTERS, ID_ATTACHMENTS, ID_TAGS}
MASTERS = {ID_SEEKHEAD, ID_SEEK, ID_INFO, ID_TRACKS, ID_TRACKENTRY, ID_CUES, ID_CUEPOINT, ID_CUETRACKPOS,
           ID_CHAPTERS, 0x45B9, 0xB6, 0x80, ID_ATTACHMENTS, ID_ATTACHED, ID_TAGS, ID_TAG, ID_TARGETS, ID_SIMPLETAG}
NAMES = {ID_SEEKHEAD: "SeekHead", ID_INFO: "Info", ID_TRACKS: "Tracks", ID_CUES: "Cues", ID_CLUSTER: "Cluster",
         ID_CHAPTERS: "Chapters", ID_ATTACHMENTS: "Attachments", ID_TAGS: "Tags", ID_VOID: "Void"}
CHUNK = 4 * 1024 * 1024
UNKNOWN = -1


def read_id(buf, pos: int) -> tuple[int, int]:
    b = buf[pos]
    n = 1 if b & 0x80 else 2 if b & 0x40 else 3 if b & 0x20 else 4 if b & 0x10 else 0
    if n == 0 or pos + n > len(buf):
        raise MalformedFile("Invalid EBML element id")
    return int.from_bytes(buf[pos:pos + n], "big"), n


def read_size(buf, pos: int) -> tuple[int, int]:
    b = buf[pos]
    n = next((i + 1 for i in range(8) if b & (0x80 >> i)), 0)
    if n == 0 or pos + n > len(buf):
        raise MalformedFile("Invalid EBML element size")
    value = int.from_bytes(buf[pos:pos + n], "big") & ((1 << (7 * n)) - 1)
    return (UNKNOWN if value == (1 << (7 * n)) - 1 else value), n


def enc_id(i: int) -> bytes:
    return i.to_bytes((i.bit_length() + 7) // 8, "big")


def enc_size(value: int, length: int = 0) -> bytes:
    n = 1
    while value >= (1 << (7 * n)) - 1:
        n += 1
    n = max(n, length)
    return ((1 << (7 * n)) | value).to_bytes(n, "big")


def enc_uint(value: int, length: int = 0) -> bytes:
    n = max(1, (value.bit_length() + 7) // 8, length)
    return value.to_bytes(n, "big")


class El:
    __slots__ = ("id", "data", "children", "size_len", "orig")

    def __init__(self, eid: int, data: bytes = b"", children: Optional[list["El"]] = None, size_len: int = 0):
        self.id, self.data, self.children, self.size_len = eid, data, children, size_len
        self.orig: Optional[int] = None          # original numeric value of position elements

    def find(self, eid: int) -> Optional["El"]:
        return next((c for c in self.children or [] if c.id == eid), None)

    def find_all(self, eid: int) -> list["El"]:
        return [c for c in self.children or [] if c.id == eid]

    def uint(self) -> int:
        return int.from_bytes(self.data, "big")

    def text(self) -> str:
        return self.data.rstrip(b"\x00").decode("utf-8", errors="replace")

    def set_child(self, eid: int, data: bytes) -> "El":
        c = self.find(eid)
        if c is None:
            c = El(eid, data)
            self.children.append(c)
        else:
            c.data = data
        return c

    def remove(self, child: "El") -> None:
        self.children = [c for c in self.children if c is not child]


def parse_element(buf, pos: int, end: int, depth: int = 0) -> tuple[El, int]:
    eid, n1 = read_id(buf, pos)
    size, n2 = read_size(buf, pos + n1)
    start = pos + n1 + n2
    if size == UNKNOWN or start + size > end:
        raise MalformedFile("EBML element exceeds its parent")
    if eid in MASTERS and depth < 16:
        kids, p = [], start
        while p < start + size:
            child, p = parse_element(buf, p, start + size, depth + 1)
            kids.append(child)
        el = El(eid, b"", kids, n2)
    else:
        el = El(eid, bytes(buf[start:start + size]), None, n2)
        if eid in (ID_SEEKPOS, ID_CUECLUSTERPOS):
            el.orig = el.uint()
    return el, start + size


def serialize(el: El) -> bytes:
    if el.children is None:
        payload = el.data
    else:
        parts = [serialize(c) for c in el.children]
        if el.children and el.children[0].id == ID_CRC:        # keep the checksum of an edited element valid
            rest = b"".join(parts[1:])
            parts[0] = enc_id(ID_CRC) + enc_size(4) + (zlib.crc32(rest) & 0xFFFFFFFF).to_bytes(4, "little")
        payload = b"".join(parts)
    return enc_id(el.id) + enc_size(len(payload), el.size_len) + payload


@dataclass
class L1:
    id: int
    old_pos: Optional[int]          # relative to the start of the segment data; None for new elements
    size: int                       # total size on disk
    el: Optional[El] = None         # parsed element, None when it is stream-copied
    patches: list[tuple[int, bytes]] = field(default_factory=list)


class MkvFile:
    def __init__(self, path: str, cancel=None):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.level1: list[L1] = []
        self.doctype = ""
        self.warnings: list[str] = []
        with open(self.path, "rb") as f:
            head = f.read(64)
            eid, n1 = read_id(head, 0)
            if eid != ID_EBML:
                raise MalformedFile("Not a Matroska / WebM file")
            hsize, n2 = read_size(head, n1)
            if hsize == UNKNOWN or n1 + n2 + hsize > self.size:
                raise MalformedFile("Corrupt EBML header")
            f.seek(0)
            self.header = f.read(n1 + n2 + hsize)
            i = self.header.find(b"\x42\x82")
            if i > 0:
                self.doctype = self.header[i + 3:i + 3 + (self.header[i + 2] & 0x7F)].decode("ascii", "replace")
            pos = len(self.header)
            f.seek(pos)
            sh = f.read(12)
            sid, m1 = read_id(sh, 0)
            if sid != ID_SEGMENT:
                raise MalformedFile("Matroska file has no Segment")
            ssize, m2 = read_size(sh, m1)
            self.seg_head = sh[:m1 + m2]
            self.seg_unknown = ssize == UNKNOWN
            self.seg_start = pos + m1 + m2
            self.seg_end = self.size if self.seg_unknown else min(self.size, self.seg_start + ssize)
            pos = self.seg_start
            while pos < self.seg_end:
                if cancel and cancel():
                    raise Cancelled("Operation cancelled")
                f.seek(pos)
                h = f.read(12)
                if len(h) < 2:
                    break
                try:
                    eid, a = read_id(h, 0)
                    size, b = read_size(h, a)
                except (MalformedFile, IndexError):
                    self.warnings.append(f"Unparseable data at offset {pos}; the rest of the segment is copied as is")
                    break
                if size == UNKNOWN:
                    if eid != ID_CLUSTER:
                        raise MalformedFile("Element of unknown size other than a Cluster")
                    total = self._unknown_cluster_end(f, pos + a + b) - pos
                else:
                    total = a + b + size
                if pos + total > self.seg_end:
                    self.warnings.append("Last element is truncated")
                    total = self.seg_end - pos
                    self.level1.append(L1(eid, pos - self.seg_start, total))
                    pos += total
                    break
                item = L1(eid, pos - self.seg_start, total)
                if eid != ID_CLUSTER and eid != ID_VOID and size != UNKNOWN:
                    f.seek(pos)
                    item.el, _ = parse_element(f.read(total), 0, total)
                self.level1.append(item)
                pos += total
            self.tail_range = (pos, self.size)
        self._orig_positions = {i.old_pos for i in self.level1}

    def _unknown_cluster_end(self, f, pos: int) -> int:
        """A cluster of unknown size ends where the next level-1 element starts."""
        while pos < self.seg_end:
            f.seek(pos)
            h = f.read(12)
            if len(h) < 2:
                return self.seg_end
            eid, a = read_id(h, 0)
            if eid in LEVEL1:
                return pos
            size, b = read_size(h, a)
            if size == UNKNOWN:
                raise MalformedFile("Nested element of unknown size inside a Cluster")
            pos += a + b + size
        return self.seg_end

    # ------------------------------------------------------------------ access
    def first(self, eid: int) -> Optional[El]:
        return next((i.el for i in self.level1 if i.id == eid and i.el is not None), None)

    def all(self, eid: int) -> list[El]:
        return [i.el for i in self.level1 if i.id == eid and i.el is not None]

    def remove_level1(self, el: El) -> None:
        self.level1 = [i for i in self.level1 if i.el is not el]

    def add_level1(self, el: El) -> None:
        """New metadata elements go after the last header element, before the first Cluster."""
        at = next((n for n, i in enumerate(self.level1) if i.id == ID_CLUSTER), len(self.level1))
        self.level1.insert(at, L1(el.id, None, 0, el))

    def cluster_ranges(self) -> list[tuple[int, int]]:
        return [(self.seg_start + i.old_pos, self.seg_start + i.old_pos + i.size)
                for i in self.level1 if i.id == ID_CLUSTER and i.old_pos is not None]

    # ------------------------------------------------------------------ hashing
    def _cluster_position_field(self, f, item: L1) -> Optional[tuple[int, int, int]]:
        """(absolute offset, total length, value length) of the Position element at the start of a cluster."""
        base = self.seg_start + item.old_pos
        f.seek(base)
        h = f.read(min(96, item.size))
        try:
            _id, a = read_id(h, 0)
            _sz, b = read_size(h, a)
            p = a + b
            while p + 2 < len(h):
                eid, x = read_id(h, p)
                size, y = read_size(h, p + x)
                if eid == ID_CL_POSITION:
                    return base + p, x + y + size, size
                if eid not in (0xE7, 0xAB, ID_VOID, ID_CRC) or size == UNKNOWN:
                    return None
                p += x + y + size
        except (MalformedFile, IndexError):
            return None
        return None

    def clusters_sha256(self, cancel=None) -> str:
        """SHA-256 of all Cluster bytes, leaving out the self-position field that legitimately changes."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for item in self.level1:
                if item.id != ID_CLUSTER:
                    continue
                skip = self._cluster_position_field(f, item)
                start, end = self.seg_start + item.old_pos, self.seg_start + item.old_pos + item.size
                segs = [(start, end)] if skip is None else [(start, skip[0]), (skip[0] + skip[1], end)]
                for s, e in segs:
                    f.seek(s)
                    left = e - s
                    while left > 0:
                        if cancel and cancel():
                            raise Cancelled("Operation cancelled")
                        chunk = f.read(min(CHUNK, left))
                        if not chunk:
                            break
                        h.update(chunk)
                        left -= len(chunk)
        return h.hexdigest()

    # ------------------------------------------------------------------ writing
    def write(self, dst: str, progress=None, cancel=None) -> list[str]:
        notes: list[str] = []
        blobs: dict[int, bytes] = {}
        posmap: dict[int, int] = {}
        total = 0
        for _round in range(10):
            blobs = {id(i): serialize(i.el) for i in self.level1 if i.el is not None}
            pos, new_map = 0, {}
            for i in self.level1:
                if i.old_pos is not None:
                    new_map[i.old_pos] = pos
                pos += len(blobs[id(i)]) if i.el is not None else i.size
            stable = new_map == posmap and pos == total
            posmap, total = new_map, pos
            if stable:
                break
            self._update_positions(posmap)
        else:
            raise UnsupportedOperation("Matroska layout did not converge")
        moved = any(o != n for o, n in posmap.items())
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            out.write(self.header)
            if self.seg_unknown:
                out.write(self.seg_head)
            else:
                tail_in_segment = max(0, min(self.tail_range[1], self.seg_end) - self.tail_range[0])
                out.write(enc_id(ID_SEGMENT) + enc_size(total + tail_in_segment, len(self.seg_head) - 4))
            done, grand = 0, total
            for item in self.level1:
                if item.el is not None:
                    out.write(blobs[id(item)])
                    done += len(blobs[id(item)])
                    continue
                patches = []
                if item.id == ID_CLUSTER and moved and posmap.get(item.old_pos) != item.old_pos:
                    fld = self._cluster_position_field(src, item)
                    if fld is not None:
                        off, length, vlen = fld
                        new = posmap[item.old_pos]
                        if new < 1 << (8 * vlen):
                            patches.append((off + length - vlen, new.to_bytes(vlen, "big")))
                        else:       # does not fit: the optional element is replaced by padding of the same size
                            patches.append((off, enc_id(ID_VOID) + enc_size(length - 2, 1) + bytes(length - 2)))
                start = self.seg_start + item.old_pos
                src.seek(start)
                left, cur = item.size, start
                while left > 0:
                    if cancel and cancel():
                        raise Cancelled("Operation cancelled")
                    chunk = src.read(min(CHUNK, left))
                    if not chunk:
                        raise MalformedFile("Unexpected end of file while copying clusters")
                    for off, data in patches:
                        if cur <= off and off + len(data) <= cur + len(chunk):
                            ba = bytearray(chunk)
                            ba[off - cur:off - cur + len(data)] = data
                            chunk = bytes(ba)
                    out.write(chunk)
                    left -= len(chunk)
                    cur += len(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, grand)
            src.seek(self.tail_range[0])
            left = self.tail_range[1] - self.tail_range[0]
            while left > 0:
                chunk = src.read(min(CHUNK, left))
                if not chunk:
                    break
                out.write(chunk)
                left -= len(chunk)
        if moved:
            notes.append("Element sizes changed: clusters were relocated (bytes unchanged) and SeekHead / Cue "
                         "positions were recalculated")
        return notes

    def _update_positions(self, posmap: dict[int, int]) -> None:
        for sh in self.all(ID_SEEKHEAD):
            for seek in sh.find_all(ID_SEEK):
                p = seek.find(ID_SEEKPOS)
                if p is None or p.orig is None:
                    continue
                if p.orig in posmap:
                    p.data = enc_uint(posmap[p.orig], len(p.data))
                elif p.orig in self._orig_positions:        # its target was removed
                    sh.remove(seek)
        for cues in self.all(ID_CUES):
            for point in cues.children:
                if point.id != ID_CUEPOINT:
                    continue
                for tp in point.find_all(ID_CUETRACKPOS):
                    c = tp.find(ID_CUECLUSTERPOS)
                    if c is not None and c.orig is not None and c.orig in posmap:
                        c.data = enc_uint(posmap[c.orig], len(c.data))
