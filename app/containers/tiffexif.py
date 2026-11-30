"""Native EXIF / TIFF directory editor that never moves existing data.

Tags are removed or overwritten *where they are*: a directory entry is taken out of its
IFD and the bytes of its value are zero-filled. A value that no longer fits, a new tag or a
new directory (EXIF, GPS) is *appended* behind the existing block and only the 4-byte
pointer to it changes. Because nothing that already exists is relocated, structures that
rely on absolute offsets stay valid: unparseable maker notes (which ExifTool refuses to
rewrite), preview images and the proprietary parts of TIFF-based RAW files.

The editor works on a TIFF header located at ``base`` inside any byte buffer: a JPEG APP1
segment, a PNG eXIf chunk, a WebP EXIF chunk, a HEIF Exif item, a PSD resource or a whole
TIFF / DNG / RAW file. It produces patches ``(position, bytes)`` inside the block and a
``tail`` of bytes to append to it.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Optional

from app.core.models import MalformedFile, UnsupportedOperation

TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4, 129: 1}
T_EXIF, T_GPS, T_INTEROP, T_MAKERNOTE = 0x8769, 0x8825, 0xA005, 0x927C
T_THUMB_OFFSET, T_THUMB_LENGTH = 0x0201, 0x0202
POINTERS = {T_EXIF: "ExifIFD", T_GPS: "GPS", T_INTEROP: "InteropIFD"}
MAX_ENTRIES = 4096


@dataclass
class Entry:
    tag: int
    type: int
    count: int
    raw: bytes                  # the 12 bytes of the directory entry
    value_pos: int              # absolute position of the value bytes in the buffer
    value_size: int
    inline: bool


@dataclass
class Ifd:
    name: str
    pos: int                    # absolute position of the entry count
    entries: list[Entry]
    next_ifd: int               # offset (relative to the TIFF header) of the next IFD, 0 = none
    original_count: int
    parent: Optional[tuple[str, int]] = None        # (parent IFD name, pointer tag)
    dirty: bool = False
    removed: bool = False
    zero: list[tuple[int, int]] = field(default_factory=list)


class TiffBlob:
    def __init__(self, data, base: int = 0, limit: Optional[int] = None, root: str = "IFD0"):
        """`root` names the first directory: Canon CR3 stores the EXIF and GPS directories as separate blocks."""
        self.data, self.base = data, base
        self.pin = False        # True: directories keep their place and size (values may still move to the tail)
        self.end = len(data) if limit is None else min(len(data), base + limit)
        head = bytes(data[base:base + 8])
        if head[:2] == b"II":
            self.bo = "<"
        elif head[:2] == b"MM":
            self.bo = ">"
        else:
            raise MalformedFile("EXIF block has no TIFF byte-order mark")
        magic = struct.unpack(self.bo + "H", head[2:4])[0]
        if magic == 43:
            raise UnsupportedOperation("BigTIFF is not handled by the in-place engine")
        if magic not in (42, 0x4F52, 0x5352, 0x55):      # TIFF, ORF, ORF, RW2
            raise MalformedFile("EXIF block is not a TIFF structure")
        self.ifds: dict[str, Ifd] = {}
        self._seen: set[int] = set()
        self._zero: list[tuple[int, int]] = []
        self._tail = bytearray()                 # bytes appended behind the block
        self._header: Optional[bytes] = None     # replacement for the first-IFD pointer
        self._final = False
        self.max_size: Optional[int] = None      # the block may not grow beyond this (JPEG segment limit)
        first = struct.unpack(self.bo + "I", head[4:8])[0]
        ifd0 = self._read_ifd(root, first, None)
        if root == "IFD0" and ifd0 is not None and ifd0.next_ifd:
            self._read_ifd("IFD1", ifd0.next_ifd, None)

    # ------------------------------------------------------------------ parsing
    def _u(self, fmt: str, pos: int) -> int:
        size = struct.calcsize(fmt)
        if pos < self.base or pos + size > self.end:
            raise MalformedFile("EXIF structure points outside its block")
        return struct.unpack(self.bo + fmt, bytes(self.data[pos:pos + size]))[0]

    def _read_ifd(self, name: str, offset: int, parent) -> Optional[Ifd]:
        pos = self.base + offset
        if offset == 0 or pos in self._seen or pos + 2 > self.end:
            return None
        self._seen.add(pos)
        count = self._u("H", pos)
        if count > MAX_ENTRIES or pos + 2 + 12 * count + 4 > self.end + 4:
            raise MalformedFile("EXIF directory is corrupt")
        entries = []
        for i in range(count):
            epos = pos + 2 + 12 * i
            raw = bytes(self.data[epos:epos + 12])
            if len(raw) < 12:
                raise MalformedFile("EXIF directory is truncated")
            tag, typ, cnt = struct.unpack(self.bo + "HHI", raw[:8])
            size = TYPE_SIZE.get(typ, 1) * cnt
            inline = size <= 4
            vpos = epos + 8 if inline else self.base + struct.unpack(self.bo + "I", raw[8:12])[0]
            entries.append(Entry(tag, typ, cnt, raw, vpos, size, inline))
        npos = pos + 2 + 12 * count
        nxt = self._u("I", npos) if npos + 4 <= self.end else 0
        ifd = Ifd(name, pos, entries, nxt, count, parent)
        self.ifds[name] = ifd
        for e in entries:
            sub = POINTERS.get(e.tag)
            if sub and sub not in self.ifds and e.type in (4, 13) and e.count == 1:
                try:
                    self._read_ifd(sub, self._u("I", e.value_pos), (name, e.tag))
                except MalformedFile:
                    pass                      # a broken sub-directory does not stop work on the others
        return ifd

    # ------------------------------------------------------------------ queries
    def has(self, ifd: str, tag: int) -> bool:
        d = self.ifds.get(ifd)
        return d is not None and not d.removed and any(e.tag == tag for e in d.entries)

    def is_empty(self) -> bool:
        """True when no directory holds any entry any more (the whole block can be dropped)."""
        return all(d.removed or not d.entries for d in self.ifds.values())

    # ------------------------------------------------------------------ editing
    def remove(self, ifd: str, tag: int) -> bool:
        d = self.ifds.get(ifd)
        if d is None or d.removed:
            return False
        for e in d.entries:
            if e.tag == tag:
                if tag in POINTERS and POINTERS[tag] in self.ifds:
                    self._drop_ifd(POINTERS[tag])
                if tag == T_THUMB_OFFSET:
                    length = next((x for x in d.entries if x.tag == T_THUMB_LENGTH), None)
                    if length is not None and e.type in (3, 4) and e.count == 1:
                        off = self._u("I" if e.type == 4 else "H", e.value_pos)
                        ln = self._u("I" if length.type == 4 else "H", length.value_pos)
                        self._zero.append((self.base + off, ln))
                if not e.inline:
                    self._zero.append((e.value_pos, e.value_size))
                d.entries.remove(e)
                d.dirty = True
                self._prune(d)
                return True
        return False

    def _prune(self, d: Ifd) -> None:
        """A sub-directory without entries is removed together with the pointer to it."""
        if not d.entries and d.parent is not None and not d.removed:
            parent, tag = d.parent
            self._drop_ifd(d.name)
            self.remove(parent, tag)
        elif not d.entries and d.name == "IFD1":
            self._drop_ifd("IFD1")

    def _drop_ifd(self, name: str) -> None:
        d = self.ifds.get(name)
        if d is None or d.removed:
            return
        for e in list(d.entries):
            if e.tag in POINTERS:
                self._drop_ifd(POINTERS[e.tag])
            if e.tag == T_THUMB_OFFSET:
                length = next((x for x in d.entries if x.tag == T_THUMB_LENGTH), None)
                if length is not None and e.count == 1:
                    self._zero.append((self.base + self._u("I" if e.type == 4 else "H", e.value_pos),
                                       self._u("I" if length.type == 4 else "H", length.value_pos)))
            if not e.inline:
                self._zero.append((e.value_pos, e.value_size))
        d.entries, d.removed, d.dirty = [], True, True
        if name == "IFD1" and "IFD0" in self.ifds:
            # unlink it from the chain, keeping whatever follows it (further pages, RAW image directories)
            self.ifds["IFD0"].next_ifd = d.next_ifd
            self.ifds["IFD0"].dirty = True

    def remove_ifd(self, name: str) -> bool:
        d = self.ifds.get(name)
        if d is None or d.removed:
            return False
        self._drop_ifd(name)
        if d.parent is not None:
            parent, tag = d.parent
            pd = self.ifds.get(parent)
            if pd is not None:
                pd.entries = [e for e in pd.entries if e.tag != tag]
                pd.dirty = True
                self._prune(pd)
        return True

    def set_ascii(self, ifd: str, tag: int, text: str) -> bool:
        """Overwrite an ASCII value in place. Returns False when the new text does not fit."""
        d = self.ifds.get(ifd)
        e = next((x for x in d.entries if x.tag == tag), None) if d is not None and not d.removed else None
        if e is None or e.type != 2:
            return False
        try:
            data = text.encode("ascii") + b"\x00"
        except UnicodeEncodeError:
            data = text.encode("utf-8") + b"\x00"
        if len(data) > e.value_size:
            return False
        padded = data.ljust(e.value_size, b"\x00")
        if e.inline:
            e.raw = e.raw[:8] + padded.ljust(4, b"\x00")
            d.dirty = True
        else:
            self._patches_extra.append((e.value_pos, padded))
        return True

    @property
    def _patches_extra(self) -> list[tuple[int, bytes]]:
        if not hasattr(self, "_extra"):
            self._extra: list[tuple[int, bytes]] = []
        return self._extra

    # ------------------------------------------------------------------ growth (append only)
    @classmethod
    def new(cls, prefix: bytes = b"", little_endian: bool = True) -> "TiffBlob":
        """An empty EXIF block: TIFF header and an IFD0 without entries."""
        bo = "<" if little_endian else ">"
        head = (b"II" if little_endian else b"MM") + struct.pack(bo + "HI", 42, 8) + struct.pack(bo + "HI", 0, 0)
        return cls(bytearray(prefix + head), len(prefix))

    def _append(self, data: bytes) -> int:
        """Place `data` behind the block (word aligned). Returns its offset relative to the TIFF header."""
        pos = self.end - self.base + len(self._tail)
        if pos & 1:
            self._tail += b"\x00"
            pos += 1
        if pos + len(data) > 0xFFFFFFFF or (self.max_size is not None and pos + len(data) > self.max_size):
            raise UnsupportedOperation("The EXIF block cannot grow any further in this container")
        self._tail += data
        return pos

    def entry(self, ifd: str, tag: int) -> Optional[Entry]:
        d = self.ifds.get(ifd)
        if d is None or d.removed:
            return None
        return next((e for e in d.entries if e.tag == tag), None)

    def ensure_ifd(self, name: str) -> Optional[Ifd]:
        """Return the directory, creating EXIF / GPS / Interop sub-directories when they do not exist yet."""
        d = self.ifds.get(name)
        if d is not None:
            return None if d.removed else d
        if self.pin:
            return None                           # a new directory would need a new entry in its parent
        parent_name, tag = {"ExifIFD": ("IFD0", T_EXIF), "GPS": ("IFD0", T_GPS),
                            "InteropIFD": ("ExifIFD", T_INTEROP)}.get(name, (None, 0))
        if parent_name is None:
            return None
        parent = self.ensure_ifd(parent_name)
        if parent is None or any(e.tag == tag for e in parent.entries):
            return None                           # a pointer exists but its directory could not be read
        d = Ifd(name, -1, [], 0, -1, (parent_name, tag))
        self.ifds[name] = d
        raw = struct.pack(self.bo + "HHII", tag, 4, 1, 0)
        parent.entries.append(Entry(tag, 4, 1, raw, -1, 4, True))
        parent.entries.sort(key=lambda e: e.tag)
        parent.dirty = d.dirty = True
        if name == "GPS":
            self.set_value("GPS", 0, 1, 4, bytes([2, 3, 0, 0]))            # GPSVersionID (mandatory)
        elif name == "ExifIFD":
            self.set_value("ExifIFD", 0x9000, 7, 4, b"0232")               # ExifVersion (mandatory)
        return d

    def set_value(self, ifd: str, tag: int, typ: int, count: int, data: bytes) -> bool:
        """Write a value: in place when it fits, otherwise appended behind the block. Creates the tag if needed."""
        d = self.ensure_ifd(ifd)
        if d is None or tag in POINTERS or len(data) != TYPE_SIZE.get(typ, 1) * count:
            return False
        head = struct.pack(self.bo + "HHI", tag, typ, count)
        e = next((x for x in d.entries if x.tag == tag), None)
        if e is None:
            if len(d.entries) >= MAX_ENTRIES or (self.pin and len(d.entries) >= d.original_count >= 0):
                return False                      # the directory is full / may not be relocated
            if len(data) <= 4:
                e = Entry(tag, typ, count, head + data.ljust(4, b"\x00"), -1, len(data), True)
            else:
                off = self._append(data)
                e = Entry(tag, typ, count, head + struct.pack(self.bo + "I", off), self.base + off, len(data), False)
            d.entries.append(e)
            d.entries.sort(key=lambda x: x.tag)
        elif len(data) <= 4:
            if not e.inline:
                self._zero.append((e.value_pos, e.value_size))
            e.raw, e.inline, e.value_size = head + data.ljust(4, b"\x00"), True, len(data)
        elif not e.inline and len(data) <= e.value_size:
            self._patches_extra.append((e.value_pos, data.ljust(e.value_size, b"\x00")))
            e.raw = head + e.raw[8:12]
        else:
            off = self._append(data)                  # may refuse: nothing has been changed yet at this point
            if not e.inline:
                self._zero.append((e.value_pos, e.value_size))
            e.raw, e.inline = head + struct.pack(self.bo + "I", off), False
            e.value_pos, e.value_size = self.base + off, len(data)
        e.type, e.count = typ, count
        d.dirty = True
        return True

    def _finalize(self) -> None:
        """Directories that gained entries are written behind the block; the pointers to them are updated."""
        if self._final:
            return
        self._final = True
        self._moved: dict[str, int] = {}
        # parents first, so that every table has its final size before space is reserved
        order = [n for n in ("IFD0", "IFD1", "ExifIFD", "GPS", "InteropIFD") if n in self.ifds]
        for name in order:
            d = self.ifds[name]
            if d.removed or not d.dirty or len(d.entries) <= d.original_count:
                continue
            self._moved[name] = self._append(bytes(2 + 12 * len(d.entries) + 4))
        for name, off in self._moved.items():
            d = self.ifds[name]
            if name == "IFD0":
                self._header = struct.pack(self.bo + "I", off)
            elif name == "IFD1":
                self.ifds["IFD0"].next_ifd, self.ifds["IFD0"].dirty = off, True
            else:
                parent, tag = d.parent
                for e in self.ifds[parent].entries:
                    if e.tag == tag:
                        e.raw = e.raw[:8] + struct.pack(self.bo + "I", off)
                self.ifds[parent].dirty = True

    def tail(self) -> bytes:
        """Bytes to append directly behind the block (empty when nothing grew)."""
        self.patches()
        return bytes(self._tail)

    # ------------------------------------------------------------------ output
    def patches(self) -> list[tuple[int, bytes]]:
        """All byte replacements inside the block (absolute position in the buffer, new bytes).

        Call ``tail()`` for the bytes that have to be appended behind the block.
        """
        self._finalize()
        out: list[tuple[int, bytes]] = list(self._patches_extra)
        if self._header is not None:
            out.append((self.base + 4, self._header))
        live: list[tuple[int, int]] = []
        for d in self.ifds.values():
            if d.removed:
                continue
            block = 2 + 12 * len(d.entries) + 4
            if d.name not in self._moved and d.pos >= 0:
                live.append((d.pos, d.pos + block))
            for e in d.entries:
                if not e.inline:
                    live.append((e.value_pos, e.value_pos + e.value_size))
                if e.tag == T_THUMB_OFFSET and e.count == 1:
                    length = next((x for x in d.entries if x.tag == T_THUMB_LENGTH), None)
                    if length is not None and length.value_pos >= 0 and e.value_pos >= 0:
                        off = self.base + struct.unpack(self.bo + ("I" if e.type == 4 else "H"),
                                                        e.raw[8:8 + (4 if e.type == 4 else 2)])[0]
                        ln = struct.unpack(self.bo + ("I" if length.type == 4 else "H"),
                                           length.raw[8:8 + (4 if length.type == 4 else 2)])[0]
                        live.append((off, off + ln))
        for d in self.ifds.values():
            old_len = 2 + 12 * d.original_count + 4 if d.original_count >= 0 else 0
            if d.removed:
                if d.pos >= 0:
                    out.append((d.pos, bytes(old_len)))
                continue
            if not d.dirty:
                continue
            body = struct.pack(self.bo + "H", len(d.entries)) + b"".join(e.raw for e in d.entries) \
                + struct.pack(self.bo + "I", d.next_ifd)
            if d.name in self._moved:
                at = self._moved[d.name] - (self.end - self.base)
                self._tail[at:at + len(body)] = body
                if d.pos >= 0:
                    out.append((d.pos, bytes(old_len)))            # the old table is wiped
            else:
                out.append((d.pos, body.ljust(old_len, b"\x00")))
        for pos, size in self._zero:
            if size <= 0 or pos < self.base or pos + size > self.end:
                continue
            # never wipe bytes that a surviving entry still uses (some writers share value storage)
            if any(pos < e and s < pos + size for s, e in live):
                continue
            out.append((pos, bytes(size)))
        return out

    def apply_to(self, buf: bytearray) -> None:
        for pos, data in self.patches():
            buf[pos:pos + len(data)] = data

    def render(self) -> bytes:
        """The whole block (from the start of the buffer) with every change applied."""
        buf = bytearray(self.data[:self.end])
        self.apply_to(buf)
        return bytes(buf) + self.tail()


IFD_NAMES = ("IFD0", "IFD1", "ExifIFD", "GPS", "InteropIFD")


def plan_removals(blob: TiffBlob, wanted: list[tuple[str, str, Optional[int]]],
                  drop_makernotes: bool = False) -> set[str]:
    """Remove the requested (field id, IFD name, tag id) entries. Returns the field ids that were handled."""
    handled: set[str] = set()
    for fid, ifd, tag in wanted:
        if ifd in IFD_NAMES and tag is not None and blob.remove(ifd, tag):
            handled.add(fid)
        elif ifd in blob.ifds and blob.ifds[ifd].removed:
            handled.add(fid)                 # its directory is already gone
    if drop_makernotes:
        blob.remove("ExifIFD", T_MAKERNOTE)
    return handled


# ====================================================================== tag dictionary and value encoding
# name -> (tag id, TIFF type, count; 0 = variable). Names are ExifTool's.
TAGS: dict[str, dict[str, tuple[int, int, int]]] = {
    "IFD0": {
        "DocumentName": (0x010D, 2, 0), "ImageDescription": (0x010E, 2, 0), "Make": (0x010F, 2, 0),
        "Model": (0x0110, 2, 0), "Orientation": (0x0112, 3, 1), "XResolution": (0x011A, 5, 1),
        "YResolution": (0x011B, 5, 1), "PageName": (0x011D, 2, 0), "ResolutionUnit": (0x0128, 3, 1),
        "Software": (0x0131, 2, 0), "ModifyDate": (0x0132, 2, 20), "Artist": (0x013B, 2, 0),
        "HostComputer": (0x013C, 2, 0), "Rating": (0x4746, 3, 1), "RatingPercent": (0x4749, 3, 1),
        "Copyright": (0x8298, 2, 0), "XPTitle": (0x9C9B, 1, 0), "XPComment": (0x9C9C, 1, 0),
        "XPAuthor": (0x9C9D, 1, 0), "XPKeywords": (0x9C9E, 1, 0), "XPSubject": (0x9C9F, 1, 0),
    },
    "ExifIFD": {
        "ExposureTime": (0x829A, 5, 1), "FNumber": (0x829D, 5, 1), "ExposureProgram": (0x8822, 3, 1),
        "ISO": (0x8827, 3, 0), "ExifVersion": (0x9000, 7, 4), "DateTimeOriginal": (0x9003, 2, 20),
        "CreateDate": (0x9004, 2, 20), "OffsetTime": (0x9010, 2, 0), "OffsetTimeOriginal": (0x9011, 2, 0),
        "OffsetTimeDigitized": (0x9012, 2, 0), "ShutterSpeedValue": (0x9201, 10, 1), "ApertureValue": (0x9202, 5, 1),
        "BrightnessValue": (0x9203, 10, 1), "ExposureCompensation": (0x9204, 10, 1),
        "MaxApertureValue": (0x9205, 5, 1), "SubjectDistance": (0x9206, 5, 1), "MeteringMode": (0x9207, 3, 1),
        "LightSource": (0x9208, 3, 1), "Flash": (0x9209, 3, 1), "FocalLength": (0x920A, 5, 1),
        "UserComment": (0x9286, 7, 0), "SubSecTime": (0x9290, 2, 0), "SubSecTimeOriginal": (0x9291, 2, 0),
        "SubSecTimeDigitized": (0x9292, 2, 0), "ColorSpace": (0xA001, 3, 1), "ExposureMode": (0xA402, 3, 1),
        "WhiteBalance": (0xA403, 3, 1), "DigitalZoomRatio": (0xA404, 5, 1), "FocalLengthIn35mmFormat": (0xA405, 3, 1),
        "SceneCaptureType": (0xA406, 3, 1), "ImageUniqueID": (0xA420, 2, 0), "OwnerName": (0xA430, 2, 0),
        "SerialNumber": (0xA431, 2, 0), "LensInfo": (0xA432, 5, 4), "LensMake": (0xA433, 2, 0),
        "LensModel": (0xA434, 2, 0), "LensSerialNumber": (0xA435, 2, 0),
    },
    "GPS": {
        "GPSVersionID": (0, 1, 4), "GPSLatitudeRef": (1, 2, 2), "GPSLatitude": (2, 5, 3), "GPSLongitudeRef": (3, 2, 2),
        "GPSLongitude": (4, 5, 3), "GPSAltitudeRef": (5, 1, 1), "GPSAltitude": (6, 5, 1), "GPSTimeStamp": (7, 5, 3),
        "GPSSatellites": (8, 2, 0), "GPSStatus": (9, 2, 2), "GPSMeasureMode": (10, 2, 2), "GPSDOP": (11, 5, 1),
        "GPSSpeedRef": (12, 2, 2), "GPSSpeed": (13, 5, 1), "GPSTrackRef": (14, 2, 2), "GPSTrack": (15, 5, 1),
        "GPSImgDirectionRef": (16, 2, 2), "GPSImgDirection": (17, 5, 1), "GPSMapDatum": (18, 2, 0),
        "GPSDestLatitudeRef": (19, 2, 2), "GPSDestLatitude": (20, 5, 3), "GPSDestLongitudeRef": (21, 2, 2),
        "GPSDestLongitude": (22, 5, 3), "GPSDestBearingRef": (23, 2, 2), "GPSDestBearing": (24, 5, 1),
        "GPSDestDistanceRef": (25, 2, 2), "GPSDestDistance": (26, 5, 1), "GPSProcessingMethod": (27, 7, 0),
        "GPSAreaInformation": (28, 7, 0), "GPSDateStamp": (29, 2, 11), "GPSDifferential": (30, 3, 1),
        "GPSHPositioningError": (31, 5, 1),
    },
}
CHARSET_TAGS = {("ExifIFD", 0x9286), ("GPS", 27), ("GPS", 28)}         # 8-byte character code + text
XP_TAGS = {0x9C9B, 0x9C9C, 0x9C9D, 0x9C9E, 0x9C9F}                     # UTF-16LE text in BYTE arrays
COORDINATES = {2: (1, "NS"), 4: (3, "EW"), 20: (19, "NS"), 22: (21, "EW")}   # GPS tag -> (reference tag, letters)
_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


def _rational(value: Fraction, signed: bool, bo: str) -> Optional[bytes]:
    limit = 0x7FFFFFFF if signed else 0xFFFFFFFF
    if not signed and value < 0:
        return None
    f = value.limit_denominator(1000000)
    if abs(f.numerator) > limit:
        f = value.limit_denominator(1)
        if abs(f.numerator) > limit:
            return None
    return struct.pack(bo + ("ii" if signed else "II"), f.numerator, f.denominator)


def _fractions(text: str) -> Optional[list[Fraction]]:
    out = []
    for token in re.findall(rf"{_NUM}\s*/\s*{_NUM}|{_NUM}", text):
        try:
            if "/" in token:
                a, b = token.split("/")
                out.append(Fraction(a.strip()) / Fraction(b.strip()))
            else:
                out.append(Fraction(token))
        except (ValueError, ZeroDivisionError):
            return None
    return out


def parse_coordinate(text: str, letters: str) -> Optional[tuple[Fraction, str]]:
    """'52.52', '-13.405', '52 deg 31' 12.00" N', '52,31.2N' -> (absolute degrees, hemisphere letter)."""
    t = text.strip()
    m = re.search(rf"([{letters}{letters.lower()}])\s*$", t) or re.match(rf"\s*([{letters}{letters.lower()}])\b", t)
    nums = _fractions(re.sub(r"[A-Za-z]+", " ", t))
    if not nums or len(nums) > 3:
        return None
    sign = -1 if nums[0] < 0 or t.lstrip().startswith("-") else 1
    deg = abs(nums[0]) + sum(abs(n) / d for n, d in zip(nums[1:], (60, 3600)))
    letter = m.group(1).upper() if m else letters[0 if sign > 0 else 1]
    if deg > (90 if letters == "NS" else 180):
        return None
    return deg, letter


def encode_value(ifd: str, tag: int, typ: int, count: int, text: str, bo: str) -> Optional[tuple[int, bytes]]:
    """Convert display text to (count, bytes) for a tag of the given TIFF type. None when the text is not understood
    (the caller then leaves the operation to another engine)."""
    text = text if typ == 2 or (ifd, tag) in CHARSET_TAGS or tag in XP_TAGS else text.strip()
    try:
        if (ifd, tag) in CHARSET_TAGS:
            try:
                data = b"ASCII\x00\x00\x00" + text.encode("ascii")
            except UnicodeEncodeError:
                data = b"UNICODE\x00" + text.encode("utf-16-le" if bo == "<" else "utf-16-be")
            return len(data), data
        if ifd == "IFD0" and tag in XP_TAGS:
            data = text.encode("utf-16-le") + b"\x00\x00"
            return len(data), data
        if typ == 2:
            data = text.encode("utf-8") + b"\x00"
            return len(data), data
        if ifd == "GPS" and tag in COORDINATES:
            parsed = parse_coordinate(text, COORDINATES[tag][1])
            if parsed is None:
                return None
            deg = parsed[0]
            d = int(deg)
            m = int((deg - d) * 60)
            sec = (deg - d - Fraction(m, 60)) * 3600
            parts = [_rational(Fraction(x), False, bo) for x in (d, m, sec)]
            return (3, b"".join(parts)) if all(parts) else None
        if ifd == "GPS" and tag == 5:                         # altitude reference
            low = text.lower()
            value = 1 if low in ("1", "below sea level") or low.startswith("below") else 0
            return 1, bytes([value])
        if ifd == "GPS" and tag == 7 and ":" in text:          # time stamp hh:mm:ss
            nums = _fractions(text.replace(":", " "))
            if not nums or len(nums) != 3:
                return None
            return 3, b"".join(_rational(n, False, bo) for n in nums)
        if typ in (5, 10):
            nums = _fractions(text)
            if not nums:
                return None
            if ifd == "GPS" and tag == 6:
                nums = [abs(nums[0])]
            elif count == 1:
                nums = nums[:1]                                  # "50.0 mm", "1/250 s"
            parts = [_rational(n, typ == 10, bo) for n in nums]
            if not all(parts) or (count and len(parts) != count and (ifd, tag) != ("ExifIFD", 0xA432)):
                return None
            return len(parts), b"".join(parts)
        if typ in (1, 3, 4, 6, 8, 9):
            if typ in (1, 6) and tag == 0 and ifd == "GPS":
                tokens = re.split(r"[.\s,]+", text)
            else:
                tokens = re.split(r"[\s,]+", text)
            nums = [int(t, 0) for t in tokens if t]
            code = {1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i"}[typ]
            if not nums or (count and len(nums) != count and tag != 0x8827):
                return None
            return len(nums), struct.pack(bo + code * len(nums), *nums)
        if typ == 7:
            if count == 4 and re.fullmatch(r"\d{4}", text):       # ExifVersion, FlashpixVersion
                return 4, text.encode("ascii")
            return None
        if typ in (11, 12):
            nums = [float(t) for t in re.split(r"[\s,]+", text) if t]
            if not nums or (count and len(nums) != count):
                return None
            return len(nums), struct.pack(bo + ("f" if typ == 11 else "d") * len(nums), *nums)
    except (ValueError, struct.error, OverflowError):
        return None
    return None


def fixed_count(ifd: str, tag: int, e: Entry) -> int:
    """Number of elements an existing entry must keep (0 for text-like values of variable length)."""
    variable = e.type == 2 or (ifd, tag) in CHARSET_TAGS or tag in XP_TAGS or (ifd, tag) == ("ExifIFD", 0x8827)
    return 0 if variable else e.count


def write_tag(blob: TiffBlob, ifd: str, tag: int, text: str, typ: Optional[int] = None, count: int = 0) -> bool:
    """Set `tag` from display text, using the existing entry's type or the given dictionary type.

    GPS coordinates and altitude also get their reference tag (hemisphere, above / below sea level).
    """
    e = blob.entry(ifd, tag)
    if e is not None:
        typ, count = e.type, fixed_count(ifd, tag, e)
    if typ is None:
        return False
    enc = encode_value(ifd, tag, typ, count, text, blob.bo)
    if enc is None:
        return False
    n, data = enc
    if not blob.set_value(ifd, tag, typ, n, data):
        return False
    if ifd == "GPS" and tag in COORDINATES:
        ref, letters = COORDINATES[tag]
        letter = parse_coordinate(text, letters)[1]
        blob.set_value("GPS", ref, 2, 2, letter.encode("ascii") + b"\x00")
    elif ifd == "GPS" and tag == 6:
        nums = _fractions(text) or [Fraction(0)]
        below = nums[0] < 0 or "below" in text.lower()
        blob.set_value("GPS", 5, 1, 1, bytes([1 if below else 0]))
    return True
