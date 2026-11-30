"""Top-level box files that are not movies: JPEG 2000 (JP2 / JPX) and JPEG XL containers.

Both use the ISO box syntax (size, type, optional 64-bit size, optional UUID) but none of the movie structures,
and neither stores absolute file offsets for its image data (JPX fragment tables are the one exception and are
detected). Boxes are located, never loaded: payloads are read on demand and stream-copied on write, so a
multi-gigabyte codestream costs no memory.
"""
from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass
from typing import Optional

from app.core.models import Cancelled, MalformedFile

CHUNK = 4 * 1024 * 1024
JP2_SIGNATURE = b"\x00\x00\x00\x0cjP  \r\n\x87\n"
JXL_SIGNATURE = b"\x00\x00\x00\x0cJXL \r\n\x87\n"
JXL_CODESTREAM = b"\xff\x0a"
J2K_CODESTREAM = b"\xff\x4f\xff\x51"
UUID_XMP = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
UUID_EXIF = b"JpgTiffExif->JP2"
UUID_IPTC = bytes.fromhex("33c7a4d2b81d4723a0baf1a3e097ad38")
UUID_PHOTOSHOP = bytes.fromhex("2c4c010085044 0b9a03e562148d6dfeb".replace(" ", ""))


@dataclass
class TopBox:
    type: bytes
    offset: int                 # of the box header in the source file (-1 for a new box)
    size: int                   # total size in the source file
    hdr: int                    # header size including a UUID
    uuid: bytes = b""
    to_end: bool = False        # header says "extends to the end of the file"
    data: Optional[bytes] = None        # replacement payload (None: copied from the source file)
    removed: bool = False
    inner: bytes = b""          # 'brob' boxes: type of the compressed box inside
    wrapped: bool = False       # payload exists in the source file, the header does not (see BoxFile.wrap)

    @property
    def payload_offset(self) -> int:
        return self.offset + self.hdr

    @property
    def payload_size(self) -> int:
        return len(self.data) if self.data is not None else self.size - self.hdr


class BoxFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.boxes: list[TopBox] = []
        self.patches: list[tuple[int, bytes]] = []      # same-length overwrites inside copied payloads
        with open(self.path, "rb") as f:
            pos = 0
            while pos + 8 <= self.size:
                f.seek(pos)
                head = f.read(32)
                size, typ = struct.unpack_from(">I4s", head, 0)
                hdr, to_end = 8, False
                if size == 1:
                    if len(head) < 16:
                        raise MalformedFile("Truncated box header")
                    size, hdr = struct.unpack_from(">Q", head, 8)[0], 16
                elif size == 0:
                    size, to_end = self.size - pos, True
                uuid = b""
                if typ == b"uuid":
                    uuid = head[hdr:hdr + 16]
                    hdr += 16
                if size < hdr or pos + size > self.size or not all(32 <= c < 127 for c in typ):
                    raise MalformedFile(f"Invalid box at offset {pos}")
                self.boxes.append(TopBox(typ, pos, size, hdr, uuid, to_end,
                                         inner=head[hdr:hdr + 4] if typ == b"brob" else b""))
                pos += size
            if pos != self.size:
                raise MalformedFile(f"{self.size - pos} bytes after the last box are not a box")
        if not self.boxes:
            raise MalformedFile("No boxes found")

    @classmethod
    def wrap(cls, path: str, leading: list, typ: bytes) -> "BoxFile":
        """Treat a file that is not a box file as the payload of one box `typ`, behind new `leading` boxes."""
        bf = cls.__new__(cls)
        bf.path, bf.size, bf.patches = str(path), os.path.getsize(path), []
        bf.boxes = [TopBox(t, -1, 0, 8, data=d) for t, d in leading]
        bf.boxes.append(TopBox(typ, -8, bf.size + 8, 8, wrapped=True))
        return bf

    # ------------------------------------------------------------------ access
    def live(self) -> list[TopBox]:
        return [b for b in self.boxes if not b.removed]

    def find(self, typ: bytes, uuid: bytes = b"") -> Optional[TopBox]:
        return next((b for b in self.live() if b.type == typ and (not uuid or b.uuid == uuid)), None)

    def payload(self, box: TopBox, limit: Optional[int] = None) -> bytes:
        if box.data is not None:
            return box.data if limit is None else box.data[:limit]
        n = box.size - box.hdr if limit is None else min(limit, box.size - box.hdr)
        with open(self.path, "rb") as f:
            f.seek(box.payload_offset)
            return f.read(n)

    def add(self, typ: bytes, data: bytes, uuid: bytes = b"", before: tuple = ()) -> TopBox:
        """Insert a new box in front of the first box whose type is in `before` (or at the end)."""
        box = TopBox(typ, -1, 0, 8 + (16 if uuid else 0), uuid, data=data)
        at = next((i for i, b in enumerate(self.boxes) if not b.removed and b.type in before), len(self.boxes))
        self.boxes.insert(at, box)
        return box

    @staticmethod
    def _ident(box: TopBox) -> str:
        name = box.type.decode("latin-1").strip() or "box"
        if box.uuid:
            return f"{name}-{box.uuid.hex()}"
        return f"{name}-{box.inner.decode('latin-1').strip()}" if box.inner else name

    def key(self, box: TopBox) -> str:
        """Stable name of a box: its kind plus its position among the boxes of the same kind in the file."""
        ident = self._ident(box)
        same = [b for b in self.boxes if b.offset >= 0 and not b.wrapped and self._ident(b) == ident]
        return f"{ident}#{same.index(box)}"

    def by_key(self, key: str) -> Optional[TopBox]:
        return next((b for b in self.boxes if b.offset >= 0 and not b.wrapped and self.key(b) == key), None)

    def changed(self) -> bool:
        return any(b.removed or b.data is not None or b.wrapped for b in self.boxes)

    # ------------------------------------------------------------------ output
    def sha256(self, types: set, cancel=None) -> str:
        """SHA-256 over the payloads of every box of the given types, in file order."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for b in self.live():
                if b.type not in types:
                    continue
                h.update(b.type)
                if b.data is not None:
                    h.update(b.data)
                    continue
                f.seek(b.payload_offset)
                left = b.size - b.hdr
                while left > 0:
                    if cancel and cancel():
                        raise Cancelled("Operation cancelled")
                    chunk = f.read(min(CHUNK, left))
                    if not chunk:
                        raise MalformedFile("Unexpected end of file")
                    h.update(chunk)
                    left -= len(chunk)
        return h.hexdigest()

    def write(self, dst: str, cancel=None) -> None:
        out_boxes = self.live()
        patches = sorted(self.patches)
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            for n, b in enumerate(out_boxes):
                last = n == len(out_boxes) - 1
                if b.data is not None:
                    total = 8 + len(b.uuid) + len(b.data)
                    out.write((struct.pack(">I4s", total, b.type) if total <= 0xFFFFFFFF
                               else struct.pack(">I4sQ", 1, b.type, total + 8)) + b.uuid + b.data)
                    continue
                start, length = b.offset, b.size
                if b.wrapped or (b.to_end and not last):
                    # "to the end of the file" is no longer true: write the header with the real size
                    payload = b.size - b.hdr
                    out.write((struct.pack(">I4s", payload + 8 + len(b.uuid), b.type) if payload + 24 <= 0xFFFFFFFF
                               else struct.pack(">I4sQ", 1, b.type, payload + 16 + len(b.uuid))) + b.uuid)
                    start, length = b.payload_offset, payload
                src.seek(start)
                pos, left = start, length
                while left > 0:
                    if cancel and cancel():
                        raise Cancelled("Operation cancelled")
                    chunk = src.read(min(CHUNK, left))
                    if not chunk:
                        raise MalformedFile("Unexpected end of file while copying image data")
                    end = pos + len(chunk)
                    buf = None
                    for off, data in patches:
                        lo, hi = max(off, pos), min(off + len(data), end)
                        if lo < hi:
                            buf = buf or bytearray(chunk)
                            buf[lo - pos:hi - pos] = data[lo - off:hi - off]
                    out.write(bytes(buf) if buf is not None else chunk)
                    pos, left = end, left - len(chunk)


def codestream_comments(data: bytes, base: int) -> list[tuple[int, int, bool, str]]:
    """COM marker segments in the main header of a JPEG 2000 codestream.

    Returns [(absolute offset of the text, length, is text, text)]. `data` is the start of the codestream and
    `base` its absolute file offset.
    """
    out = []
    if data[:2] != b"\xff\x4f":
        return out
    p = 2
    while p + 4 <= len(data):
        if data[p] != 0xFF:
            break
        marker = data[p + 1]
        if marker in (0x90, 0x93, 0xD9):          # start of tile-part / data: the main header is over
            break
        length = struct.unpack_from(">H", data, p + 2)[0]
        if length < 2 or p + 2 + length > len(data):
            break
        if marker == 0x64 and length >= 4:
            latin = struct.unpack_from(">H", data, p + 4)[0] == 1
            body = data[p + 6:p + 2 + length]
            out.append((base + p + 6, len(body), latin, body.decode("latin-1") if latin else f"(binary, {len(body)} bytes)"))
        p += 2 + length
    return out
