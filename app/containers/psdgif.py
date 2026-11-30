"""Native Photoshop (PSD / PSB) and GIF container modules.

Both formats store metadata in self-contained blocks without absolute offsets, so blocks
can be removed, replaced or added while everything else is stream-copied unchanged.
"""
from __future__ import annotations

import hashlib
import mmap
import os
import struct
from dataclasses import dataclass
from typing import Optional

from app.core.models import MalformedFile, UnsupportedOperation

CHUNK = 4 * 1024 * 1024


def _stream(src, start: int, size: int, sink) -> None:
    src.seek(start)
    left = size
    while left > 0:
        chunk = src.read(min(CHUNK, left))
        if not chunk:
            raise MalformedFile("Unexpected end of file while reading image data")
        sink(chunk)
        left -= len(chunk)


# ================================================================================ PSD
RES_IPTC, RES_THUMB, RES_THUMB_OLD, RES_ICC, RES_EXIF, RES_EXIF3, RES_XMP = 0x0404, 0x040C, 0x0409, 0x040F, 0x0422, 0x0423, 0x0424
RES_NAMES = {
    0x03ED: "ResolutionInfo", 0x03EE: "AlphaChannelNames", 0x03F3: "PrintFlags", 0x0400: "LayerState",
    0x0402: "LayerGroups", 0x0404: "IPTC", 0x0406: "JPEGQuality", 0x0408: "GridAndGuides", 0x0409: "Thumbnail (old)",
    0x040A: "CopyrightFlag", 0x040B: "URL", 0x040C: "Thumbnail", 0x040D: "GlobalAngle", 0x040F: "ICCProfile",
    0x0411: "ICCUntagged", 0x0414: "DocumentIDSeed", 0x0415: "UnicodeAlphaNames", 0x0419: "GlobalAltitude",
    0x041A: "Slices", 0x041B: "WorkflowURL", 0x041D: "AlphaIdentifiers", 0x041E: "URLList", 0x0421: "VersionInfo",
    0x0422: "EXIF", 0x0423: "EXIF (3)", 0x0424: "XMP", 0x0425: "CaptionDigest", 0x0426: "PrintScale",
    0x0428: "PixelAspectRatio", 0x042D: "LayerSelectionIDs", 0x0430: "LayerGroupsEnabled", 0x0435: "DisplayInfo",
    0x0436: "OnionSkins", 0x0438: "CountInformation", 0x043A: "PrintInformation", 0x043B: "PrintStyle",
    0x043C: "MacNSPrintInfo", 0x043D: "WindowsDEVMODE", 0x0BB7: "ClippingPathName", 0x1B58: "ImageReadyData",
    0x1F40: "LightroomWorkflow", 0x2710: "PrintFlagsInfo",
}
# resources that are descriptive metadata (everything else is document state and is kept by default)
RES_CATEGORY = {
    0x0404: "identity", 0x040B: "path", 0x040C: "thumbnail", 0x0409: "thumbnail", 0x041B: "path", 0x041E: "path",
    0x0421: "software", 0x0422: "device", 0x0423: "device", 0x0424: "proprietary", 0x0425: "identifier",
    0x0414: "identifier", 0x043C: "device", 0x043D: "device", 0x1F40: "software", 0x1B58: "proprietary",
    0x040A: "rights",
}
RES_RENDERING = {0x03ED, 0x040F, 0x0411, 0x0428}


@dataclass
class Resource:
    id: int
    name: bytes
    data: bytes
    sig: bytes = b"8BIM"
    offset: int = -1

    def pack(self) -> bytes:
        nm = bytes([len(self.name)]) + self.name
        if len(nm) & 1:
            nm += b"\x00"
        body = self.data + (b"\x00" if len(self.data) & 1 else b"")
        return self.sig + struct.pack(">H", self.id) + nm + struct.pack(">I", len(self.data)) + body

    @property
    def size(self) -> int:
        return len(self.pack())


LINK_KEYS = (b"lnk2", b"lnkD", b"lnk3", b"lnkE")
# tagged blocks whose length field is eight bytes wide in the large-document format (PSB)
BIG_KEYS = {b"LMsk", b"Lr16", b"Lr32", b"Layr", b"Mt16", b"Mt32", b"Mtrn", b"Alph", b"FMsk", b"lnk2", b"FEid",
            b"FXid", b"PxSD", b"cinf"}


@dataclass
class TaggedBlock:
    offset: int                 # of the signature
    key: bytes
    width: int                  # size of the length field
    data: int                   # offset of the block data
    length: int
    next: int                   # offset of the following block (data end plus padding)
    parsed: bool = False        # every record of a link block was understood


@dataclass
class LinkedFile:
    """A file embedded in (liFD) or referenced by (liFE, liFA) a smart object."""
    block: TaggedBlock
    start: int                  # offset of the record's eight-byte length
    kind: bytes
    version: int
    unique_id: str
    name: str
    file_type: bytes
    reclen: int
    data_off: int = 0
    data_len: int = 0
    len_field: int = 0
    name_off: int = 0           # offset of the name (a counted UTF-16 string) inside the record body
    name_size: int = 0
    texts: list = None          # [(key, offset in record body, byte length, text)] of text values in descriptors
    new_data: Optional[bytes] = None
    new_name: Optional[str] = None
    patches: list = None        # [(offset in record body, bytes)] same-length overwrites

    @property
    def changed(self) -> bool:
        return self.new_data is not None or self.new_name is not None or bool(self.patches)


def _id(raw: bytes, p: int) -> int:
    """Skip a descriptor key / class id: a length-prefixed string, or a four-character code when the length is 0."""
    n = struct.unpack_from(">I", raw, p)[0]
    return p + 4 + (n if n else 4)


def _ustr(raw: bytes, p: int) -> int:
    return p + 4 + 2 * struct.unpack_from(">I", raw, p)[0]


def skip_descriptor(raw: bytes, p: int, depth: int = 0, texts: Optional[list] = None) -> int:
    """Position behind the Photoshop descriptor that starts at `p` (class name, class id, items).

    Text values are reported in `texts` as (key, offset of the characters, byte length, text).
    """
    if depth > 32:
        raise MalformedFile("Descriptor nesting too deep")
    p = _id(raw, _ustr(raw, p))
    count = struct.unpack_from(">I", raw, p)[0]
    p += 4
    for _ in range(count):
        start = p
        p = _id(raw, p)
        key = raw[start + 4:p].decode("latin-1").strip()
        p = _skip_value(raw, p, depth, texts, key)
    return p


def _skip_value(raw: bytes, p: int, depth: int, texts: Optional[list] = None, key: str = "") -> int:
    typ = raw[p:p + 4]
    p += 4
    if typ in (b"Objc", b"GlbO"):
        return skip_descriptor(raw, p, depth + 1, texts)
    if typ == b"VlLs":
        n = struct.unpack_from(">I", raw, p)[0]
        p += 4
        for _ in range(n):
            p = _skip_value(raw, p, depth + 1, texts, key)
        return p
    if typ == b"TEXT" and texts is not None:
        n = 2 * struct.unpack_from(">I", raw, p)[0]
        texts.append((key, p + 4, n, raw[p + 4:p + 4 + n].decode("utf-16-be", "replace").rstrip("\x00")))
    if typ == b"doub" or typ == b"comp":
        return p + 8
    if typ == b"UntF":
        return p + 12
    if typ == b"TEXT":
        return _ustr(raw, p)
    if typ == b"enum":
        return _id(raw, _id(raw, p))
    if typ == b"long":
        return p + 4
    if typ == b"bool":
        return p + 1
    if typ in (b"type", b"GlbC", b"Clss"):
        return _id(raw, _ustr(raw, p))
    if typ in (b"alis", b"tdta", b"Pth "):
        return p + 4 + struct.unpack_from(">I", raw, p)[0]
    if typ == b"obj ":
        n = struct.unpack_from(">I", raw, p)[0]
        p += 4
        for _ in range(n):
            form = raw[p:p + 4]
            p += 4
            if form == b"prop":
                p = _id(raw, _id(raw, _ustr(raw, p)))
            elif form == b"Clss":
                p = _id(raw, _ustr(raw, p))
            elif form == b"Enmr":
                p = _id(raw, _id(raw, _id(raw, _ustr(raw, p))))
            elif form == b"rele":
                p = _id(raw, _ustr(raw, p)) + 4
            elif form in (b"Idnt", b"indx"):
                p = _id(raw, _ustr(raw, p)) + 4
            elif form == b"name":
                p = _ustr(raw, _id(raw, _ustr(raw, p)))
            else:
                raise MalformedFile("Unknown reference form in a Photoshop descriptor")
        return p
    raise MalformedFile(f"Unknown value type {typ!r} in a Photoshop descriptor")


class PsdFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.resources: list[Resource] = []
        with open(self.path, "rb") as f:
            head = f.read(26)
            if len(head) < 26 or head[:4] != b"8BPS":
                raise MalformedFile("Not a Photoshop file")
            self.version = struct.unpack_from(">H", head, 4)[0]
            self.channels, self.height, self.width, self.depth, self.mode = struct.unpack_from(">HIIHH", head, 12)
            raw = f.read(4)
            cm_len = struct.unpack(">I", raw)[0] if len(raw) == 4 else -1
            if cm_len < 0 or 30 + cm_len + 4 > self.size:
                raise MalformedFile("Corrupt Photoshop colour-mode section")
            f.seek(30 + cm_len)
            res_len = struct.unpack(">I", f.read(4))[0]
            self.res_start = 30 + cm_len                     # position of the resource section length
            self.res_end = self.res_start + 4 + res_len
            if self.res_end > self.size:
                raise MalformedFile("Corrupt Photoshop image-resource section")
            blob = f.read(res_len)
        p = 0
        while p + 12 <= len(blob):
            sig = blob[p:p + 4]
            if sig not in (b"8BIM", b"MeSa", b"AgHg", b"PHUT", b"DCSR", b"8B64"):
                raise MalformedFile("Corrupt Photoshop image resource")
            rid = struct.unpack_from(">H", blob, p + 4)[0]
            nlen = blob[p + 6]
            name = blob[p + 7:p + 7 + nlen]
            q = p + 7 + nlen + ((nlen + 1) & 1)
            dlen = struct.unpack_from(">I", blob, q)[0]
            if q + 4 + dlen > len(blob):
                raise MalformedFile("Corrupt Photoshop image resource length")
            self.resources.append(Resource(rid, name, blob[q + 4:q + 4 + dlen], sig, self.res_start + 4 + p))
            p = q + 4 + dlen + (dlen & 1)
        self.linked: list[LinkedFile] = []
        self.blocks: list[TaggedBlock] = []
        self.lm_start = self.lm_data = self.lm_end = self.res_end
        self.layer_error = ""
        try:
            self._parse_layers()
        except (MalformedFile, struct.error, IndexError, ValueError, OSError) as exc:
            self.linked, self.blocks = [], []          # the layer section stays an opaque, untouched block
            self.layer_error = str(exc) or type(exc).__name__

    # ------------------------------------------------------------------ layers: embedded smart objects
    def _parse_layers(self) -> None:
        """Locate the tagged blocks behind the layer records and the files embedded in smart objects."""
        lw = 8 if self.version == 2 else 4
        with open(self.path, "rb") as f:
            def num(pos: int, width: int) -> int:
                f.seek(pos)
                raw = f.read(width)
                if len(raw) != width:
                    raise MalformedFile("Truncated Photoshop layer section")
                return int.from_bytes(raw, "big")
            self.lm_start = self.res_end
            self.lm_data = self.lm_start + lw
            self.lm_end = self.lm_data + num(self.lm_start, lw)
            if self.lm_end > self.size or self.lm_end == self.lm_data:
                self.lm_end = max(self.lm_data, min(self.lm_end, self.size))
                return
            p = self.lm_data
            p += lw + num(p, lw)                             # layer info (records and channel image data)
            if p + 4 > self.lm_end:
                return
            p += 4 + num(p, 4)                               # global layer mask info
            while p + 12 <= self.lm_end:
                f.seek(p)
                head = f.read(8)
                sig, key = head[:4], head[4:8]
                if sig not in (b"8BIM", b"8B64"):
                    break
                width = 8 if (self.version == 2 and key in BIG_KEYS) else 4
                length = num(p + 8, width)
                data = p + 8 + width
                if data + length > self.lm_end:
                    raise MalformedFile("Corrupt Photoshop tagged block")
                nxt = data + length
                for pad in (0, 1, 2, 3):                     # lengths are usually, but not always, padded to 4
                    cand = data + length + pad
                    if cand >= self.lm_end - 3:
                        nxt = min(cand, self.lm_end) if cand <= self.lm_end else self.lm_end
                        break
                    f.seek(cand)
                    if f.read(4) in (b"8BIM", b"8B64"):
                        nxt = cand
                        break
                block = TaggedBlock(p, key, width, data, length, nxt)
                self.blocks.append(block)
                if key in LINK_KEYS:
                    f.seek(data)
                    self._parse_links(f.read(length), block)
                p = nxt

    def _parse_links(self, raw: bytes, block: "TaggedBlock") -> None:
        p = 0
        while p + 20 <= len(raw):
            reclen = struct.unpack_from(">Q", raw, p)[0]
            body = p + 8
            if reclen < 16 or body + reclen > len(raw):
                raise MalformedFile("Corrupt linked-layer record")
            kind = raw[body:body + 4]
            version = struct.unpack_from(">I", raw, body + 4)[0]
            q = body + 8
            uid = raw[q + 1:q + 1 + raw[q]].decode("latin-1")
            q += 1 + raw[q]
            name_at = q
            count = struct.unpack_from(">I", raw, q)[0]
            name = raw[q + 4:q + 4 + 2 * count].decode("utf-16-be", "replace").rstrip("\x00")
            q += 4 + 2 * count
            ftype = raw[q:q + 4]
            q += 8                                           # file type, file creator
            len_field = q
            flen = struct.unpack_from(">Q", raw, q)[0]
            q += 8
            has_desc = raw[q]
            q += 1
            texts: list = []
            if has_desc:
                q = skip_descriptor(raw, q + 4, 0, texts)    # 4-byte descriptor version in front
            rec = LinkedFile(block, block.data + p, kind, version, uid, name, ftype, reclen)
            rec.name_off, rec.name_size = name_at - body, 4 + 2 * count
            if kind == b"liFD" and q + flen <= body + reclen:
                rec.data_off, rec.data_len, rec.len_field = block.data + q, flen, block.data + len_field
            elif kind == b"liFE" and q + 4 < body + reclen:
                try:
                    skip_descriptor(raw, q + 4, 0, texts)    # where the linked file is: paths as text values
                except (MalformedFile, struct.error, IndexError):
                    pass
            rec.texts = [(k, off - body, n, t) for k, off, n, t in texts if body <= off < body + reclen]
            rec.patches = []
            self.linked.append(rec)
            p = body + reclen
            p += -p % 4                                      # records are padded to four bytes
        block.parsed = p >= len(raw) or not any(raw[p:])

    def links_digest(self) -> str:
        """SHA-256 over every smart-object record without the parts that may legitimately change: the embedded
        file itself, its length fields, the original file name and text values of the link descriptors."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for rec in self.linked:
                f.seek(rec.start + 8)
                raw = f.read(rec.reclen)
                cuts = [(rec.name_off, rec.name_off + rec.name_size)]
                cuts += [(off, off + n) for _k, off, n, _t in rec.texts or []]
                if rec.data_len:
                    a, b = rec.len_field - rec.start - 8, rec.data_off - rec.start - 8
                    cuts += [(a, a + 8), (b, b + rec.data_len)]
                cur = 0
                h.update(rec.block.key)
                for s, e in sorted(cuts):
                    h.update(raw[cur:s])
                    cur = max(cur, e)
                h.update(raw[cur:])
        return h.hexdigest()

    def linked_data(self, rec: "LinkedFile") -> bytes:
        with open(self.path, "rb") as f:
            f.seek(rec.data_off)
            return f.read(rec.data_len)

    def find(self, rid: int) -> Optional[Resource]:
        return next((r for r in self.resources if r.id == rid), None)

    def key(self, res: Resource) -> str:
        same = [r for r in self.resources if r.id == res.id]
        return f"{res.id:04X}#{next(i for i, r in enumerate(same) if r is res)}"

    def by_key(self, key: str) -> Optional[Resource]:
        rid, _, idx = key.partition("#")
        same = [r for r in self.resources if r.id == int(rid, 16)]
        i = int(idx or 0)
        return same[i] if i < len(same) else None

    def payload_ranges(self) -> list[tuple[int, int]]:
        """Header + colour-mode data, and layers + composite image data.

        The files embedded in smart objects and the length fields that depend on their size are left out: they
        are verified through the embedded files' own payload hashes.
        """
        holes: list[tuple[int, int]] = []
        if self.linked:
            holes.append((self.lm_start, self.lm_data))                     # section length
            for b in {id(r.block): r.block for r in self.linked}.values():
                holes.append((b.offset + 8, b.next))                        # block length + records (see links_digest)
        out, cur = [(0, self.res_start)], self.res_end
        for s, e in sorted(holes):
            if s > cur:
                out.append((cur, s))
            cur = max(cur, e)
        if cur < self.size:
            out.append((cur, self.size))
        return out

    def payload_sha256(self) -> str:
        h = hashlib.sha256()
        with open(self.path, "rb") as src:
            for s, e in self.payload_ranges():
                _stream(src, s, e - s, h.update)
        return h.hexdigest()

    def write(self, dst: str) -> None:
        body = b"".join(r.pack() for r in self.resources)
        changed = [r for r in self.linked if r.changed]
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            _stream(src, 0, self.res_start, out.write)
            out.write(struct.pack(">I", len(body)) + body)
            if not changed:
                _stream(src, self.res_end, self.size - self.res_end, out.write)
                return
            # rebuild the tagged blocks that hold changed smart-object files; everything else is copied
            lw = 8 if self.version == 2 else 4
            rebuilt: dict[int, bytes] = {}
            for block in {id(r.block): r.block for r in changed}.values():
                if not block.parsed:
                    raise UnsupportedOperation("This smart-object block has an unexpected layout and is not rewritten")
                data = bytearray()
                for rec in [r for r in self.linked if r.block is block]:
                    src.seek(rec.start + 8)
                    raw = src.read(rec.reclen)
                    for off, piece in rec.patches or []:
                        raw = raw[:off] + piece + raw[off + len(piece):]
                    if rec.new_data is not None:                 # behind the name: splice it first
                        a, b, c = rec.len_field - rec.start - 8, rec.data_off - rec.start - 8, rec.data_len
                        raw = raw[:a] + struct.pack(">Q", len(rec.new_data)) + raw[a + 8:b] + rec.new_data + raw[b + c:]
                    if rec.new_name is not None:
                        text = rec.new_name.encode("utf-16-be")
                        raw = raw[:rec.name_off] + struct.pack(">I", len(text) // 2) + text \
                            + raw[rec.name_off + rec.name_size:]
                    data += struct.pack(">Q", len(raw)) + raw
                    data += bytes(-len(data) % 4)
                rebuilt[id(block)] = bytes(data)
            delta = sum(len(rebuilt[id(b)]) - (b.next - b.data) for b in self.blocks if id(b) in rebuilt)
            out.write((self.lm_end - self.lm_data + delta).to_bytes(lw, "big"))
            pos = self.lm_data
            for block in self.blocks:
                if id(block) not in rebuilt:
                    continue
                _stream(src, pos, block.offset + 8 - pos, out.write)          # up to and including signature + key
                out.write(len(rebuilt[id(block)]).to_bytes(block.width, "big"))
                out.write(rebuilt[id(block)])
                pos = block.next
            _stream(src, pos, self.size - pos, out.write)


# ================================================================================ GIF
XMP_APP = b"XMP DataXMP"
XMP_MAGIC = bytes([1]) + bytes(range(255, -1, -1)) + b"\x00"
ANIM_APPS = (b"NETSCAPE2.0", b"ANIMEXTS1.0")


@dataclass
class GifBlock:
    kind: str                   # header | image | gce | comment | app | xmp | text | other
    offset: int
    size: int
    data: Optional[bytes] = None      # replacement / in-memory bytes of the whole block
    app: bytes = b""
    text: bytes = b""                 # decoded comment text or XMP packet


def _subblocks(data, pos: int, n: int) -> tuple[int, bytes]:
    """Read data sub-blocks starting at pos. Returns (position after the terminator, joined data)."""
    out = bytearray()
    while pos < n:
        ln = data[pos]
        pos += 1
        if ln == 0:
            return pos, bytes(out)
        if len(out) < 64 * 1024 * 1024:
            out += data[pos:pos + ln]
        pos += ln
    raise MalformedFile("GIF data sub-blocks are truncated")


def pack_subblocks(payload: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(payload), 255):
        part = payload[i:i + 255]
        out += bytes([len(part)]) + part
    return bytes(out) + b"\x00"


def make_comment(text: bytes) -> GifBlock:
    return GifBlock("comment", -1, 0, b"\x21\xfe" + pack_subblocks(text), text=text)


def make_xmp(packet: bytes) -> GifBlock:
    return GifBlock("xmp", -1, 0, b"\x21\xff\x0b" + XMP_APP + packet + XMP_MAGIC, app=XMP_APP, text=packet)


class GifFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.blocks: list[GifBlock] = []
        self.keep_trailer = True
        if self.size < 13:
            raise MalformedFile("Not a GIF file")
        with open(self.path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as d:
            n = self.size
            if d[:6] not in (b"GIF87a", b"GIF89a"):
                raise MalformedFile("Not a GIF file")
            flags = d[10]
            pos = 13 + (3 * (2 << (flags & 7)) if flags & 0x80 else 0)
            self.blocks.append(GifBlock("header", 0, pos))
            ended = False
            while pos < n:
                start, b = pos, d[pos]
                if b == 0x3B:
                    self.blocks.append(GifBlock("trailer", pos, 1))
                    pos += 1
                    ended = True
                    break
                if b == 0x2C:
                    if pos + 10 > n:
                        raise MalformedFile("Truncated GIF image descriptor")
                    lflags = d[pos + 9]
                    pos += 10 + (3 * (2 << (lflags & 7)) if lflags & 0x80 else 0) + 1
                    pos, _ = _subblocks(d, pos, n)
                    self.blocks.append(GifBlock("image", start, pos - start))
                elif b == 0x21:
                    label = d[pos + 1]
                    if label == 0xFF and d[pos + 2] == 11:
                        app = bytes(d[pos + 3:pos + 14])
                        if app == XMP_APP:
                            end = d.find(XMP_MAGIC[:5], pos + 14)
                            if end < 0 or end + len(XMP_MAGIC) > n:
                                raise MalformedFile("GIF XMP block has no terminator")
                            packet = bytes(d[pos + 14:end])
                            pos = end + len(XMP_MAGIC)
                            self.blocks.append(GifBlock("xmp", start, pos - start, app=app, text=packet))
                        else:
                            pos, _ = _subblocks(d, pos + 14, n)
                            self.blocks.append(GifBlock("app", start, pos - start, app=app))
                    else:
                        pos, payload = _subblocks(d, pos + 2, n)
                        kind = {0xF9: "gce", 0xFE: "comment", 0x01: "text"}.get(label, "other")
                        self.blocks.append(GifBlock(kind, start, pos - start, text=payload if kind == "comment" else b""))
                else:
                    raise MalformedFile(f"Unknown GIF block 0x{b:02X} at offset {pos}")
            if not ended:
                pos = n                       # some writers omit the trailer byte; nothing follows the last block
        self.trailer_range = (pos, self.size)

    @property
    def trailer_size(self) -> int:
        return (self.trailer_range[1] - self.trailer_range[0]) if self.keep_trailer else 0

    def is_payload(self, b: GifBlock) -> bool:
        return b.kind in ("header", "image", "gce", "text", "trailer") or (b.kind == "app" and b.app in ANIM_APPS)

    def payload_sha256(self) -> str:
        h = hashlib.sha256()
        with open(self.path, "rb") as src:
            for b in self.blocks:
                if self.is_payload(b) and b.offset >= 0:
                    _stream(src, b.offset, b.size, h.update)
        return h.hexdigest()

    def key(self, block: GifBlock) -> str:
        same = [b for b in self.blocks if b.kind == block.kind]
        return f"{block.kind}#{next(i for i, b in enumerate(same) if b is block)}"

    def by_key(self, key: str) -> Optional[GifBlock]:
        kind, _, idx = key.partition("#")
        same = [b for b in self.blocks if b.kind == kind]
        i = int(idx or 0)
        return same[i] if i < len(same) else None

    def insert_metadata(self, block: GifBlock) -> None:
        """New metadata blocks go right before the trailer."""
        at = next((i for i, b in enumerate(self.blocks) if b.kind == "trailer"), len(self.blocks))
        self.blocks.insert(at, block)

    def write(self, dst: str) -> None:
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            for b in self.blocks:
                if b.data is not None:
                    out.write(b.data)
                else:
                    _stream(src, b.offset, b.size, out.write)
            if self.keep_trailer and self.trailer_range[1] > self.trailer_range[0]:
                _stream(src, self.trailer_range[0], self.trailer_range[1] - self.trailer_range[0], out.write)
