"""Native WebP (RIFF) chunk parser and writer.

Bitstream and animation chunks are referenced by offset and stream-copied; they are
never decoded. A simple-format file is upgraded to the extended (VP8X) layout natively
when a metadata chunk has to be added.
"""
from __future__ import annotations

import hashlib
import mmap
import os
import struct
from dataclasses import dataclass
from typing import Optional

from app.core.models import MalformedFile, UnsupportedOperation

PAYLOAD_CHUNKS = {b"VP8 ", b"VP8L", b"ALPH", b"ANIM", b"ANMF"}
LAZY_CHUNKS = {b"VP8 ", b"VP8L", b"ALPH", b"ANMF"}
FLAG_ICC, FLAG_ALPHA, FLAG_EXIF, FLAG_XMP, FLAG_ANIM = 0x20, 0x10, 0x08, 0x04, 0x02
CHUNK = 4 * 1024 * 1024


@dataclass
class RiffChunk:
    type: bytes
    data: Optional[bytes]           # None for bitstream data that stays on disk
    offset: int
    length: int = -1

    def __post_init__(self):
        if self.length < 0:
            self.length = len(self.data or b"")

    @property
    def name(self) -> str:
        return self.type.decode("latin-1")

    @property
    def data_len(self) -> int:
        return len(self.data) if self.data is not None else self.length

    @property
    def size(self) -> int:
        return 8 + self.data_len + (self.data_len & 1)


class WebpFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.chunks: list[RiffChunk] = []
        if self.size < 12:
            raise MalformedFile("Not a WebP file")
        with open(self.path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
                raise MalformedFile("Not a WebP file")
            riff_size = struct.unpack_from("<I", data, 4)[0]
            end = min(self.size, 8 + riff_size)
            pos = 12
            while pos + 8 <= end:
                typ = bytes(data[pos:pos + 4])
                size = struct.unpack_from("<I", data, pos + 4)[0]
                if pos + 8 + size > end:
                    raise MalformedFile(f"Invalid WebP chunk size at offset {pos}")
                if typ in LAZY_CHUNKS:
                    self.chunks.append(RiffChunk(typ, None, pos, size))
                else:
                    self.chunks.append(RiffChunk(typ, bytes(data[pos + 8:pos + 8 + size]), pos, size))
                pos += 8 + size + (size & 1)
            self.trailer_range = (max(pos, end), self.size)
        if not any(c.type in (b"VP8 ", b"VP8L", b"ANMF") for c in self.chunks):
            raise MalformedFile("WebP has no image data")

    @property
    def vp8x(self) -> Optional[RiffChunk]:
        return next((c for c in self.chunks if c.type == b"VP8X"), None)

    def find(self, typ: bytes) -> Optional[RiffChunk]:
        return next((c for c in self.chunks if c.type == typ), None)

    def _read(self, offset: int, size: int) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(offset)
            return f.read(size)

    def _stream(self, src, start: int, size: int, sink) -> None:
        src.seek(start)
        left = size
        while left > 0:
            chunk = src.read(min(CHUNK, left))
            if not chunk:
                raise MalformedFile("Unexpected end of file while reading image data")
            sink(chunk)
            left -= len(chunk)

    def payload_sha256(self) -> str:
        h = hashlib.sha256()
        with open(self.path, "rb") as src:
            for c in self.chunks:
                if c.type in PAYLOAD_CHUNKS:
                    h.update(c.type)
                    if c.data is None:
                        self._stream(src, c.offset + 8, c.length, h.update)
                    else:
                        h.update(c.data)
        return h.hexdigest()

    def ensure_vp8x(self) -> None:
        """Upgrade a simple-format file to the extended layout (adds only the 18-byte VP8X header chunk)."""
        if self.vp8x is not None:
            return
        first = next(c for c in self.chunks if c.type in (b"VP8 ", b"VP8L"))
        head = self._read(first.offset + 8, 16)
        flags = 0
        if first.type == b"VP8 ":
            if len(head) < 10 or head[3:6] != b"\x9d\x01\x2a":
                raise UnsupportedOperation("Cannot read the dimensions of this lossy WebP bitstream")
            w, h = struct.unpack_from("<HH", head, 6)
            w, h = w & 0x3FFF, h & 0x3FFF
        else:
            if len(head) < 5 or head[0] != 0x2F:
                raise UnsupportedOperation("Cannot read the dimensions of this lossless WebP bitstream")
            bits = struct.unpack_from("<I", head, 1)[0]
            w, h = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if (bits >> 28) & 1:
                flags |= FLAG_ALPHA
        data = bytes([flags, 0, 0, 0]) + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
        self.chunks.insert(0, RiffChunk(b"VP8X", data, -1))

    def _sync_flags(self) -> None:
        vp8x = self.vp8x
        if vp8x is None:
            return
        flags = vp8x.data[0]
        for bit, typ in ((FLAG_ICC, b"ICCP"), (FLAG_EXIF, b"EXIF"), (FLAG_XMP, b"XMP ")):
            if self.find(typ) is not None:
                flags |= bit
            else:
                flags &= ~bit & 0xFF
        vp8x.data = bytes([flags]) + vp8x.data[1:]

    def write(self, dst: str) -> None:
        if self.vp8x is None and any(c.type in (b"EXIF", b"XMP ", b"ICCP") for c in self.chunks):
            self.ensure_vp8x()
        self._sync_flags()
        body_size = 4 + sum(c.size for c in self.chunks)
        if body_size > 0xFFFFFFFF:
            raise UnsupportedOperation("WebP files cannot exceed 4 GiB (RIFF size field)")
        dst = str(dst)
        target = dst + ".part" if os.path.abspath(dst) == os.path.abspath(self.path) else dst
        with open(self.path, "rb") as src, open(target, "wb") as out:
            out.write(b"RIFF" + struct.pack("<I", body_size) + b"WEBP")
            for c in self.chunks:
                out.write(c.type + struct.pack("<I", c.data_len))
                if c.data is None:
                    self._stream(src, c.offset + 8, c.length, out.write)
                else:
                    out.write(c.data)
                if c.data_len & 1:
                    out.write(b"\x00")
            if self.trailer_range[1] > self.trailer_range[0]:
                self._stream(src, self.trailer_range[0], self.trailer_range[1] - self.trailer_range[0], out.write)
        if target != dst:
            os.replace(target, dst)

    def set_chunk(self, typ: bytes, data: bytes) -> None:
        existing = self.find(typ)
        if existing is not None:
            existing.data = data
            return
        self.ensure_vp8x()
        new = RiffChunk(typ, data, -1)
        if typ == b"EXIF":                      # EXIF goes before XMP, both after the image data
            xmp = self.find(b"XMP ")
            if xmp is not None:
                self.chunks.insert(self.chunks.index(xmp), new)
                return
        self.chunks.append(new)

    def key(self, chunk: RiffChunk) -> str:
        same = [c for c in self.chunks if c.type == chunk.type]
        return f"{chunk.name}#{next(i for i, c in enumerate(same) if c is chunk)}"

    def by_key(self, key: str) -> Optional[RiffChunk]:
        name, _, idx = key.rpartition("#")
        same = [c for c in self.chunks if c.name == name]
        i = int(idx or 0)
        return same[i] if i < len(same) else None
