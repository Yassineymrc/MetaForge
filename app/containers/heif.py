"""HEIF / AVIF item-level access on top of the ISO BMFF module.

Metadata in HEIC / AVIF files lives in *items* (Exif, XMP as a 'mime' item) that are
located through the item location box. This module lists items and edits them natively:
overwrite in place, relocate grown data into a new mdat box, or remove an item together
with its item-info, location, reference and property-association entries.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Optional

from app.containers.isobmff import Box, Mp4File, _sub_boxes, make_box
from app.core.models import MalformedFile, UnsupportedOperation

METADATA_TYPES = {"Exif", "mime", "uri "}
XMP_MIME = "application/rdf+xml"


@dataclass
class Item:
    id: int
    type: str = ""
    name: str = ""
    content_type: str = ""
    method: int = 0
    extents: list[tuple[int, int]] = field(default_factory=list)   # absolute (offset, length)
    describes: list[int] = field(default_factory=list)             # 'cdsc' targets

    @property
    def size(self) -> int:
        return sum(n for _o, n in self.extents)

    @property
    def is_xmp(self) -> bool:
        return self.type == "mime" and self.content_type.lower().startswith(XMP_MIME)


def _cstr(raw: bytes, p: int) -> tuple[str, int]:
    e = raw.find(b"\x00", p)
    if e < 0:
        return raw[p:].decode("utf-8", "replace"), len(raw)
    return raw[p:e].decode("utf-8", "replace"), e + 1


class HeifItems:
    def __init__(self, mp4: Mp4File):
        self.mp4 = mp4
        self.meta: Optional[Box] = next((b for b in mp4.top if b.type == b"meta" and b.children is not None), None)
        self.items: dict[int, Item] = {}
        self.primary: Optional[int] = None
        if self.meta is None:
            return
        self._read_iinf()
        self._read_iloc()
        self._read_iref()
        pitm = self.meta.find(b"pitm")
        if pitm is not None and pitm.raw and len(pitm.raw) >= 6:
            self.primary = int.from_bytes(pitm.raw[4:8] if pitm.raw[0] else pitm.raw[4:6], "big")

    # ------------------------------------------------------------------ reading
    def _read_iinf(self) -> None:
        iinf = self.meta.find(b"iinf")
        if iinf is None or not iinf.raw:
            return
        raw = iinf.raw
        p = 8 if raw[0] else 6
        for typ, s, e in _sub_boxes(raw[p:]):
            body = raw[p + s:p + e]
            if typ != b"infe" or len(body) < 8:
                continue
            ver = body[0]
            if ver < 2:
                continue
            q = 4
            iid = int.from_bytes(body[q:q + (4 if ver == 3 else 2)], "big")
            q += (4 if ver == 3 else 2) + 2
            itype = body[q:q + 4].decode("latin-1")
            q += 4
            name, q = _cstr(body, q)
            ctype = ""
            if itype == "mime":
                ctype, q = _cstr(body, q)
            self.items[iid] = Item(iid, itype, name, ctype)

    def _iloc_entries(self, raw: bytes) -> list[dict]:
        """Parsed item location entries with the positions of their fields inside the box payload."""
        ver = raw[0]
        osz, lsz, bsz = raw[4] >> 4, raw[4] & 15, raw[5] >> 4
        isz = (raw[5] & 15) if ver in (1, 2) else 0
        p = 6
        idw = 4 if ver == 2 else 2
        count = int.from_bytes(raw[p:p + idw], "big")
        p += idw
        out = []
        for _ in range(count):
            start = p
            iid = int.from_bytes(raw[p:p + idw], "big")
            p += idw
            method = 0
            if ver in (1, 2):
                method = int.from_bytes(raw[p:p + 2], "big") & 15
                p += 2
            p += 2
            base_pos, base = p, int.from_bytes(raw[p:p + bsz], "big") if bsz else 0
            p += bsz
            n = int.from_bytes(raw[p:p + 2], "big")
            p += 2
            ext = []
            for _e in range(n):
                p += isz
                opos, off = p, int.from_bytes(raw[p:p + osz], "big") if osz else 0
                p += osz
                lpos, ln = p, int.from_bytes(raw[p:p + lsz], "big") if lsz else 0
                p += lsz
                ext.append({"opos": opos, "off": off, "lpos": lpos, "len": ln})
            if p > len(raw):
                raise MalformedFile("Corrupt item location box")
            out.append({"id": iid, "method": method, "start": start, "end": p, "base_pos": base_pos, "base": base,
                        "ext": ext, "osz": osz, "lsz": lsz, "bsz": bsz, "idw": idw, "ver": ver})
        return out

    def _read_iloc(self) -> None:
        iloc = self.meta.find(b"iloc")
        if iloc is None or not iloc.raw or len(iloc.raw) < 8:
            return
        idat = self.meta.find(b"idat")
        for e in self._iloc_entries(iloc.raw):
            item = self.items.setdefault(e["id"], Item(e["id"]))
            item.method = e["method"]
            origin = 0
            if e["method"] == 1 and idat is not None and idat.offset is not None:
                origin = idat.offset + idat.hdr
            item.extents = [(origin + e["base"] + x["off"], x["len"]) for x in e["ext"]]

    def _read_iref(self) -> None:
        iref = self.meta.find(b"iref")
        if iref is None or not iref.raw:
            return
        w = 4 if iref.raw[0] else 2
        for typ, s, e in _sub_boxes(iref.raw[4:]):
            body = iref.raw[4 + s:4 + e]
            if typ != b"cdsc" or len(body) < w + 2:
                continue
            src = int.from_bytes(body[:w], "big")
            n = int.from_bytes(body[w:w + 2], "big")
            targets = [int.from_bytes(body[w + 2 + i * w:w + 2 + (i + 1) * w], "big") for i in range(n)]
            if src in self.items:
                self.items[src].describes = targets

    def metadata_items(self) -> list[Item]:
        return [i for i in self.items.values() if i.type in METADATA_TYPES]

    def read(self, item: Item) -> bytes:
        return b"".join(self.mp4.read_at(o, n) for o, n in item.extents)

    def exif_tiff_base(self, item: Item) -> Optional[tuple[int, int]]:
        """(absolute file offset of the TIFF header, length available) for an Exif item."""
        if item.type != "Exif" or len(item.extents) != 1 or item.method != 0:
            return None
        off, ln = item.extents[0]
        head = self.mp4.read_at(off, 4)
        if len(head) < 4:
            return None
        skip = 4 + int.from_bytes(head, "big")
        return (off + skip, ln - skip) if skip < ln else None

    # ------------------------------------------------------------------ editing
    def replace_data(self, item: Item, data: bytes) -> str:
        """Store new data for an item. Returns 'in-place' or 'relocated'.

        A single-extent item stored in the file is overwritten where it is when the new data fits. Otherwise -
        and for items split over several extents or stored in the 'idat' box - the old bytes are wiped and the
        item moves to a new 'mdat' box as one extent.
        """
        iloc = self.meta.find(b"iloc")
        simple = len(item.extents) == 1 and item.method == 0
        if item.method not in (0, 1):
            raise UnsupportedOperation("Items built from other items cannot be rewritten")
        if simple and len(data) <= item.extents[0][1]:
            off, ln = item.extents[0]
            self.mp4.add_overlay(off, data + bytes(ln - len(data)))
            iloc.raw = self._set_extent(iloc.raw, item.id, None, len(data))
            self.mp4.note_iloc_change(iloc)
            return "in-place"
        self._wipe(item)
        if not simple:
            entry = next((e for e in self._iloc_entries(iloc.raw) if e["id"] == item.id), None)
            if entry is None:
                raise UnsupportedOperation("Item not found in the item location box")
            iloc.raw = iloc.raw[:entry["start"]] + self._make_entry(iloc.raw, item.id, len(data)) \
                + iloc.raw[entry["end"]:]
            item.method = 0
        else:
            iloc.raw = self._set_extent(iloc.raw, item.id, None, len(data))
        box = make_box(b"mdat", data)
        self.mp4.top.append(box)
        self.mp4.note_iloc_change(iloc)
        self.mp4.relocations.append((iloc, item.id, box, self._set_extent))
        return "relocated"

    def _wipe(self, item: Item) -> None:
        """Overwrite the bytes an item currently occupies with zeros."""
        idat = self.meta.find(b"idat")
        for off, ln in item.extents:
            if item.method == 1 and idat is not None and idat.raw is not None and idat.offset is not None:
                rel = off - (idat.offset + idat.hdr)
                if 0 <= rel and rel + ln <= len(idat.raw):
                    idat.raw = idat.raw[:rel] + bytes(ln) + idat.raw[rel + ln:]
            elif item.method == 0:
                self.mp4.add_overlay(off, None, ln)

    @staticmethod
    def _iloc_layout(raw: bytes) -> tuple[int, int, int, int, int, int]:
        ver = raw[0]
        return (ver, 4 if ver == 2 else 2, raw[4] >> 4, raw[4] & 15, raw[5] >> 4,
                (raw[5] & 15) if ver in (1, 2) else 0)

    def _make_entry(self, raw: bytes, iid: int, length: int) -> bytes:
        """A location entry for one extent stored in this file; its offset is filled in when the file is laid out."""
        ver, idw, osz, lsz, bsz, isz = self._iloc_layout(raw)
        if not lsz or length >= 1 << (8 * lsz) or not (osz or bsz) or iid >= 1 << (8 * idw):
            raise UnsupportedOperation("The item location box of this file cannot describe a new item")
        out = iid.to_bytes(idw, "big")
        if ver in (1, 2):
            out += bytes(2)                         # construction method 0: data is in the file
        return out + bytes(2) + bytes(bsz) + (1).to_bytes(2, "big") + bytes(isz) + bytes(osz) + length.to_bytes(lsz, "big")

    def add_item(self, itype: str, data: bytes, content_type: str = "") -> Item:
        """Create a metadata item (Exif, or XMP as a 'mime' item) that describes the primary image."""
        meta = self.meta
        iinf, iloc = meta.find(b"iinf"), meta.find(b"iloc")
        if iinf is None or iloc is None or not iinf.raw or not iloc.raw or self.primary is None:
            raise UnsupportedOperation("This file has no item tables to add a metadata item to")
        iid = max(self.items, default=0) + 1
        wide = iid > 0xFFFF
        body = bytes([3 if wide else 2, 0, 0, 0]) + iid.to_bytes(4 if wide else 2, "big") + bytes(2) \
            + itype.encode("latin-1")[:4].ljust(4) + b"\x00"
        if itype == "mime":
            body += content_type.encode("utf-8") + b"\x00"
        infe = struct.pack(">I4s", 8 + len(body), b"infe") + body
        cw = 4 if iinf.raw[0] else 2
        count = int.from_bytes(iinf.raw[4:4 + cw], "big") + 1
        if count >= 1 << (8 * cw):
            raise UnsupportedOperation("The item information box is full")
        entry = self._make_entry(iloc.raw, iid, len(data))                  # may refuse before anything changes
        old_iref = meta.find(b"iref")
        if max(iid, self.primary) >= 1 << (8 * (4 if (old_iref is not None and old_iref.raw and old_iref.raw[0]) else 2)):
            raise UnsupportedOperation("The item reference box cannot hold the new item id")
        iinf.raw = iinf.raw[:4] + count.to_bytes(cw, "big") + iinf.raw[4 + cw:] + infe
        ver, idw = iloc.raw[0], (4 if iloc.raw[0] == 2 else 2)
        entries = self._iloc_entries(iloc.raw)
        end = entries[-1]["end"] if entries else 6 + idw
        n = int.from_bytes(iloc.raw[6:6 + idw], "big") + 1
        iloc.raw = iloc.raw[:6] + n.to_bytes(idw, "big") + iloc.raw[6 + idw:end] + entry + iloc.raw[end:]
        iref = meta.find(b"iref")
        w = 4 if (iref is not None and iref.raw and iref.raw[0]) else 2
        if max(iid, self.primary) >= 1 << (8 * w):
            raise UnsupportedOperation("The item reference box cannot hold the new item id")
        ref_body = iid.to_bytes(w, "big") + (1).to_bytes(2, "big") + self.primary.to_bytes(w, "big")
        ref = struct.pack(">I4s", 8 + len(ref_body), b"cdsc") + ref_body
        if iref is not None and iref.raw:
            iref.raw += ref
        else:
            new = make_box(b"iref", bytes(4) + ref)
            new.parent = meta
            meta.children.insert(meta.children.index(iloc) + 1, new)
        box = make_box(b"mdat", data)
        self.mp4.top.append(box)
        self.mp4.note_iloc_change(iloc)
        self.mp4.relocations.append((iloc, iid, box, self._set_extent))
        item = Item(iid, itype, "", content_type, 0, [], [self.primary])
        self.items[iid] = item
        return item

    def _set_extent(self, raw: bytes, iid: int, offset: Optional[int], length: Optional[int]) -> bytes:
        ba = bytearray(raw)
        for e in self._iloc_entries(raw):
            if e["id"] != iid or not e["ext"]:
                continue
            x = e["ext"][0]
            if length is not None:
                if not e["lsz"] or length >= 1 << (8 * e["lsz"]):
                    raise UnsupportedOperation("Item length does not fit the item location box")
                ba[x["lpos"]:x["lpos"] + e["lsz"]] = length.to_bytes(e["lsz"], "big")
            if offset is not None:
                if e["osz"]:
                    if offset >= 1 << (8 * e["osz"]):
                        raise UnsupportedOperation("Item offset does not fit the item location box")
                    ba[x["opos"]:x["opos"] + e["osz"]] = offset.to_bytes(e["osz"], "big")
                    if e["bsz"]:
                        ba[e["base_pos"]:e["base_pos"] + e["bsz"]] = bytes(e["bsz"])
                elif e["bsz"]:
                    if offset >= 1 << (8 * e["bsz"]):
                        raise UnsupportedOperation("Item offset does not fit the item location box")
                    ba[e["base_pos"]:e["base_pos"] + e["bsz"]] = offset.to_bytes(e["bsz"], "big")
                else:
                    raise UnsupportedOperation("Item location box cannot hold an offset")
            return bytes(ba)
        raise UnsupportedOperation("Item not found in the item location box")

    def remove(self, item: Item) -> None:
        """Delete an item: info entry, location entry, references, property associations and its bytes."""
        meta = self.meta
        iinf, iloc, iref = meta.find(b"iinf"), meta.find(b"iloc"), meta.find(b"iref")
        # item info
        raw = iinf.raw
        p = 8 if raw[0] else 6
        kept, n = b"", 0
        for typ, s, e in _sub_boxes(raw[p:]):
            body = raw[p + s:p + e]
            ver = body[0] if body else 0
            iid = int.from_bytes(body[4:4 + (4 if ver == 3 else 2)], "big") if len(body) >= 8 else -1
            if typ == b"infe" and iid == item.id:
                continue
            kept += raw[p + s - 8:p + e]
            n += 1
        iinf.raw = raw[:4] + n.to_bytes(4 if raw[0] else 2, "big") + kept
        # item location
        raw = iloc.raw
        entries = self._iloc_entries(raw)
        idw = entries[0]["idw"] if entries else 2
        kept = [e for e in entries if e["id"] != item.id]
        body = b"".join(raw[e["start"]:e["end"]] for e in kept)
        tail = raw[entries[-1]["end"]:] if entries else b""
        iloc.raw = raw[:6] + len(kept).to_bytes(idw, "big") + body + tail
        self.mp4.note_iloc_change(iloc)
        # item references
        if iref is not None and iref.raw:
            w = 4 if iref.raw[0] else 2
            out = iref.raw[:4]
            for typ, s, e in _sub_boxes(iref.raw[4:]):
                rb = iref.raw[4 + s:4 + e]
                src = int.from_bytes(rb[:w], "big")
                cnt = int.from_bytes(rb[w:w + 2], "big")
                targets = [rb[w + 2 + i * w:w + 2 + (i + 1) * w] for i in range(cnt)]
                targets = [t for t in targets if int.from_bytes(t, "big") != item.id]
                if src == item.id or not targets:
                    continue
                payload = rb[:w] + len(targets).to_bytes(2, "big") + b"".join(targets)
                out += struct.pack(">I4s", 8 + len(payload), typ) + payload
            if len(out) > 4:
                iref.raw = out
            else:
                meta.children = [c for c in meta.children if c is not iref]
        # property associations
        iprp = meta.find(b"iprp")
        if iprp is not None and iprp.raw:
            out = b""
            for typ, s, e in _sub_boxes(iprp.raw):
                body = iprp.raw[s:e]
                if typ == b"ipma" and len(body) >= 8:
                    ver, flags = body[0], int.from_bytes(body[1:4], "big")
                    idw2, aw = (4 if ver >= 1 else 2), (2 if flags & 1 else 1)
                    cnt = int.from_bytes(body[4:8], "big")
                    q, keep, kn = 8, b"", 0
                    for _ in range(cnt):
                        if q + idw2 + 1 > len(body):
                            raise MalformedFile("Corrupt item property association box")
                        iid = int.from_bytes(body[q:q + idw2], "big")
                        an = body[q + idw2]
                        end = q + idw2 + 1 + an * aw
                        if iid != item.id:
                            keep += body[q:end]
                            kn += 1
                        q = end
                    body = body[:4] + kn.to_bytes(4, "big") + keep
                out += struct.pack(">I4s", 8 + len(body), typ) + body
            iprp.raw = out
        self._wipe(item)                 # its bytes are zeroed, in the file or in the 'idat' box
        self.items.pop(item.id, None)
