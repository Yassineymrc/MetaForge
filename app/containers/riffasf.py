"""Native AVI (RIFF) and ASF / WMV / WMA container editors.

AVI: header lists and metadata chunks are edited in memory, the 'movi' data lists are
stream-copied. When the layout changes, absolute offsets are recalculated: the legacy idx1
index (when it uses file offsets) and the OpenDML super index / standard index chunks.

ASF: the Header Object is rebuilt from its sub-objects; the Data Object and the index
objects, which use packet numbers and data-relative offsets, are stream-copied.
"""
from __future__ import annotations

import bisect
import hashlib
import os
import struct
from dataclasses import dataclass, field
from typing import Optional

from app.core.models import Cancelled, MalformedFile, UnsupportedOperation

CHUNK = 4 * 1024 * 1024
LOAD_LIMIT = 256 * 1024 * 1024


def _copy(src, out, start: int, size: int, patches: list[tuple[int, bytes]], cancel=None, sink=None) -> None:
    src.seek(start)
    left, cur = size, start
    while left > 0:
        if cancel and cancel():
            raise Cancelled("Operation cancelled")
        chunk = src.read(min(CHUNK, left))
        if not chunk:
            raise MalformedFile("Unexpected end of file while copying media data")
        if patches:
            ba = None
            end = cur + len(chunk)
            for off, data in patches:
                lo, hi = max(off, cur), min(off + len(data), end)      # the part of the patch inside this read
                if lo < hi:
                    ba = ba or bytearray(chunk)
                    ba[lo - cur:hi - cur] = data[lo - off:hi - off]
            if ba is not None:
                chunk = bytes(ba)
        (sink or out.write)(chunk)
        left -= len(chunk)
        cur += len(chunk)


# ================================================================================ AVI
@dataclass
class RChunk:
    id: bytes                               # chunk fourcc, or b"LIST"
    list_type: bytes = b""
    data: Optional[bytes] = None            # in-memory payload of a leaf chunk
    children: Optional[list["RChunk"]] = None
    offset: int = -1                        # absolute offset of the chunk header in the source
    size: int = 0                           # total size on disk including header and padding
    copy: bool = False                      # stream-copied from the source

    @property
    def name(self) -> str:
        return (self.list_type if self.id == b"LIST" else self.id).decode("latin-1")

    def find(self, cid: bytes, list_type: bytes = b"") -> Optional["RChunk"]:
        for c in self.children or []:
            if c.id == cid and (not list_type or c.list_type == list_type):
                return c
        return None

    def find_all(self, cid: bytes, list_type: bytes = b"") -> list["RChunk"]:
        return [c for c in self.children or [] if c.id == cid and (not list_type or c.list_type == list_type)]


def riff_serialize(c: RChunk) -> bytes:
    if c.children is not None:
        body = c.list_type + b"".join(riff_serialize(k) for k in c.children)
        return b"LIST" + struct.pack("<I", len(body)) + body
    data = c.data or b""
    return c.id + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")


def _parse_list(buf: bytes, base: int, start: int, end: int, depth: int = 0) -> list[RChunk]:
    out, p = [], start
    while p + 8 <= end:
        cid = buf[p:p + 4]
        size = struct.unpack_from("<I", buf, p + 4)[0]
        if p + 8 + size > end:
            size = end - p - 8                       # tolerate a truncated last chunk
        total = 8 + size + (size & 1)
        if cid == b"LIST" and size >= 4 and depth < 8:
            c = RChunk(b"LIST", buf[p + 8:p + 12], offset=base + p, size=total)
            c.children = _parse_list(buf, base, p + 12, p + 8 + size, depth + 1)
        else:
            c = RChunk(cid, data=buf[p + 8:p + 8 + size], offset=base + p, size=total)
        out.append(c)
        p += total
    return out


class AviFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.chunks: list[RChunk] = []          # children of the first RIFF 'AVI ' chunk
        self.extra: list[tuple[int, int]] = []  # (offset, size) of following RIFF 'AVIX' chunks and trailing bytes
        with open(self.path, "rb") as f:
            head = f.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"AVI ":
                raise MalformedFile("Not an AVI file")
            riff_end = min(self.size, 8 + struct.unpack_from("<I", head, 4)[0])
            p = 12
            while p + 8 <= riff_end:
                f.seek(p)
                h = f.read(12)
                cid, size = h[:4], struct.unpack_from("<I", h, 4)[0]
                clipped = p + 8 + size > riff_end
                if clipped:
                    size = riff_end - p - 8
                total = 8 + size + (0 if clipped else size & 1)       # a chunk cut off by the end has no pad byte
                total = min(total, self.size - p)
                is_movi = cid == b"LIST" and h[8:12] == b"movi"
                if is_movi or size > LOAD_LIMIT:
                    self.chunks.append(RChunk(cid, h[8:12] if cid == b"LIST" else b"", offset=p, size=total, copy=True))
                else:
                    f.seek(p)
                    self.chunks += _parse_list(f.read(total), p, 0, total)
                p += total
            self.riff_end = p
            if p < self.size:
                self.extra.append((p, self.size - p))
        self._orig = {id(c): c.offset for c in self.chunks}
        if self.movi is None:
            raise MalformedFile("AVI file has no movi list")

    @property
    def movi(self) -> Optional[RChunk]:
        return next((c for c in self.chunks if c.copy and c.list_type == b"movi"), None)

    @property
    def hdrl(self) -> Optional[RChunk]:
        return next((c for c in self.chunks if c.id == b"LIST" and c.list_type == b"hdrl" and not c.copy), None)

    def find(self, cid: bytes, list_type: bytes = b"") -> Optional[RChunk]:
        return next((c for c in self.chunks if c.id == cid and (not list_type or c.list_type == list_type)), None)

    def media_ranges(self) -> list[tuple[int, int]]:
        out = [(c.offset, c.offset + c.size) for c in self.chunks if c.copy]
        return out + [(o, o + n) for o, n in self.extra]

    def _index_fields(self, f) -> list[tuple[int, int]]:
        """Absolute (position, length) of every OpenDML base-offset field inside the copied media regions."""
        out = []
        hdrl = self.hdrl
        for strl in (hdrl.find_all(b"LIST", b"strl") if hdrl else []):
            indx = strl.find(b"indx")
            if indx is None or not indx.data or len(indx.data) < 24 or indx.data[3] != 0:
                continue
            n = struct.unpack_from("<I", indx.data, 4)[0]
            for i in range(n):
                p = 24 + 16 * i
                if p + 16 > len(indx.data):
                    break
                out.append((struct.unpack_from("<Q", indx.data, p)[0] + 8 + 12, 8))
        return [(pos, ln) for pos, ln in out if 0 < pos < self.size - ln]

    def media_sha256(self, cancel=None) -> str:
        """SHA-256 of all media data, leaving out the index base-offset fields that legitimately change."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            skips = sorted(self._index_fields(f))
            for start, end in self.media_ranges():
                cur = start
                for pos, ln in skips:
                    if start <= pos < end:
                        _copy(f, None, cur, pos - cur, [], cancel, h.update)
                        cur = pos + ln
                _copy(f, None, cur, end - cur, [], cancel, h.update)
        return h.hexdigest()

    def write(self, dst: str, progress=None, cancel=None) -> list[str]:
        notes: list[str] = []
        blobs = {id(c): riff_serialize(c) for c in self.chunks if not c.copy}
        ranges, pos = [], 12
        for c in self.chunks:
            if c.copy:
                ranges.append((c.offset, c.offset + c.size, pos))
            pos += c.size if c.copy else len(blobs[id(c)])
        new_riff_end = pos
        for off, size in self.extra:
            ranges.append((off, off + size, pos))
            pos += size
        ranges.sort()
        starts = [r[0] for r in ranges]

        def delta_for(off: int) -> Optional[int]:
            i = bisect.bisect_right(starts, off) - 1
            if i < 0 or off >= ranges[i][1]:
                return None
            return ranges[i][2] - ranges[i][0]

        moved = any(n != s for s, _e, n in ranges)
        patches: list[tuple[int, bytes]] = []
        if moved:
            with open(self.path, "rb") as f:
                fixed = self._fix_indexes(f, delta_for, patches)
            blobs = {id(c): riff_serialize(c) for c in self.chunks if not c.copy}
            notes.append(f"Media data was relocated (bytes unchanged); {fixed} index offset(s) recalculated")
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            if new_riff_end - 8 > 0xFFFFFFFF:
                raise UnsupportedOperation("The first RIFF chunk of this AVI would exceed 4 GiB")
            out.write(b"RIFF" + struct.pack("<I", new_riff_end - 8) + b"AVI ")
            for c in self.chunks:
                if c.copy:
                    _copy(src, out, c.offset, c.size, patches, cancel)
                else:
                    out.write(blobs[id(c)])
            for off, size in self.extra:
                _copy(src, out, off, size, patches, cancel)
        return notes

    def _fix_indexes(self, f, delta_for, patches: list) -> int:
        count = 0
        movi = self.movi
        d_movi = delta_for(movi.offset) or 0
        idx1 = self.find(b"idx1")
        if idx1 is not None and idx1.data and len(idx1.data) >= 16 and d_movi:
            first = struct.unpack_from("<I", idx1.data, 8)[0]
            f.seek(first)
            absolute = f.read(4) == idx1.data[:4] and first > movi.offset
            if absolute:                         # offsets are file positions rather than movi-relative
                ba = bytearray(idx1.data)
                for p in range(0, len(ba) - 15, 16):
                    v = struct.unpack_from("<I", ba, p + 8)[0] + d_movi
                    if not 0 <= v <= 0xFFFFFFFF:
                        raise UnsupportedOperation("Legacy AVI index offset overflows 32 bits")
                    struct.pack_into("<I", ba, p + 8, v)
                    count += 1
                idx1.data = bytes(ba)
        hdrl = self.hdrl
        for strl in (hdrl.find_all(b"LIST", b"strl") if hdrl else []):
            indx = strl.find(b"indx")
            if indx is None or not indx.data or len(indx.data) < 24:
                continue
            ba = bytearray(indx.data)
            if ba[3] == 0:                       # super index: entries point at ix## chunks inside the media data
                n = struct.unpack_from("<I", ba, 4)[0]
                for i in range(n):
                    p = 24 + 16 * i
                    if p + 16 > len(ba):
                        break
                    off = struct.unpack_from("<Q", ba, p)[0]
                    d = delta_for(off)
                    if not d:
                        continue
                    struct.pack_into("<Q", ba, p, off + d)
                    f.seek(off + 8 + 12)
                    raw = f.read(8)
                    if len(raw) == 8:
                        base = struct.unpack("<Q", raw)[0]
                        patches.append((off + 8 + 12, struct.pack("<Q", base + (delta_for(base) or d))))
                    count += 1
            elif ba[3] == 1:                     # a single standard index stored in the header
                base = struct.unpack_from("<Q", ba, 12)[0]
                d = delta_for(base)
                if d:
                    struct.pack_into("<Q", ba, 12, base + d)
                    count += 1
            indx.data = bytes(ba)
        return count


def riff_text(data: bytes) -> str:
    raw = data.split(b"\x00", 1)[0] if data.endswith(b"\x00") or b"\x00" in data else data
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


# ================================================================================ ASF
def _guid(text: str) -> bytes:
    a, b, c, d, e = text.split("-")
    return bytes.fromhex(a)[::-1] + bytes.fromhex(b)[::-1] + bytes.fromhex(c)[::-1] + bytes.fromhex(d) + bytes.fromhex(e)


G_HEADER = _guid("75B22630-668E-11CF-A6D9-00AA0062CE6C")
G_DATA = _guid("75B22636-668E-11CF-A6D9-00AA0062CE6C")
G_FILE_PROPS = _guid("8CABDCA1-A947-11CF-8EE4-00C00C205365")
G_CONTENT_DESC = _guid("75B22633-668E-11CF-A6D9-00AA0062CE6C")
G_EXT_CONTENT = _guid("D2D0A440-E307-11D2-97F0-00A0C95EA850")
G_HEADER_EXT = _guid("5FBF03B5-A92E-11CF-8EE3-00C00C205365")
G_METADATA = _guid("C5F8CBEA-5BAF-4877-8467-AA8C44FA4CCA")
G_METADATA_LIB = _guid("44231C94-9498-49D1-A141-1D134E457054")
G_CODEC_LIST = _guid("86D15240-311D-11D0-A3A4-00A0C90348F6")
G_PADDING = _guid("1806D474-CADF-4509-A4BA-9AABCB96AAE8")
G_CONTENT_ENC = _guid("2211B3FB-BD23-11D2-B4B7-00A0C955FC6E")
ASF_NAMES = {G_FILE_PROPS: "File Properties", G_CONTENT_DESC: "Content Description",
             G_EXT_CONTENT: "Extended Content Description", G_HEADER_EXT: "Header Extension",
             G_METADATA: "Metadata", G_METADATA_LIB: "Metadata Library", G_CODEC_LIST: "Codec List",
             G_PADDING: "Padding", G_CONTENT_ENC: "Content Encryption",
             _guid("B7DC0791-A9B7-11CF-8EE6-00C00C205365"): "Stream Properties",
             _guid("7BF875CE-468D-11D1-8D82-006097C9A2B2"): "Stream Bitrate Properties",
             _guid("14E6A5CB-C672-4332-8399-A96952065B5A"): "Extended Stream Properties",
             _guid("F487CD01-A951-11CF-8EE6-00C00C205365"): "Marker",
             _guid("1EFB1A30-0B62-11D0-A39B-00A0C90348F6"): "Script Command"}
CD_FIELDS = ("Title", "Author", "Copyright", "Description", "Rating")
FILETIME_EPOCH_DIFF = 116444736000000000


@dataclass
class AsfObject:
    guid: bytes
    data: bytes                             # payload after the 24-byte object header
    offset: int = -1
    children: Optional[list["AsfObject"]] = None       # only for the Header Extension object

    def pack(self) -> bytes:
        payload = self.data
        if self.children is not None:
            inner = b"".join(c.pack() for c in self.children)
            payload = self.data[:18] + struct.pack("<I", len(inner)) + inner
        return self.guid + struct.pack("<Q", 24 + len(payload)) + payload


def _asf_objects(buf: bytes, base: int) -> list[AsfObject]:
    out, p = [], 0
    while p + 24 <= len(buf):
        guid = buf[p:p + 16]
        size = struct.unpack_from("<Q", buf, p + 16)[0]
        if size < 24 or p + size > len(buf):
            raise MalformedFile("Corrupt ASF header object")
        out.append(AsfObject(guid, buf[p + 24:p + size], base + p))
        p += size
    return out


def utf16z(text: str) -> bytes:
    return text.encode("utf-16-le") + b"\x00\x00"


def from_utf16(data: bytes) -> str:
    return data.decode("utf-16-le", errors="replace").split("\x00", 1)[0]


@dataclass
class AsfAttr:
    name: str
    type: int
    value: bytes
    stream: int = 0
    lang: int = 0

    def text(self) -> str:
        if self.type == 0:
            return from_utf16(self.value)
        if self.type in (2, 3, 4, 5) and self.value:
            return str(int.from_bytes(self.value, "little"))
        return f"(Binary data {len(self.value)} bytes)"


class AsfFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        with open(self.path, "rb") as f:
            head = f.read(30)
            if len(head) < 30 or head[:16] != G_HEADER:
                raise MalformedFile("Not an ASF / WMV file")
            self.header_size = struct.unpack_from("<Q", head, 16)[0]
            if self.header_size < 30 or self.header_size > self.size:
                raise MalformedFile("Corrupt ASF header size")
            self.header_tail = head[28:30]          # two reserved bytes
            self.objects = _asf_objects(f.read(self.header_size - 30), 30)
            self.data_offset = self.header_size
            dh = f.read(50)
            self.has_data = dh[:16] == G_DATA
        for o in self.objects:
            if o.guid == G_HEADER_EXT and len(o.data) >= 22:
                o.children = _asf_objects(o.data[22:22 + struct.unpack_from("<I", o.data, 18)[0]], o.offset + 46)
        self.new_file_id: Optional[bytes] = None

    def find(self, guid: bytes) -> Optional[AsfObject]:
        return next((o for o in self.objects if o.guid == guid), None)

    def ext_children(self) -> list[AsfObject]:
        he = self.find(G_HEADER_EXT)
        return he.children if he is not None and he.children is not None else []

    # ---- Content Description
    def content_description(self) -> dict[str, str]:
        o = self.find(G_CONTENT_DESC)
        if o is None or len(o.data) < 10:
            return {}
        lens = struct.unpack_from("<5H", o.data, 0)
        out, p = {}, 10
        for name, ln in zip(CD_FIELDS, lens):
            out[name] = from_utf16(o.data[p:p + ln])
            p += ln
        return out

    def set_content_description(self, values: dict[str, str]) -> None:
        o = self.find(G_CONTENT_DESC)
        if not any(values.get(n) for n in CD_FIELDS):
            self.objects = [x for x in self.objects if x is not o]
            return
        parts = [utf16z(values.get(n, "")) if values.get(n) else b"" for n in CD_FIELDS]
        data = struct.pack("<5H", *(len(p) for p in parts)) + b"".join(parts)
        if o is None:
            self.objects.append(AsfObject(G_CONTENT_DESC, data))
        else:
            o.data = data

    # ---- Extended Content Description
    def extended(self) -> list[AsfAttr]:
        o = self.find(G_EXT_CONTENT)
        out: list[AsfAttr] = []
        if o is None or len(o.data) < 2:
            return out
        n, p = struct.unpack_from("<H", o.data, 0)[0], 2
        try:
            for _ in range(n):
                nl = struct.unpack_from("<H", o.data, p)[0]
                name = from_utf16(o.data[p + 2:p + 2 + nl])
                p += 2 + nl
                typ, vl = struct.unpack_from("<HH", o.data, p)
                out.append(AsfAttr(name, typ, o.data[p + 4:p + 4 + vl]))
                p += 4 + vl
        except struct.error:
            raise MalformedFile("Corrupt ASF extended content description") from None
        return out

    def set_extended(self, attrs: list[AsfAttr]) -> None:
        o = self.find(G_EXT_CONTENT)
        if not attrs:
            self.objects = [x for x in self.objects if x is not o]
            return
        body = struct.pack("<H", len(attrs))
        for a in attrs:
            nm = utf16z(a.name)
            if len(a.value) > 0xFFFF:
                raise UnsupportedOperation("Value too large for the extended content description (64 KB)")
            body += struct.pack("<H", len(nm)) + nm + struct.pack("<HH", a.type, len(a.value)) + a.value
        if o is None:
            self.objects.append(AsfObject(G_EXT_CONTENT, body))
        else:
            o.data = body

    # ---- Metadata / Metadata Library objects (inside the Header Extension)
    def metadata(self, guid: bytes) -> list[AsfAttr]:
        o = next((c for c in self.ext_children() if c.guid == guid), None)
        out: list[AsfAttr] = []
        if o is None or len(o.data) < 2:
            return out
        n, p = struct.unpack_from("<H", o.data, 0)[0], 2
        try:
            for _ in range(n):
                lang, stream, nl, typ, vl = struct.unpack_from("<HHHHI", o.data, p)
                p += 12
                name = from_utf16(o.data[p:p + nl])
                p += nl
                out.append(AsfAttr(name, typ, o.data[p:p + vl], stream, lang))
                p += vl
        except struct.error:
            raise MalformedFile("Corrupt ASF metadata object") from None
        return out

    def set_metadata(self, guid: bytes, attrs: list[AsfAttr]) -> None:
        he = self.find(G_HEADER_EXT)
        o = next((c for c in self.ext_children() if c.guid == guid), None)
        if o is None:
            return
        if not attrs:
            he.children = [c for c in he.children if c is not o]
            return
        body = struct.pack("<H", len(attrs))
        for a in attrs:
            nm = utf16z(a.name)
            body += struct.pack("<HHHHI", a.lang, a.stream, len(nm), a.type, len(a.value)) + nm + a.value
        o.data = body

    # ---- Codec list
    def codecs(self) -> list[dict]:
        o = self.find(G_CODEC_LIST)
        out = []
        if o is None or len(o.data) < 20:
            return out
        n, p = struct.unpack_from("<I", o.data, 16)[0], 20
        try:
            for _ in range(n):
                typ, nl = struct.unpack_from("<HH", o.data, p)
                name = o.data[p + 4:p + 4 + 2 * nl]
                p += 4 + 2 * nl
                dl = struct.unpack_from("<H", o.data, p)[0]
                desc = o.data[p + 2:p + 2 + 2 * dl]
                p += 2 + 2 * dl
                il = struct.unpack_from("<H", o.data, p)[0]
                info = o.data[p + 2:p + 2 + il]
                p += 2 + il
                out.append({"type": typ, "name": from_utf16(name), "desc": from_utf16(desc), "info": info})
        except struct.error:
            raise MalformedFile("Corrupt ASF codec list") from None
        return out

    def set_codecs(self, codecs: list[dict]) -> None:
        o = self.find(G_CODEC_LIST)
        body = o.data[:16] + struct.pack("<I", len(codecs))
        for c in codecs:
            nm, ds = utf16z(c["name"]), utf16z(c["desc"])
            body += struct.pack("<HH", c["type"], len(nm) // 2) + nm + struct.pack("<H", len(ds) // 2) + ds \
                + struct.pack("<H", len(c["info"])) + c["info"]
        o.data = body

    # ---- File properties
    def file_props(self) -> Optional[dict]:
        o = self.find(G_FILE_PROPS)
        if o is None or len(o.data) < 80:
            return None
        return {"file_id": o.data[:16], "creation": struct.unpack_from("<Q", o.data, 24)[0]}

    def set_creation(self, filetime: int) -> None:
        o = self.find(G_FILE_PROPS)
        o.data = o.data[:24] + struct.pack("<Q", filetime) + o.data[32:]

    def set_file_id(self, guid: bytes) -> None:
        o = self.find(G_FILE_PROPS)
        o.data = guid + o.data[16:]
        self.new_file_id = guid

    def media_range(self) -> tuple[int, int]:
        return self.data_offset, self.size

    def media_sha256(self, cancel=None) -> str:
        """Data and index objects, leaving out the File ID copy stored in the Data Object header."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            start, end = self.media_range()
            if self.has_data and end - start >= 40:
                _copy(f, None, start, 24, [], cancel, h.update)
                _copy(f, None, start + 40, end - start - 40, [], cancel, h.update)
            else:
                _copy(f, None, start, end - start, [], cancel, h.update)
        return h.hexdigest()

    def write(self, dst: str, cancel=None) -> list[str]:
        body = b"".join(o.pack() for o in self.objects)
        new_header = 30 + len(body)
        delta = new_header - self.header_size
        fp = self.find(G_FILE_PROPS)
        if fp is not None and delta:
            fp.data = fp.data[:16] + struct.pack("<Q", struct.unpack_from("<Q", fp.data, 16)[0] + delta) + fp.data[24:]
            body = b"".join(o.pack() for o in self.objects)
        patches = []
        if self.new_file_id is not None and self.has_data:
            patches.append((self.data_offset + 24, self.new_file_id))
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            out.write(G_HEADER + struct.pack("<QI", new_header, len(self.objects)) + self.header_tail + body)
            _copy(src, out, self.data_offset, self.size - self.data_offset, patches, cancel)
        return ["Header object rebuilt; data packets relocated (bytes unchanged)"] if delta else []
