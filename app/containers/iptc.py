"""Native IPTC-IIM editor.

IPTC "IIM" metadata is a flat list of datasets ``0x1C, record, dataset, length, data``. It lives in a Photoshop
image resource (0x0404) - inside the APP13 segment of a JPEG or the resource section of a PSD - or in TIFF tag
33723. Datasets are edited one by one; everything that is not selected keeps its bytes and its order.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Optional

from app.core.models import MalformedFile

RES_IPTC = 0x0404
TIFF_TAG = 0x83BB
UTF8_MARK = b"\x1b%G"
PS_SIG = b"Photoshop 3.0\x00"

# ExifTool tag name -> (record, dataset)
TAGS: dict[str, tuple[int, int]] = {
    "EnvelopeRecordVersion": (1, 0), "Destination": (1, 5), "FileFormat": (1, 20), "FileVersion": (1, 22),
    "ServiceIdentifier": (1, 30), "EnvelopeNumber": (1, 40), "ProductID": (1, 50), "EnvelopePriority": (1, 60),
    "DateSent": (1, 70), "TimeSent": (1, 80), "CodedCharacterSet": (1, 90), "UniqueObjectName": (1, 100),
    "ARMIdentifier": (1, 120), "ARMVersion": (1, 122),
    "ApplicationRecordVersion": (2, 0), "ObjectTypeReference": (2, 3), "ObjectAttributeReference": (2, 4),
    "ObjectName": (2, 5), "EditStatus": (2, 7), "EditorialUpdate": (2, 8), "Urgency": (2, 10),
    "SubjectReference": (2, 12), "Category": (2, 15), "SupplementalCategories": (2, 20), "FixtureIdentifier": (2, 22),
    "Keywords": (2, 25), "ContentLocationCode": (2, 26), "ContentLocationName": (2, 27), "ReleaseDate": (2, 30),
    "ReleaseTime": (2, 35), "ExpirationDate": (2, 37), "ExpirationTime": (2, 38), "SpecialInstructions": (2, 40),
    "ActionAdvised": (2, 42), "ReferenceService": (2, 45), "ReferenceDate": (2, 47), "ReferenceNumber": (2, 50),
    "DateCreated": (2, 55), "TimeCreated": (2, 60), "DigitalCreationDate": (2, 62), "DigitalCreationTime": (2, 63),
    "OriginatingProgram": (2, 65), "ProgramVersion": (2, 70), "ObjectCycle": (2, 75), "By-line": (2, 80),
    "By-lineTitle": (2, 85), "City": (2, 90), "Sub-location": (2, 92), "Province-State": (2, 95),
    "Country-PrimaryLocationCode": (2, 100), "Country-PrimaryLocationName": (2, 101),
    "OriginalTransmissionReference": (2, 103), "Headline": (2, 105), "Credit": (2, 110), "Source": (2, 115),
    "CopyrightNotice": (2, 116), "Contact": (2, 118), "Caption-Abstract": (2, 120), "LocalCaption": (2, 121),
    "Writer-Editor": (2, 122), "ImageType": (2, 130), "ImageOrientation": (2, 131), "LanguageIdentifier": (2, 135),
    "JobID": (2, 184), "MasterDocumentID": (2, 185), "ShortDocumentID": (2, 186), "UniqueDocumentID": (2, 187),
    "OwnerID": (2, 188), "ClassifyState": (2, 225), "SimilarityIndex": (2, 228), "DocumentNotes": (2, 230),
    "DocumentHistory": (2, 231), "ExifCameraInfo": (2, 232), "CatalogSets": (2, 255),
}
# Repeatable datasets that are written one entry per ", "-separated part. Names (By-line, Contact ...) are also
# repeatable but are written as one value, because "Doe, Jane" is far more often one person than two.
LISTS = {(2, 12), (2, 20), (2, 25)}
BINARY = {(1, 0), (1, 20), (1, 22), (1, 90), (1, 122), (2, 0)}       # never written from text
DATES = {(1, 70), (2, 30), (2, 37), (2, 47), (2, 55), (2, 62)}
TIMES = {(1, 80), (2, 35), (2, 38), (2, 60), (2, 63)}


def parse_iim(data: bytes) -> list[tuple[int, int, bytes]]:
    out, p = [], 0
    while p < len(data):
        if data[p] != 0x1C:
            if not any(data[p:]):
                break                              # zero padding (TIFF stores the block in 4-byte units)
            raise MalformedFile("Corrupt IPTC block")
        if p + 5 > len(data):
            raise MalformedFile("Truncated IPTC dataset")
        rec, ds, size = data[p + 1], data[p + 2], struct.unpack_from(">H", data, p + 3)[0]
        p += 5
        if size & 0x8000:                          # extended dataset: the length field holds the size of the length
            n = size & 0x7FFF
            if n > 8 or p + n > len(data):
                raise MalformedFile("Corrupt extended IPTC dataset")
            size = int.from_bytes(data[p:p + n], "big")
            p += n
        if p + size > len(data):
            raise MalformedFile("Truncated IPTC dataset")
        out.append((rec, ds, bytes(data[p:p + size])))
        p += size
    return out


def build_iim(items: list[tuple[int, int, bytes]]) -> bytes:
    out = bytearray()
    for rec, ds, value in items:
        out += bytes([0x1C, rec, ds])
        out += struct.pack(">H", len(value)) if len(value) < 0x8000 else struct.pack(">HI", 0x8004, len(value))
        out += value
    return bytes(out)


@dataclass
class IptcBlock:
    items: list[tuple[int, int, bytes]] = field(default_factory=list)
    changed: bool = False

    @classmethod
    def parse(cls, data: Optional[bytes]) -> "IptcBlock":
        return cls(parse_iim(data) if data else [])

    @property
    def utf8(self) -> bool:
        return any(r == 1 and d == 90 and v == UTF8_MARK for r, d, v in self.items)

    def is_empty(self) -> bool:
        """Only version / character-set markers are left."""
        return not any((r, d) not in ((1, 0), (1, 90), (2, 0)) for r, d, _v in self.items)

    def remove(self, key: tuple[int, int]) -> bool:
        kept = [it for it in self.items if (it[0], it[1]) != key]
        if len(kept) == len(self.items):
            return False
        self.items, self.changed = kept, True
        return True

    def _encode(self, text: str) -> Optional[bytes]:
        if self.utf8:
            return text.encode("utf-8")
        try:
            return text.encode("ascii")
        except UnicodeEncodeError:
            pass
        try:
            return text.encode("cp1252")            # the block's legacy encoding
        except UnicodeEncodeError:
            return None

    def set(self, key: tuple[int, int], text: str) -> bool:
        """Write a dataset from display text. False when the text cannot be stored by this engine."""
        if key in BINARY:
            return False
        if not self.items:          # a new block: UTF-8, with the version markers readers expect
            self.items = [(1, 0, b"\x00\x04"), (1, 90, UTF8_MARK), (2, 0, b"\x00\x04")]
        if key in DATES:
            digits = "".join(c for c in text if c.isdigit())
            if len(digits) != 8:
                return False
            values = [digits.encode("ascii")]
        elif key in TIMES:
            t = text.strip().replace(":", "")
            if len(t) == 6 and t.isdigit():
                t += "+0000"
            if len(t) != 11 or t[6] not in "+-" or not (t[:6] + t[7:]).isdigit():
                return False
            values = [t.encode("ascii")]
        else:
            parts = [p for p in text.split(", ")] if key in LISTS else [text]
            encoded = [self._encode(p) for p in parts]
            if any(e is None for e in encoded):
                return False
            values = [e for e in encoded if e or len(parts) == 1]
        new = [(key[0], key[1], v) for v in values]
        at = next((i for i, it in enumerate(self.items) if (it[0], it[1]) == key), None)
        rest = [it for it in self.items if (it[0], it[1]) != key]
        if at is None:
            # datasets are kept in record / dataset order
            at = next((i for i, it in enumerate(rest) if (it[0], it[1]) > key), len(rest))
        else:
            at = min(at, len(rest))
        self.items = rest[:at] + new + rest[at:]
        self.changed = True
        return True

    def render(self) -> bytes:
        return build_iim(self.items)


# ------------------------------------------------------------------ Photoshop image resources (JPEG APP13)
@dataclass
class PsResource:
    sig: bytes
    id: int
    name: bytes                 # Pascal string bytes including the length byte and padding
    data: bytes


def parse_resources(payload: bytes) -> list[PsResource]:
    out, p = [], 0
    while p + 12 <= len(payload):
        sig = payload[p:p + 4]
        if sig not in (b"8BIM", b"MeSa", b"AgHg", b"PHUT", b"DCSR", b"8B64"):
            raise MalformedFile("Corrupt Photoshop resource block")
        rid = struct.unpack_from(">H", payload, p + 4)[0]
        nlen = 1 + payload[p + 6]
        nlen += nlen & 1
        q = p + 6 + nlen
        if q + 4 > len(payload):
            raise MalformedFile("Truncated Photoshop resource block")
        size = struct.unpack_from(">I", payload, q)[0]
        if q + 4 + size > len(payload):
            raise MalformedFile("Truncated Photoshop resource")
        out.append(PsResource(sig, rid, payload[p + 6:q], payload[q + 4:q + 4 + size]))
        p = q + 4 + size + (size & 1)
    if any(payload[p:]):
        raise MalformedFile("Unexpected data after the Photoshop resources")
    return out


def build_resources(resources: list[PsResource]) -> bytes:
    out = bytearray()
    for r in resources:
        out += r.sig + struct.pack(">H", r.id) + r.name + struct.pack(">I", len(r.data)) + r.data
        if len(r.data) & 1:
            out += b"\x00"
    return bytes(out)


def plan(ops, fmap) -> tuple[list, list, list]:
    """Split operations into IPTC (removals, edits, adds) that this engine understands: [(marker, key, value)]."""
    from app.core.models import ADD, EDIT, REMOVE
    removals, edits, adds = [], [], []
    for op in ops:
        if op.action == ADD:
            group, _, tag = op.name.partition(":")
            if op.backend == "exiftool" and group == "IPTC" and tag in TAGS and TAGS[tag] not in BINARY:
                adds.append(("add:" + op.name, TAGS[tag], op.value))
            continue
        f = fmap.get(op.field_id)
        if f is None or f.backend != "exiftool" or f.group != "IPTC" or f.protected or f.id.startswith("emb:"):
            continue
        key = TAGS.get(f.name.split(":")[-1])
        if key is None:
            continue
        if op.action == REMOVE:
            removals.append((f.id, key, None))
        elif op.action == EDIT:
            edits.append((f.id, key, op.value))
    return removals, edits, adds


def apply(data: Optional[bytes], ops, fmap) -> tuple[Optional[bytes], set[str], bool]:
    """Run the IPTC operations on a block (None: the file has none).

    Returns (new block or None when no block remains, handled markers, something changed).
    """
    removals, edits, adds = plan(ops, fmap)
    if not (removals or edits or adds):
        return data, set(), False
    try:
        block = IptcBlock.parse(data)
    except MalformedFile:
        return data, set(), False
    handled: set[str] = set()
    for marker, key, _v in removals:
        if block.remove(key):
            handled.add(marker)           # a dataset this block does not hold is left to another engine
    for marker, key, value in edits + adds:
        if block.set(key, value):
            handled.add(marker)
    if not block.changed:
        return data, handled, False
    if block.is_empty():
        return None, handled, True
    return block.render(), handled, True
