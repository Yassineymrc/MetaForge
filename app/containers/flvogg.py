"""Native FLV and Ogg container editors (no remux).

FLV: the ``onMetaData`` script tag (AMF0) is parsed, edited and rewritten; audio and video
tags are stream-copied. Values that store file positions or the file size are adjusted.

Ogg (Vorbis, Opus, Theora, FLAC-in-Ogg, Speex): the comment header packet of each logical
stream is rewritten and the header pages are re-paginated; later pages are copied, and are
renumbered (with a recomputed checksum) only if the number of header pages changed.
"""
from __future__ import annotations

import hashlib
import mmap
import os
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional

from app.core.models import Cancelled, MalformedFile, UnsupportedOperation

CHUNK = 4 * 1024 * 1024


def _copy(src, sink, start: int, size: int, cancel=None) -> None:
    src.seek(start)
    left = size
    while left > 0:
        if cancel and cancel():
            raise Cancelled("Operation cancelled")
        chunk = src.read(min(CHUNK, left))
        if not chunk:
            raise MalformedFile("Unexpected end of file while copying media data")
        sink(chunk)
        left -= len(chunk)


# ================================================================================ AMF0
class AmfDate(float):
    """An AMF date (milliseconds since 1970, plus a timezone word that is kept as is)."""
    tz: int = 0


class EcmaArray(dict):
    """AMF0 ECMA array (type 8): an ordered key/value map that carries an approximate count."""


class StrictArray(list):
    pass


class _Undefined:
    def __repr__(self) -> str:
        return "undefined"


UNDEFINED = _Undefined()


def amf_read(buf: bytes, pos: int, depth: int = 0) -> tuple[Any, int]:
    if depth > 32 or pos >= len(buf):
        raise MalformedFile("Corrupt AMF data")
    t = buf[pos]
    pos += 1
    if t == 0:
        return struct.unpack_from(">d", buf, pos)[0], pos + 8
    if t == 1:
        return bool(buf[pos]), pos + 1
    if t == 2:
        n = struct.unpack_from(">H", buf, pos)[0]
        return buf[pos + 2:pos + 2 + n].decode("utf-8", "replace"), pos + 2 + n
    if t in (3, 8):
        out: dict = EcmaArray() if t == 8 else {}
        if t == 8:
            pos += 4
        while True:
            if pos + 3 > len(buf):
                return out, len(buf)                 # tolerate a missing end marker
            n = struct.unpack_from(">H", buf, pos)[0]
            if n == 0 and buf[pos + 2] == 9:
                return out, pos + 3
            key = buf[pos + 2:pos + 2 + n].decode("utf-8", "replace")
            out[key], pos = amf_read(buf, pos + 2 + n, depth + 1)
    if t in (5, 6):
        return (None if t == 5 else UNDEFINED), pos
    if t == 10:
        n = struct.unpack_from(">I", buf, pos)[0]
        pos += 4
        arr = StrictArray()
        for _ in range(n):
            v, pos = amf_read(buf, pos, depth + 1)
            arr.append(v)
        return arr, pos
    if t == 11:
        d = AmfDate(struct.unpack_from(">d", buf, pos)[0])
        d.tz = struct.unpack_from(">h", buf, pos + 8)[0]
        return d, pos + 10
    if t == 12:
        n = struct.unpack_from(">I", buf, pos)[0]
        return buf[pos + 4:pos + 4 + n].decode("utf-8", "replace"), pos + 4 + n
    raise MalformedFile(f"Unsupported AMF0 type {t}")


def amf_write(v: Any) -> bytes:
    if isinstance(v, bool):
        return b"\x01" + (b"\x01" if v else b"\x00")
    if isinstance(v, AmfDate):
        return b"\x0b" + struct.pack(">dh", float(v), v.tz)
    if isinstance(v, (int, float)):
        return b"\x00" + struct.pack(">d", float(v))
    if isinstance(v, str):
        data = v.encode("utf-8")
        return (b"\x02" + struct.pack(">H", len(data)) if len(data) < 65536 else b"\x0c" + struct.pack(">I", len(data))) + data
    if v is None:
        return b"\x05"
    if v is UNDEFINED:
        return b"\x06"
    if isinstance(v, StrictArray):
        return b"\x0a" + struct.pack(">I", len(v)) + b"".join(amf_write(x) for x in v)
    if isinstance(v, dict):
        head = b"\x08" + struct.pack(">I", len(v)) if isinstance(v, EcmaArray) else b"\x03"
        body = b"".join(struct.pack(">H", len(k.encode("utf-8"))) + k.encode("utf-8") + amf_write(x) for k, x in v.items())
        return head + body + b"\x00\x00\x09"
    raise UnsupportedOperation(f"Cannot serialise {type(v).__name__} as AMF0")


# ================================================================================ FLV
FLV_STRUCTURAL = {"duration", "width", "height", "videodatarate", "framerate", "videocodecid", "audiodatarate",
                  "audiosamplerate", "audiosamplesize", "stereo", "audiocodecid", "filesize", "keyframes", "hasVideo",
                  "hasAudio", "hasMetadata", "hasKeyframes", "canSeekToEnd", "datasize", "videosize", "audiosize",
                  "lasttimestamp", "lastkeyframetimestamp", "lastkeyframelocation", "audiodelay", "seekpoints",
                  "aacaot", "avcprofile", "avclevel", "videoframerate", "audiochannels", "trackinfo",
                  "moovposition", "starttime", "totalduration", "totaldatarate", "bytelength", "httphostheader"}


@dataclass
class FlvScript:
    offset: int                 # of the tag header
    size: int                   # tag header + data + trailing PreviousTagSize
    header: bytes               # 11-byte tag header
    name: str
    value: Any
    tail: bytes = b""           # bytes after the first two AMF values (kept verbatim)
    dirty: bool = False
    opaque: bool = False        # could not be decoded: `tail` holds the whole tag data

    def pack(self) -> bytes:
        data = amf_write(self.name) + amf_write(self.value) + self.tail
        if len(data) > 0xFFFFFF:
            raise UnsupportedOperation("FLV script tag would exceed 16 MB")
        head = self.header[:1] + len(data).to_bytes(3, "big") + self.header[4:]
        return head + data + struct.pack(">I", 11 + len(data))


class FlvFile:
    def __init__(self, path: str):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.scripts: list[FlvScript] = []
        self.media_ranges: list[tuple[int, int]] = []        # audio / video tag data
        with open(self.path, "rb") as f:
            head = f.read(13)
            if len(head) < 13 or head[:3] != b"FLV":
                raise MalformedFile("Not an FLV file")
            self.body_start = struct.unpack_from(">I", head, 5)[0] + 4
            pos = self.body_start
            scanned = 0
            while pos + 15 <= self.size:
                f.seek(pos)
                th = f.read(11)
                ttype, dsize = th[0] & 0x1F, int.from_bytes(th[1:4], "big")
                total = 11 + dsize + 4
                if pos + total > self.size + 4:
                    break
                if ttype == 18:
                    data = f.read(dsize)
                    try:
                        name, p = amf_read(data, 0)
                        value, p = amf_read(data, p)
                        self.scripts.append(FlvScript(pos, min(total, self.size - pos), th, str(name), value, data[p:]))
                    except (MalformedFile, struct.error, IndexError):
                        # not decodable (AMF3 or damaged): listed as an opaque tag, copied or removed as a whole
                        self.scripts.append(FlvScript(pos, min(total, self.size - pos), th, "(undecodable script data)",
                                                      None, data, False, True))
                elif ttype in (8, 9):
                    self.media_ranges.append((pos, min(pos + 11 + dsize, self.size)))
                pos += total
                scanned += 1
        self.new_scripts: list[FlvScript] = []

    @property
    def metadata(self) -> Optional[FlvScript]:
        return next((s for s in self.scripts if s.name == "onMetaData" and isinstance(s.value, dict)), None)

    def xmp_script(self) -> Optional[FlvScript]:
        return next((s for s in self.scripts if s.name == "onXMPData" and isinstance(s.value, dict)
                     and isinstance(s.value.get("liveXML"), str)), None)

    def media_sha256(self, cancel=None) -> str:
        """SHA-256 of every audio / video tag (header with timestamps + data)."""
        h = hashlib.sha256()
        with open(self.path, "rb") as f:
            for start, end in self.media_ranges:
                _copy(f, h.update, start, end - start, cancel)
        return h.hexdigest()

    def add_script(self, name: str, value: Any) -> FlvScript:
        """Queue a new script-data tag; it is written right after onMetaData (or as the first tag)."""
        script = FlvScript(-1, 0, bytes([18]) + bytes(10), name, value, b"", True)
        self.new_scripts.append(script)
        return script

    def write(self, dst: str, removed: Optional[list[FlvScript]] = None, cancel=None) -> list[str]:
        gone = {id(x) for x in removed or []}
        notes: list[str] = []
        meta = self.metadata
        if meta is not None and id(meta) in gone:
            meta = None
        anchor = meta.offset + meta.size if meta is not None else self.body_start
        orig_size = orig_last = orig_kf = None
        if meta is not None:
            if isinstance(meta.value.get("filesize"), float):
                orig_size = meta.value["filesize"]
            if isinstance(meta.value.get("lastkeyframelocation"), float):
                orig_last = meta.value["lastkeyframelocation"]
            kf = meta.value.get("keyframes")
            if isinstance(kf, dict) and isinstance(kf.get("filepositions"), list):
                orig_kf = list(kf["filepositions"])
        repl: list[tuple[int, int, bytes]] = []
        for _round in range(6):
            repl = [(x.offset, x.size, b"" if id(x) in gone else x.pack())
                    for x in self.scripts if x.dirty or id(x) in gone]
            if self.new_scripts:
                repl.append((anchor, 0, b"".join(x.pack() for x in self.new_scripts)))
            repl.sort(key=lambda r: (r[0], r[1]))
            shifts = [(off + size, len(blob) - size) for off, size, blob in repl]

            def moved(pos: float) -> float:
                return pos + sum(d for at, d in shifts if at <= pos)
            changed = False
            if meta is not None and shifts:
                total = float(sum(d for _at, d in shifts))
                if orig_size is not None and meta.value["filesize"] != orig_size + total:
                    meta.value["filesize"], changed = orig_size + total, True
                if orig_last is not None and meta.value["lastkeyframelocation"] != moved(orig_last):
                    meta.value["lastkeyframelocation"], changed = moved(orig_last), True
                if orig_kf is not None:
                    new = StrictArray(moved(p) if isinstance(p, float) else p for p in orig_kf)
                    if list(new) != list(meta.value["keyframes"]["filepositions"]):
                        meta.value["keyframes"]["filepositions"], changed = new, True
                if changed:
                    meta.dirty = True
            if not changed:
                break
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            pos = 0
            for off, size, blob in repl:
                _copy(src, out.write, pos, off - pos, cancel)
                out.write(blob)
                pos = off + size
            _copy(src, out.write, pos, self.size - pos, cancel)
        if repl:
            notes.append("Script data tags rewritten; audio and video tags copied unchanged")
            if orig_kf is not None or orig_size is not None:
                notes.append("Seek positions and file size inside onMetaData adjusted to the new layout")
        return notes


# ================================================================================ Ogg
_REV8 = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))


def _rev32(v: int) -> int:
    return int(f"{v:032b}"[::-1], 2)


def ogg_crc(page: bytes) -> int:
    """Ogg page checksum (CRC-32, polynomial 0x04C11DB7, not reflected, init 0) at C speed via zlib."""
    return _rev32((zlib.crc32(page.translate(_REV8), 0xFFFFFFFF) ^ 0xFFFFFFFF) & 0xFFFFFFFF)


@dataclass
class OggPage:
    offset: int
    size: int
    flags: int
    granule: int
    serial: int
    seq: int
    lacing: bytes
    body_offset: int


@dataclass
class OggStream:
    serial: int
    codec: str = ""
    packets: list[bytes] = field(default_factory=list)       # header packets
    header_pages: list[OggPage] = field(default_factory=list)
    wanted: int = 0                                          # number of header packets (0: not known yet)
    comment_index: int = -1
    dirty: bool = False                                      # a header packet after the first one changed
    first_dirty: bool = False                                # the identification packet changed
    clean: bool = True                                       # headers sit on pages of their own


FLAC_BLOCKS = {0: "STREAMINFO", 1: "PADDING", 2: "APPLICATION", 3: "SEEKTABLE", 4: "VORBIS_COMMENT", 5: "CUESHEET",
               6: "PICTURE"}
COMMENT_MAGIC = {"vorbis": b"\x03vorbis", "theora": b"\x81theora", "opus": b"OpusTags", "vp8": b"OVP80\x02 ",
                 "speex": b"", "flac": b""}
HEADER_LIMIT = 512 * 1024 * 1024       # a header that never completes is not buffered beyond this


def _header_count(first: bytes) -> tuple[str, int, int]:
    """(codec, number of header packets or 0 when open-ended, index of the comment packet)."""
    if first[:7] == b"\x01vorbis":
        return "vorbis", 3, 1
    if first[:8] == b"OpusHead":
        return "opus", 2, 1
    if first[:7] == b"\x80theora":
        return "theora", 3, 1
    if first[:5] == b"\x7fFLAC" and len(first) >= 17:
        declared = struct.unpack_from(">H", first, 7)[0]
        if declared:
            return "flac", 1 + declared, 1
        return "flac", (1 if first[13] & 0x80 else 0), 1          # 0: ends at the block flagged "last"
    if first[:8] == b"Speex   " and len(first) >= 72:
        return "speex", 2 + min(struct.unpack_from("<I", first, 68)[0], 64), 1
    if first[:6] == b"OVP80\x01":
        return "vp8", 2, 1
    return "", 1, -1


@dataclass
class VorbisComment:
    prefix: bytes
    vendor: str
    items: list[tuple[str, bytes]]          # (key, raw value)
    suffix: bytes = b""

    @classmethod
    def parse(cls, packet: bytes, codec: str) -> "VorbisComment":
        magic = COMMENT_MAGIC[codec]
        if packet[:len(magic)] != magic:
            raise MalformedFile("Unexpected Ogg comment header")
        prefix_len = 4 if codec == "flac" else len(magic)
        p = prefix_len
        try:
            n = struct.unpack_from("<I", packet, p)[0]
            vendor = packet[p + 4:p + 4 + n].decode("utf-8", "replace")
            p += 4 + n
            count = struct.unpack_from("<I", packet, p)[0]
            p += 4
            items = []
            for _ in range(count):
                n = struct.unpack_from("<I", packet, p)[0]
                raw = packet[p + 4:p + 4 + n]
                if len(raw) != n:
                    raise MalformedFile("Truncated Ogg comment")
                key, _, value = raw.partition(b"=")
                items.append((key.decode("utf-8", "replace"), value))
                p += 4 + n
        except struct.error:
            raise MalformedFile("Corrupt Ogg comment header") from None
        return cls(packet[:prefix_len], vendor, items, packet[p:])

    def pack(self, codec: str) -> bytes:
        v = self.vendor.encode("utf-8")
        body = struct.pack("<I", len(v)) + v + struct.pack("<I", len(self.items))
        for key, value in self.items:
            raw = key.encode("utf-8") + b"=" + value
            body += struct.pack("<I", len(raw)) + raw
        if codec == "flac":
            if len(body) > 0xFFFFFF:
                raise UnsupportedOperation("A FLAC comment block cannot exceed 16 MB")
            return bytes([self.prefix[0]]) + len(body).to_bytes(3, "big") + body
        if codec == "vorbis":
            return self.prefix + body + b"\x01"               # framing bit
        if codec == "opus" and self.suffix and self.suffix[0] & 1:
            return self.prefix + body + self.suffix            # binary suffix data that editors must keep
        return self.prefix + body                              # padding (if any) is dropped


class OggFile:
    """Ogg physical bitstream: multiplexed and chained logical streams, header packets parsed, data pages only
    ever copied (or renumbered: sequence number + checksum, when the number of header pages changes)."""

    def __init__(self, path: str, cancel=None):
        self.path = str(path)
        self.size = os.path.getsize(self.path)
        self.streams: dict[int, OggStream] = {}
        self.pages = 0
        self.data_runs: list[tuple[int, int]] = []           # runs of consecutive data pages
        self.end = 0                                         # end of the last complete page
        partial: dict[int, bytearray] = {}
        pending: set[int] = set()
        with open(self.path, "rb") as f:
            if f.read(4) != b"OggS":
                raise MalformedFile("Not an Ogg file")
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                pos, run = 0, None
                while pos + 27 <= self.size and mm[pos:pos + 4] == b"OggS":
                    flags = mm[pos + 5]
                    granule, serial, seq = struct.unpack_from("<qII", mm, pos + 6)
                    nseg = mm[pos + 26]
                    lacing = mm[pos + 27:pos + 27 + nseg]
                    size = 27 + nseg + sum(lacing)
                    if len(lacing) != nseg or pos + size > self.size:
                        break                                 # truncated last page: kept as trailing data
                    st = self.streams.get(serial)
                    if st is None:
                        st = self.streams[serial] = OggStream(serial)
                        if flags & 2:                         # beginning of a logical stream
                            pending.add(serial)
                        else:
                            st.clean = False
                    if serial in pending:
                        if run is not None:
                            self.data_runs.append((run, pos))
                            run = None
                        st.header_pages.append(OggPage(pos, size, flags, granule, serial, seq, lacing, pos + 27 + nseg))
                        buf = partial.setdefault(serial, bytearray())
                        p = pos + 27 + nseg
                        for seg in lacing:
                            buf += mm[p:p + seg]
                            p += seg
                            if seg < 255:
                                st.packets.append(bytes(buf))
                                buf.clear()
                                if len(st.packets) == 1:
                                    st.codec, st.wanted, st.comment_index = _header_count(st.packets[0])
                                elif st.codec == "flac" and not st.wanted and st.packets[-1][:1] \
                                        and st.packets[-1][0] & 0x80:
                                    st.wanted = len(st.packets)
                        if len(st.header_pages) == 1:
                            # the first page of a stream must hold exactly the identification packet
                            st.clean = len(st.packets) == 1 and not buf
                        if st.packets and st.wanted and len(st.packets) >= st.wanted:
                            # headers must end on a page boundary, with no audio / video packet on that page
                            st.clean = st.clean and len(st.packets) == st.wanted and not buf
                            pending.discard(serial)
                            partial.pop(serial, None)
                        elif len(buf) > HEADER_LIMIT:
                            st.clean = False
                            pending.discard(serial)
                            partial.pop(serial, None)
                    elif run is None:
                        run = pos
                    pos += size
                    self.pages += 1
                    if cancel and not self.pages & 0xFFF and cancel():
                        raise Cancelled("Operation cancelled")
                if run is not None:
                    self.data_runs.append((run, pos))
                self.end = pos
            finally:
                mm.close()
        for st in self.streams.values():
            if st.serial in pending or not st.wanted:
                st.clean = False                              # headers never completed
            elif len(st.packets) > st.wanted:
                st.packets = st.packets[:st.wanted]

    # -------------------------------------------------------------- header packets
    def comment(self, st: OggStream) -> Optional[VorbisComment]:
        if not st.codec or st.comment_index < 0:
            return None
        if st.codec == "flac":
            st.comment_index = next((i for i, p in enumerate(st.packets) if i and p and p[0] & 0x7F == 4), -1)
        if not 0 < st.comment_index < len(st.packets):
            return None
        try:
            return VorbisComment.parse(st.packets[st.comment_index], st.codec)
        except MalformedFile:
            return None

    def set_comment(self, st: OggStream, vc: VorbisComment) -> None:
        st.packets[st.comment_index] = vc.pack(st.codec)
        st.dirty = True

    def flac_blocks(self, st: OggStream) -> list[tuple[int, int, int]]:
        """(packet index, block type, size) of the FLAC metadata blocks after STREAMINFO."""
        if st.codec != "flac":
            return []
        return [(i, p[0] & 0x7F, len(p)) for i, p in enumerate(st.packets) if i and p]

    def remove_packets(self, st: OggStream, indexes: set[int]) -> None:
        """Drop FLAC metadata blocks; the declared header count and the 'last block' flags are kept consistent."""
        if st.codec != "flac" or not indexes:
            return
        st.packets = [p for i, p in enumerate(st.packets) if i not in indexes or i == 0]
        first = bytearray(st.packets[0])
        if struct.unpack_from(">H", first, 7)[0]:
            struct.pack_into(">H", first, 7, len(st.packets) - 1)
        first[13] = (first[13] & 0x7F) | (0x80 if len(st.packets) == 1 else 0)
        for i in range(1, len(st.packets)):
            head = (st.packets[i][0] & 0x7F) | (0x80 if i == len(st.packets) - 1 else 0)
            st.packets[i] = bytes([head]) + st.packets[i][1:]
        if bytes(first) != st.packets[0]:
            st.packets[0] = bytes(first)
            st.first_dirty = True
        st.wanted = len(st.packets)
        st.dirty = True

    @staticmethod
    def _paginate(packets: list[bytes], serial: int, first_seq: int, first_flags: int = 0) -> list[bytes]:
        """Build pages for complete packets; the last packet ends its page (as headers must)."""
        segs: list[tuple[int, bytes]] = []
        for pk in packets:
            p = 0
            while len(pk) - p >= 255:
                segs.append((255, pk[p:p + 255]))
                p += 255
            segs.append((len(pk) - p, pk[p:]))
        pages, i, seq, cont = [], 0, first_seq, False
        while i < len(segs):
            part = segs[i:i + 255]
            i += len(part)
            flags = (1 if cont else 0) | (first_flags if seq == first_seq else 0)
            head = b"OggS\x00" + bytes([flags]) + struct.pack("<qIII", 0, serial, seq, 0) + bytes([len(part)]) \
                + bytes(n for n, _d in part)
            page = bytearray(head + b"".join(d for _n, d in part))
            struct.pack_into("<I", page, 22, ogg_crc(bytes(page)))
            pages.append(bytes(page))
            cont = part[-1][0] == 255
            seq += 1
        return pages

    # -------------------------------------------------------------- media identity
    def media_sha256(self, cancel=None) -> str:
        """SHA-256 of every data page without its sequence number and checksum (the only two fields that may be
        rewritten), followed by any trailing bytes."""
        h = hashlib.sha256()
        n = 0
        with open(self.path, "rb") as f:
            mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                for start, end in self.data_runs:
                    pos = start
                    while pos < end:
                        nseg = mm[pos + 26]
                        size = 27 + nseg + sum(mm[pos + 27:pos + 27 + nseg])
                        h.update(mm[pos:pos + 18])
                        h.update(mm[pos + 26:pos + size])
                        pos += size
                        n += 1
                        if cancel and not n & 0xFFF and cancel():
                            raise Cancelled("Operation cancelled")
            finally:
                mm.close()
            _copy(f, h.update, self.end, self.size - self.end, cancel)
        return h.hexdigest()

    # -------------------------------------------------------------- writing
    def write(self, dst: str, cancel=None) -> list[str]:
        notes: list[str] = []
        insert: dict[int, bytes] = {}          # offset of a replaced page -> new page(s) written in its place
        skip: set[int] = set()
        seq_delta: dict[int, int] = {}
        for st in self.streams.values():
            if not (st.dirty or st.first_dirty):
                continue
            rest = st.header_pages[1:]
            if not st.clean or not rest:
                raise UnsupportedOperation(
                    "This Ogg stream does not keep its headers on pages of their own, so they cannot be rewritten "
                    "without re-packing audio / video pages")
            first = st.header_pages[0]
            if st.first_dirty:
                page = self._paginate(st.packets[:1], st.serial, first.seq, first.flags & 2)
                if len(page) != 1:
                    raise UnsupportedOperation("Ogg identification header does not fit one page")
                insert[first.offset] = page[0]
                skip.add(first.offset)
            pages = self._paginate(st.packets[1:], st.serial, first.seq + 1)
            insert[rest[0].offset] = insert.get(rest[0].offset, b"") + b"".join(pages)
            skip.update(p.offset for p in rest)
            if len(pages) != len(rest):
                seq_delta[st.serial] = len(pages) - len(rest)
        headers = {p.offset for st in self.streams.values() for p in st.header_pages}
        renumbered = 0
        with open(self.path, "rb") as src, open(dst, "wb") as out:
            if not insert:
                _copy(src, out.write, 0, self.size, cancel)
                return notes
            # header pages (few) are handled one by one; data runs are copied in bulk unless they need renumbering
            events = sorted(headers) + [self.end]
            pos = 0
            mm = mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) if seq_delta else None
            try:
                for at in events:
                    if at > pos:                               # a run of data pages
                        if mm is None:
                            _copy(src, out.write, pos, at - pos, cancel)
                        else:
                            start = p = pos
                            while p < at:
                                nseg = mm[p + 26]
                                size = 27 + nseg + sum(mm[p + 27:p + 27 + nseg])
                                serial, seq = struct.unpack_from("<II", mm, p + 14)
                                d = seq_delta.get(serial)
                                if d:
                                    if p > start:
                                        out.write(mm[start:p])
                                    page = bytearray(mm[p:p + size])
                                    struct.pack_into("<II", page, 18, (seq + d) & 0xFFFFFFFF, 0)
                                    struct.pack_into("<I", page, 22, ogg_crc(bytes(page)))
                                    out.write(page)
                                    renumbered += 1
                                    start = p + size
                                    if cancel and not renumbered & 0x3FF and cancel():
                                        raise Cancelled("Operation cancelled")
                                elif p - start > (4 << 20):
                                    out.write(mm[start:p])
                                    start = p
                                p += size
                            if p > start:
                                out.write(mm[start:p])
                        pos = at
                    if at >= self.end:
                        break
                    nseg_pos = at + 26
                    src.seek(nseg_pos)
                    nseg = src.read(1)[0]
                    size = 27 + nseg + sum(src.read(nseg))
                    if at in insert:
                        out.write(insert[at])
                    if at not in skip:
                        _copy(src, out.write, at, size, cancel)
                    pos = at + size
            finally:
                if mm is not None:
                    mm.close()
            _copy(src, out.write, self.end, self.size - self.end, cancel)
        notes.append("Ogg header packets rewritten and re-paginated; audio / video packets unchanged")
        if renumbered:
            notes.append(f"{renumbered} data page(s) renumbered (sequence number and checksum only) because the "
                         "number of header pages changed")
        return notes
