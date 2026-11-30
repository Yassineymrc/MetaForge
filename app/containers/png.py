"""Native PNG / APNG chunk parser and writer.

Image data chunks (IDAT / fdAT) are never loaded: they are referenced by offset and
stream-copied, so file size is not limited and the image data is never decoded.
"""
from __future__ import annotations

import hashlib
import mmap
import os
import struct
import zlib
from dataclasses import dataclass
from typing import Optional

from app.core.models import MalformedFile, UnsupportedOperation

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MAX_TEXT = 256 * 1024 * 1024          # decompression-bomb guard for zTXt / iTXt
XMP_KEYWORD = "XML:com.adobe.xmp"
PAYLOAD_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"tRNS", b"acTL", b"fcTL", b"fdAT", b"IEND"}
LAZY_CHUNKS = {b"IDAT", b"fdAT"}
RENDERING_CHUNKS = {b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"sBIT", b"pHYs", b"cICP", b"mDCV", b"cLLI",
                    b"bKGD", b"sPLT", b"hIST"}
TEXT_CHUNKS = {b"tEXt", b"zTXt", b"iTXt"}
CHUNK = 4 * 1024 * 1024


def _inflate(data: bytes) -> bytes:
    d = zlib.decompressobj()
    out = d.decompress(data, MAX_TEXT)
    if d.unconsumed_tail:
        raise MalformedFile("Compressed PNG text exceeds the safety limit")
    return out


@dataclass
class Chunk:
    type: bytes
    data: Optional[bytes]           # None for image data that stays on disk
    offset: int
    length: int = -1

    def __post_init__(self):
        if self.length < 0:
            self.length = len(self.data or b"")

    @property
    def name(self) -> str:
        return self.type.decode("latin-1")

    @property
    def size(self) -> int:
        return (len(self.data) if self.data is not None else self.length) + 12

    def text(self) -> Optional[dict]:
        """Decode tEXt/zTXt/iTXt -> {'keyword', 'text', 'compressed', 'lang', 'tkey'}."""
        if self.type not in TEXT_CHUNKS or self.data is None:
            return None
        try:
            kw, _, rest = self.data.partition(b"\x00")
            keyword = kw.decode("latin-1")
            if self.type == b"tEXt":
                return {"keyword": keyword, "text": rest.decode("latin-1"), "compressed": False}
            if self.type == b"zTXt":
                return {"keyword": keyword, "text": _inflate(rest[1:]).decode("latin-1"), "compressed": True}
            comp_flag, _comp_method = rest[0], rest[1]
            lang, _, rest2 = rest[2:].partition(b"\x00")
            tkey, _, body = rest2.partition(b"\x00")
            if comp_flag:
                body = _inflate(body)
            return {"keyword": keyword, "text": body.decode("utf-8", errors="surrogateescape"),
                    "compressed": bool(comp_flag), "lang": lang, "tkey": tkey}
        except (IndexError, zlib.error, MalformedFile):
            return None     # undecodable or oversized text is treated as an opaque chunk

    def set_text(self, text: str) -> None:
        info = self.text()
        if info is None:
            raise UnsupportedOperation("Chunk is not an editable text chunk")
        kw = info["keyword"].encode("latin-1")
        if self.type == b"iTXt":
            body = text.encode("utf-8", errors="surrogateescape")
            flag = b"\x01\x00" if info["compressed"] else b"\x00\x00"
            if info["compressed"]:
                body = zlib.compress(body)
            self.data = kw + b"\x00" + flag + info.get("lang", b"") + b"\x00" + info.get("tkey", b"") + b"\x00" + body
            return
        try:
            body = text.encode("latin-1")
        except UnicodeEncodeError:
            # tEXt / zTXt are Latin-1 only: switch this chunk to the international form
            self.type = b"iTXt"
            self.data = kw + b"\x00\x00\x00\x00\x00" + text.encode("utf-8")
            return
        if self.type == b"zTXt":
            self.data = kw + b"\x00\x00" + zlib.compress(body)
        else:
            self.data = kw + b"\x00" + body


def make_text_chunk(keyword: str, text: str) -> Chunk:
    kw = keyword.encode("latin-1")[:79]
    try:
        return Chunk(b"tEXt", kw + b"\x00" + text.encode("latin-1"), -1)
    except UnicodeEncodeError:
        return Chunk(b"iTXt", kw + b"\x00\x00\x00\x00\x00" + text.encode("utf-8"), -1)


def make_xmp_chunk(packet: bytes) -> Chunk:
    return Chunk(b"iTXt", XMP_KEYWORD.encode() + b"\x00\x00\x00\x00\x00" + packet, -1)


class PngFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.chunks: list[Chunk] = []
        self.warnings: list[str] = []
        self.keep_trailer = True
        if self.size < 8:
            raise MalformedFile("Not a PNG file")
        with open(self.path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if data[:8] != PNG_SIG:
                raise MalformedFile("Not a PNG file")
            pos, n = 8, self.size
            while pos < n:
                if pos + 12 > n:
                    raise MalformedFile("Truncated PNG chunk")
                length, typ = struct.unpack_from(">I4s", data, pos)
                if length > 0x7FFFFFFF or pos + 12 + length > n:
                    raise MalformedFile(f"Invalid PNG chunk length at offset {pos}")
                if typ in LAZY_CHUNKS:
                    self.chunks.append(Chunk(typ, None, pos, length))
                else:
                    body = bytes(data[pos + 8:pos + 8 + length])
                    crc = struct.unpack_from(">I", data, pos + 8 + length)[0]
                    if zlib.crc32(typ + body) & 0xFFFFFFFF != crc:
                        self.warnings.append(f"CRC mismatch in chunk {typ.decode('latin-1')} at offset {pos}")
                    self.chunks.append(Chunk(typ, body, pos, length))
                pos += 12 + length
                if typ == b"IEND":
                    break
        self.trailer_range = (pos, self.size)
        if not self.chunks or self.chunks[0].type != b"IHDR" or self.chunks[-1].type != b"IEND":
            raise MalformedFile("PNG is missing IHDR or IEND")

    @property
    def trailer_size(self) -> int:
        return (self.trailer_range[1] - self.trailer_range[0]) if self.keep_trailer else 0

    @property
    def trailer_offset(self) -> int:
        return self.trailer_range[0]

    def trailer_head(self, n: int = 4096) -> bytes:
        with open(self.path, "rb") as f:
            f.seek(self.trailer_range[0])
            return f.read(min(n, self.trailer_range[1] - self.trailer_range[0]))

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

    def write(self, dst: str) -> None:
        dst = str(dst)
        target = dst + ".part" if os.path.abspath(dst) == os.path.abspath(self.path) else dst
        with open(self.path, "rb") as src, open(target, "wb") as out:
            out.write(PNG_SIG)
            for c in self.chunks:
                if c.data is None:
                    self._stream(src, c.offset, c.length + 12, out.write)      # verbatim, CRC included
                else:
                    out.write(struct.pack(">I", len(c.data)) + c.type + c.data +
                              struct.pack(">I", zlib.crc32(c.type + c.data) & 0xFFFFFFFF))
            if self.keep_trailer and self.trailer_range[1] > self.trailer_range[0]:
                self._stream(src, self.trailer_range[0], self.trailer_range[1] - self.trailer_range[0], out.write)
        if target != dst:
            os.replace(target, dst)

    @staticmethod
    def _ident(chunk: Chunk) -> str:
        t = chunk.text()
        return chunk.name + (":" + t["keyword"] if t else "")

    def key(self, chunk: Chunk) -> str:
        ident = self._ident(chunk)
        same = [c for c in self.chunks if self._ident(c) == ident]
        return f"{ident}#{next(i for i, c in enumerate(same) if c is chunk)}"

    def by_key(self, key: str) -> Optional[Chunk]:
        ident, _, idx = key.rpartition("#")
        same = [c for c in self.chunks if self._ident(c) == ident]
        i = int(idx or 0)
        return same[i] if i < len(same) else None

    def insert_before_idat(self, chunk: Chunk) -> None:
        for i, c in enumerate(self.chunks):
            if c.type == b"IDAT":
                self.chunks.insert(i, chunk)
                return
        self.chunks.insert(len(self.chunks) - 1, chunk)
