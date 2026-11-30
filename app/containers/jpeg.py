"""Native JPEG segment parser / writer.

The file is memory-mapped for parsing and stream-copied for writing, so there is no size
limit and the compressed image data is never decoded or held in memory.
"""
from __future__ import annotations

import hashlib
import mmap
import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.models import MalformedFile, UnsupportedOperation

SIG_EXIF = b"Exif\x00\x00"
SIG_XMP = b"http://ns.adobe.com/xap/1.0/\x00"
SIG_XMP_EXT = b"http://ns.adobe.com/xmp/extension/\x00"
SIG_ICC = b"ICC_PROFILE\x00"
SIG_PS = b"Photoshop 3.0\x00"
MAX_SEGMENT = 65533
EXT_CHUNK = 65400                  # extended-XMP data bytes per APP1 segment
CHUNK = 4 * 1024 * 1024
_RX_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")

_LABELS = [
    (0xE0, b"JFIF\x00", "JFIF"), (0xE0, b"JFXX\x00", "JFXX"), (0xE1, SIG_EXIF, "EXIF"),
    (0xE1, SIG_XMP, "XMP"), (0xE1, SIG_XMP_EXT, "ExtendedXMP"), (0xE2, SIG_ICC, "ICC"),
    (0xE2, b"MPF\x00", "MPF"), (0xE2, b"FPXR\x00", "FlashPix"), (0xEB, b"JP", "JUMBF"),
    (0xEC, b"Ducky", "Ducky"), (0xED, SIG_PS, "Photoshop"), (0xEE, b"Adobe", "Adobe"),
]


@dataclass
class Segment:
    marker: int
    payload: bytes          # without marker and length
    offset: int
    label: str

    @property
    def size(self) -> int:
        return len(self.payload) + 4

    @property
    def is_meta(self) -> bool:
        return 0xE0 <= self.marker <= 0xEF or self.marker == 0xFE


def _label(marker: int, payload: bytes) -> str:
    if marker == 0xFE:
        return "COM"
    for m, sig, name in _LABELS:
        if marker == m and payload.startswith(sig):
            return name
    if 0xE0 <= marker <= 0xEF:
        return f"APP{marker - 0xE0}"
    return {0xDB: "DQT", 0xC4: "DHT", 0xDD: "DRI", 0xC0: "SOF0", 0xC1: "SOF1", 0xC2: "SOF2"}.get(
        marker, f"0x{marker:02X}")


class JpegFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.segments: list[Segment] = []
        self.keep_trailer = True
        self.new_trailer: Optional[bytes] = None       # replacement for everything after the main image
        self.trailer_moves: list[tuple[int, int, int]] = []   # (old offset in trailer, old size, new size) of items
        if self.size < 4:
            raise MalformedFile("Not a JPEG file (too small)")
        with open(self.path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if data[:2] != b"\xff\xd8":
                raise MalformedFile("Not a JPEG file (missing SOI marker)")
            pos, n = 2, self.size
            while True:
                if pos + 4 > n:
                    raise MalformedFile("JPEG ends before image data")
                if data[pos] != 0xFF:
                    raise MalformedFile(f"Invalid JPEG marker at offset {pos}")
                while pos + 1 < n and data[pos + 1] == 0xFF:   # fill bytes
                    pos += 1
                marker = data[pos + 1]
                if marker == 0xDA:
                    break
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    pos += 2
                    continue
                if marker == 0xD9:
                    raise MalformedFile("JPEG has no image data")
                length = struct.unpack_from(">H", data, pos + 2)[0]
                if length < 2 or pos + 2 + length > n:
                    raise MalformedFile(f"Invalid JPEG segment length at offset {pos}")
                payload = bytes(data[pos + 4:pos + 2 + length])
                self.segments.append(Segment(marker, payload, pos, _label(marker, payload)))
                pos += 2 + length
            end = self._find_eoi(data, pos, n)
        self.image_range = (pos, end)
        self.trailer_range = (end, self.size)

    @staticmethod
    def _find_eoi(data, pos: int, n: int) -> int:
        """End of the image: walk the markers after the first SOS until EOI."""
        while pos < n:
            m = _RX_MARKER.search(data, pos)
            if m is None:
                return n
            i = m.start()
            code = data[i + 1]
            if code == 0xD9:
                return i + 2
            if code == 0x01 or i + 4 > n:
                pos = i + 2
                continue
            pos = i + 2 + max(struct.unpack_from(">H", data, i + 2)[0], 2)
        return n

    # ------------------------------------------------------------------ access
    @property
    def image_offset(self) -> int:
        return self.image_range[0]

    @property
    def image_size(self) -> int:
        return self.image_range[1] - self.image_range[0]

    @property
    def trailer_size(self) -> int:
        return (self.trailer_range[1] - self.trailer_range[0]) if self.keep_trailer else 0

    def _read(self, start: int, end: int) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(start)
            return f.read(end - start)

    def image_bytes(self) -> bytes:
        return self._read(*self.image_range)

    def trailer_head(self, n: int = 4096) -> bytes:
        s, e = self.trailer_range
        return self._read(s, min(e, s + n))

    def payload_sha256(self) -> str:
        """Hash of everything that defines the compressed image (tables, frame header, scans)."""
        h = hashlib.sha256()
        for s in self.segments:
            if not s.is_meta:
                h.update(bytes([0xFF, s.marker]))
                h.update(s.payload)
        with open(self.path, "rb") as f:
            f.seek(self.image_range[0])
            left = self.image_size
            while left > 0:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    break
                h.update(chunk)
                left -= len(chunk)
        return h.hexdigest()

    # ------------------------------------------------------------------ writing
    def write(self, dst: str) -> None:
        dst = str(dst)
        target = dst + ".part" if os.path.abspath(dst) == os.path.abspath(self.path) else dst
        self._fix_mpf()
        with open(self.path, "rb") as src, open(target, "wb") as out:
            out.write(b"\xff\xd8")
            for s in self.segments:
                if len(s.payload) > MAX_SEGMENT:
                    raise UnsupportedOperation(f"JPEG segment {s.label} would exceed 64 KB")
                out.write(bytes([0xFF, s.marker]) + struct.pack(">H", len(s.payload) + 2) + s.payload)
            ranges = [self.image_range] + ([self.trailer_range] if self.keep_trailer and self.new_trailer is None
                                           else [])
            for n, (start, end) in enumerate(ranges):
                src.seek(start)
                left = end - start
                while left > 0:
                    chunk = src.read(min(CHUNK, left))
                    if not chunk:
                        raise MalformedFile("Unexpected end of file while copying image data")
                    out.write(chunk)
                    left -= len(chunk)
            if self.keep_trailer and self.new_trailer is not None:
                out.write(self.new_trailer)
        if target != dst:
            os.replace(target, dst)

    def _fix_mpf(self) -> None:
        """Secondary pictures (gain maps, depth, stereo views) are addressed relative to the MPF header. When a
        segment between that header and the image data changes size, the offsets in the MP index are shifted."""
        if not self.keep_trailer:
            return
        for i, seg in enumerate(self.segments):
            if seg.label != "MPF" or seg.offset < 0:
                continue
            old_gap = self.image_range[0] - (seg.offset + 8)
            new_gap = (len(seg.payload) - 4) + sum(x.size for x in self.segments[i + 1:])
            delta = new_gap - old_gap
            moves = sorted(m for m in self.trailer_moves if m[1] != m[2])
            if not delta and not moves:
                return
            header = seg.offset + 8                             # old file position the offsets are relative to
            trailer = self.trailer_range[0]
            from app.containers.tiffexif import TiffBlob
            try:
                blob = TiffBlob(bytearray(seg.payload), 4)
            except (MalformedFile, UnsupportedOperation):
                return
            entry = blob.entry("IFD0", 0xB002)                  # MP Entry: 16 bytes per picture
            if entry is None or entry.inline or entry.value_size % 16:
                return
            buf = bytearray(seg.payload)
            for k in range(entry.value_size // 16):
                at = entry.value_pos + 16 * k + 8
                offset = struct.unpack_from(blob.bo + "I", buf, at)[0]
                if not offset:                                      # 0 = the first picture itself
                    continue
                inside = header + offset - trailer                  # position of this picture inside the trailer
                grown = sum(new - old for off, old, new in moves if off < inside)
                mine = next((m for m in moves if m[0] == inside), None)
                if mine is not None:
                    struct.pack_into(blob.bo + "I", buf, at - 4, mine[2])       # its size is stored in front
                if 0 < offset + delta + grown < 1 << 32:
                    struct.pack_into(blob.bo + "I", buf, at, offset + delta + grown)
            seg.payload = bytes(buf)
            return

    # ------------------------------------------------------------------ helpers
    def meta_insert_index(self) -> int:
        """Index at which a new APP1 segment should be inserted (after APP0/EXIF)."""
        idx = 0
        for i, s in enumerate(self.segments):
            if s.label in ("JFIF", "JFXX", "EXIF"):
                idx = i + 1
        return idx

    def key(self, seg: Segment) -> str:
        same = [s for s in self.segments if s.label == seg.label]
        return f"{seg.label}#{same.index(seg)}"

    def by_key(self, key: str) -> Optional[Segment]:
        label, _, idx = key.partition("#")
        same = [s for s in self.segments if s.label == label]
        i = int(idx or 0)
        return same[i] if i < len(same) else None

    # ------------------------------------------------------------ extended XMP
    def extended_xmp(self) -> Optional[tuple[str, bytes]]:
        """(GUID, reassembled data) of the extended XMP, if the file carries one."""
        parts: dict[str, list[tuple[int, bytes]]] = {}
        base = len(SIG_XMP_EXT)
        for s in self.segments:
            if s.label == "ExtendedXMP" and len(s.payload) >= base + 40:
                guid = s.payload[base:base + 32].decode("ascii", "replace")
                off = struct.unpack_from(">I", s.payload, base + 36)[0]
                parts.setdefault(guid, []).append((off, s.payload[base + 40:]))
        if not parts:
            return None
        guid, chunks = max(parts.items(), key=lambda kv: sum(len(c) for _o, c in kv[1]))
        return guid, b"".join(c for _o, c in sorted(chunks))

    def set_extended_xmp(self, data: Optional[bytes]) -> Optional[str]:
        """Replace (or remove, with None) the extended XMP. Returns the new GUID."""
        self.segments = [s for s in self.segments if s.label != "ExtendedXMP"]
        if not data:
            return None
        guid = hashlib.md5(data).hexdigest().upper()
        at = next((i + 1 for i, s in enumerate(self.segments) if s.label == "XMP"), self.meta_insert_index())
        for n, off in enumerate(range(0, len(data), EXT_CHUNK)):
            payload = SIG_XMP_EXT + guid.encode("ascii") + struct.pack(">II", len(data), off) + data[off:off + EXT_CHUNK]
            self.segments.insert(at + n, Segment(0xE1, payload, -1, "ExtendedXMP"))
        return guid


# ====================================================================== what follows the main image
def jpeg_extent(data, pos: int) -> Optional[int]:
    """End (exclusive) of the JPEG that starts at `pos` in `data`, or None when it is not a complete JPEG."""
    n = len(data)
    if bytes(data[pos:pos + 3]) != b"\xff\xd8\xff":
        return None
    p = pos + 2
    while True:
        if p + 4 > n or data[p] != 0xFF:
            return None
        while p + 1 < n and data[p + 1] == 0xFF:
            p += 1
        marker = data[p + 1]
        if marker == 0xDA:
            break
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            p += 2
            continue
        if marker == 0xD9:
            return p + 2
        length = struct.unpack_from(">H", data, p + 2)[0]
        if length < 2 or p + 2 + length > n:
            return None
        p += 2 + length
    while p < n:
        m = _RX_MARKER.search(data, p)
        if m is None:
            return None
        i = m.start()
        code = data[i + 1]
        if code == 0xD9:
            return i + 2
        if code == 0x01 or i + 4 > n:
            p = i + 2
            continue
        p = i + 2 + max(struct.unpack_from(">H", data, i + 2)[0], 2)
    return None


def mp4_extent(data, pos: int) -> Optional[int]:
    """End of the ISO BMFF file that starts at `pos` (it begins with an 'ftyp' box), or None."""
    n = len(data)
    if pos < 0 or pos + 8 > n or bytes(data[pos + 4:pos + 8]) != b"ftyp":
        return None
    p, boxes = pos, 0
    while p + 8 <= n:
        size, typ = struct.unpack_from(">I4s", data, p)
        if size == 1 and p + 16 <= n:
            size = struct.unpack_from(">Q", data, p + 8)[0]
        elif size == 0:
            size = n - p
        if size < 8 or p + size > n or not all(32 <= c < 127 for c in typ):
            break
        p += size
        boxes += 1
    return p if boxes >= 2 else None


def split_trailer(data: bytes) -> list[tuple[str, int, int]]:
    """Layout of the bytes behind the main image: ('jpeg' | 'mp4' | 'gap' | 'other', start, end) in order.

    'gap' is zero padding between items; 'other' is data this module does not understand (kept verbatim).
    """
    out: list[tuple[str, int, int]] = []
    pos, n = 0, len(data)
    while pos < n:
        if data[pos] == 0:
            end = pos
            while end < n and data[end] == 0:
                end += 1
            # the size field of an MP4 box starts with zero bytes: they belong to the video, not to the padding
            for lead in (3, 2, 1):
                start = end - lead
                if start >= pos and mp4_extent(data, start) is not None:
                    end = start
                    break
            if end > pos:
                out.append(("gap", pos, end))
                pos = end
                continue
        end = jpeg_extent(data, pos)
        kind = "jpeg"
        if end is None and pos + 8 <= n:
            end, kind = mp4_extent(data, pos), "mp4"
        if end is None:
            out.append(("other", pos, n))
            break
        out.append((kind, pos, end))
        pos = end
    return out
