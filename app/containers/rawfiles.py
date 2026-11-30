"""Where camera RAW formats that are not plain TIFF files keep their EXIF blocks.

* Canon CR3 is an ISO base media file. Canon's own 'uuid' box inside 'moov' holds one small TIFF block per
  directory (CMT1 = IFD0, CMT2 = EXIF, CMT3 = maker notes, CMT4 = GPS); the XMP packet has a top-level 'uuid' box.
  The image data in 'mdat' is addressed by absolute file offsets, so everything here is located and then changed
  where it is - nothing in a CR3 file is ever moved by MetaForge.
* Fujifilm RAF starts with a fixed header that points to an embedded JPEG (whose EXIF segment is the camera's
  metadata), to a table of RAF records and to the sensor data.

Only locations are computed here; the EXIF engine does the editing.
"""
from __future__ import annotations

import hashlib
import os
import struct
from typing import Iterator, Optional

from app.core.models import Cancelled, MalformedFile

CANON_UUID = bytes.fromhex("85c0b687820f11e08111f4ce462b6a48")
XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
CMT_ROOTS = {b"CMT1": "IFD0", b"CMT2": "ExifIFD", b"CMT4": "GPS"}
RAF_MAGIC = b"FUJIFILMCCD-RAW"
CHUNK = 4 * 1024 * 1024


def _boxes(f, start: int, end: int) -> Iterator[tuple[bytes, int, int, int, bytes]]:
    """(type, header offset, payload offset, end offset, uuid) of the boxes between two offsets."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        head = f.read(32)
        size, typ = struct.unpack_from(">I4s", head, 0)
        hdr = 8
        if size == 1 and len(head) >= 16:
            size, hdr = struct.unpack_from(">Q", head, 8)[0], 16
        elif size == 0:
            size = end - pos
        uuid = b""
        if typ == b"uuid":
            uuid = head[hdr:hdr + 16]
            hdr += 16
        if size < hdr or pos + size > end:
            raise MalformedFile(f"Invalid box at offset {pos}")
        yield typ, pos, pos + hdr, pos + size, uuid
        pos += size


# ---------------------------------------------------------------------------------------------------- CR3
def cr3_blocks(path: str) -> list[tuple[int, int, str]]:
    """EXIF blocks of a CR3 file: [(offset of the TIFF header, size of the block, name of its directory)]."""
    out = []
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        for typ, _pos, start, end, _uuid in _boxes(f, 0, size):
            if typ != b"moov":
                continue
            for t2, _p2, s2, e2, uuid in _boxes(f, start, end):
                if t2 == b"uuid" and uuid == CANON_UUID:
                    for t3, _p3, s3, e3, _u in _boxes(f, s2, e2):
                        if t3 in CMT_ROOTS and e3 - s3 >= 8:
                            out.append((s3, e3 - s3, CMT_ROOTS[t3]))
    return out


def cr3_xmp(path: str) -> Optional[tuple[int, int, int]]:
    """(box header offset, packet offset, room for the packet) of the XMP box of a CR3 file."""
    with open(path, "rb") as f:
        for typ, pos, start, end, uuid in _boxes(f, 0, os.path.getsize(path)):
            if typ == b"uuid" and uuid == XMP_UUID:
                return pos, start, end - start
    return None


def fit_packet(packet: bytes, room: int) -> Optional[bytes]:
    """The packet laid out in exactly `room` bytes; None when it cannot fit.

    Only the white-space padding in front of the packet trailer is adjusted (that is what it is there for); the
    XML itself is kept byte for byte.
    """
    if len(packet) == room:
        return packet
    if bytes(1) in packet[:64]:                 # UTF-16 / UTF-32 packet: its padding is not single bytes
        return None
    at = packet.rfind(b"<?xpacket end")
    body, trailer = (packet, b"") if at < 0 else (packet[:at].rstrip(), packet[at:])
    pad = room - len(body) - len(trailer)
    if pad < 0:
        return None
    if at < 0 or pad == 0:
        return body + b" " * pad + trailer       # white space behind the document element is legal XML
    return body + bytes([10]) + b" " * (pad - 1) + trailer


def cr3_media_hash(path: str, cancel=None) -> Optional[str]:
    """SHA-256 of the image data ('mdat' payloads) of a CR3 file."""
    h = hashlib.sha256()
    found = False
    with open(path, "rb") as f:
        for typ, _pos, start, end, _uuid in list(_boxes(f, 0, os.path.getsize(path))):
            if typ != b"mdat":
                continue
            found = True
            _digest(f, start, end - start, h, cancel)
    return h.hexdigest() if found else None


# ---------------------------------------------------------------------------------------------------- RAF
def _raf_header(f) -> Optional[bytes]:
    f.seek(0)
    head = f.read(148)
    return head if len(head) >= 108 and head.startswith(RAF_MAGIC) else None


def raf_exif(path: str) -> Optional[tuple[int, int]]:
    """(offset of the TIFF header, size of the block) of the EXIF segment in the JPEG embedded in a RAF file."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = _raf_header(f)
        if head is None:
            return None
        joff, jlen = struct.unpack_from(">II", head, 84)
        end = min(size, joff + jlen)
        f.seek(joff)
        if joff < 108 or f.read(2) != b"\xff\xd8":
            return None
        pos = joff + 2
        while pos + 4 <= end:
            f.seek(pos)
            m = f.read(10)
            if len(m) < 4 or m[0] != 0xFF or m[1] in (0xDA, 0xD9):
                return None
            seg = struct.unpack_from(">H", m, 2)[0]
            if seg < 2 or pos + 2 + seg > end:
                return None
            if m[1] == 0xE1 and m[4:10] == b"Exif\x00\x00" and seg >= 16:
                return pos + 10, seg - 8
            pos += 2 + seg
    return None


def raf_media_hash(path: str, cancel=None) -> Optional[str]:
    """SHA-256 of everything a RAF header points to except the embedded JPEG (record table and sensor data)."""
    size = os.path.getsize(path)
    h = hashlib.sha256()
    found = False
    with open(path, "rb") as f:
        head = _raf_header(f)
        if head is None:
            return None
        joff = struct.unpack_from(">I", head, 84)[0]
        for at in (0x5C, 0x64, 0x78, 0x80):
            if at + 8 > len(head) or at + 8 > joff:
                continue
            start, length = struct.unpack_from(">II", head, at)
            if not start or not length:
                continue
            if start + length > size:
                raise MalformedFile("RAF header points outside the file")
            found = True
            _digest(f, start, length, h, cancel)
    return h.hexdigest() if found else None


def _digest(f, start: int, length: int, h, cancel) -> None:
    f.seek(start)
    left = length
    while left > 0:
        if cancel and cancel():
            raise Cancelled("Operation cancelled")
        chunk = f.read(min(CHUNK, left))
        if not chunk:
            raise MalformedFile("Unexpected end of file")
        h.update(chunk)
        left -= len(chunk)
