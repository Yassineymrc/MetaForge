"""MP4 / MOV / M4V / 3GP adapter built on the native ISO BMFF module and the XMP engine."""
from __future__ import annotations

import bisect
import struct
from typing import Optional

from app.containers import isobmff as iso
from app.containers.isobmff import Box, Mp4File
from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, STRAT_NATIVE, STRAT_REBUILD, ApplyResult, Context, Inspection,
                             MalformedFile, MetaField, Operation, StructNode, UnsupportedOperation)
from app.formats.base import BitstreamView
from app.formats.base import Adapter, XMP_ADDABLE, carrier_key, process_xmp, xmp_fields

ILST_NAMES = {
    "©nam": "Title", "©ART": "Artist", "©alb": "Album", "©day": "Date", "©too": "Encoder", "©cmt": "Comment",
    "©gen": "Genre", "©wrt": "Composer", "desc": "Description", "cprt": "Copyright", "covr": "CoverArt",
    "©xyz": "GPSCoordinates", "aART": "AlbumArtist", "©grp": "Grouping", "©lyr": "Lyrics",
    "ldes": "LongDescription", "©mak": "Make", "©mod": "Model", "©swr": "Software", "tvsh": "TVShow",
    "©enc": "EncodedBy", "purd": "PurchaseDate", "apID": "AppleStoreAccount", "ownr": "Owner",
    "sonm": "SortName", "©des": "Description", "©cpy": "Copyright", "©inf": "Information",
    "©aut": "Author", "©dir": "Director", "©prd": "Producer", "©src": "Source", "©fmt": "Format",
    "©TIM": "StartTimecode", "©TSC": "TimeScale", "©TSZ": "TimeSampleSize", "©req": "Requirements",
    "titl": "Title", "dscp": "Description", "auth": "Author", "perf": "Performer", "gnre": "Genre",
    "albm": "Album", "yrrc": "Year", "kywd": "Keywords", "loci": "Location", "Xtra": "WindowsMediaXtra",
    "chpl": "Chapters", "FIRM": "Firmware", "LENS": "LensSerial", "CAME": "CameraSerial",
    "MUID": "MediaUID", "GPMF": "GoProMetadata", "thma": "Thumbnail", "SETT": "CameraSettings",
    "hnti": "HintInfo", "name": "Name", "tagc": "TagCollection", "smrd": "SamsungMetadata",
    "mcvr": "SamsungCover", "©dji": "DJIMetadata", "btec": "DJIBluetooth",
}
ADD_ITEMS = {"Title": "©nam", "Artist": "©ART", "Comment": "©cmt", "Description": "desc", "Copyright": "cprt",
             "Date": "©day", "Encoder": "©too", "Album": "©alb", "Genre": "©gen"}
ADD_QT = {"Title": "©nam", "Comment": "©cmt", "Copyright": "©cpy", "Software": "©swr", "Date": "©day",
          "Author": "©aut", "Description": "©des", "Make": "©mak", "Model": "©mod", "Information": "©inf",
          "Artist": "©ART"}
ADD_KEYS = ["com.apple.quicktime.title", "com.apple.quicktime.comment", "com.apple.quicktime.author",
            "com.apple.quicktime.copyright", "com.apple.quicktime.description", "com.apple.quicktime.creationdate",
            "com.apple.quicktime.location.ISO6709", "com.apple.quicktime.make", "com.apple.quicktime.model",
            "com.apple.quicktime.software", "com.apple.quicktime.keywords"]
TECH_UDTA = {"©TIM", "©TSC", "©TSZ"}
# sample formats of timed-metadata tracks that carry GPS / sensor telemetry
TELEMETRY_FORMATS = {"gpmd", "camm", "mebx", "djmd", "dbgi", "fdsc", "mett", "metx", "urim"}
DEVICE_FORMATS = {"rtmd", "tims", "tmpn"}
CONTENT_HANDLERS = {"tmcd", "text", "sbtl", "subt", "clcp", "hint", "sdsm", "odsm", "subp", "chap"}


class Mp4Adapter(Adapter):
    name = "ISO BMFF / QuickTime (native)"
    kind = "video"
    extensions = (".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".m4a", ".qt", ".f4v", ".m4b", ".mqv")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "stream + payload hash"}

    # ------------------------------------------------------------------ indexing
    def _index(self, mp4: Mp4File) -> tuple[list[MetaField], dict[str, tuple], list[tuple[Box, bytes]]]:
        """Deterministically map field ids to boxes. Returns (fields, id->(kind, box, extra), xmp carriers)."""
        fields: list[MetaField] = []
        refs: dict[str, tuple] = {}
        carriers: list[tuple[Box, bytes]] = []

        def add(fid: str, kind: str, box: Box, extra=None, **kw) -> None:
            kw.setdefault("backend", "box")
            kw.setdefault("offset", box.offset)
            kw.setdefault("size", box.size)
            f = MetaField(id=fid, **kw)
            if "sensitivity" not in kw:
                f.sensitivity = classify.sensitivity_for(f.category)
            fields.append(f)
            refs[fid] = (kind, box, extra)

        major, compat = mp4.brands()
        ftyp = next((b for b in mp4.top if b.type == b"ftyp"), None)
        if ftyp is not None:
            add("box:/ftyp", "info", ftyp, name="ftyp:Brands", value=f"{major} (compatible: {', '.join(compat)})",
                group="Container", category="structure", protected=True, removable=False, location="/ftyp")
        for box in mp4.top:
            path = mp4.top_path(box)
            if box.type == b"uuid":
                if box.uuid == iso.XMP_UUID and box.raw is not None:
                    carriers.append((box, box.raw))
                else:
                    label = iso.KNOWN_UUIDS.get(box.uuid, "Unknown UUID box")
                    prov = box.uuid == iso.C2PA_UUID
                    add(f"box:{path}", "box", box, name=f"uuid:{box.uuid.hex()}",
                        value=f"{label}, {box.payload_size} bytes" +
                              (f": {iso.printable_preview(box.raw or b'')}" if box.raw else ""),
                        group="Container", category="provenance" if prov else "proprietary", removable=True,
                        location=path, datatype="binary",
                        note="Removing or editing invalidates the Content Credentials signature" if prov else "")
            elif box.type in (b"free", b"skip"):
                self._free_field(add, box, path)
            elif box.type == b"meta":
                self._meta_fields(add, box, path, carriers)
            elif box.type == b"udta":
                self._udta_fields(add, box, path, carriers)
        moov = mp4.moov
        if moov is not None:
            self._moov_fields(mp4, moov, add, carriers)
            self._track_fields(mp4, moov, add)
            orphans = iso.unreferenced_ranges(mp4)
            total = sum(e - s for s, e in orphans or [])
            if total:
                with open(mp4.path, "rb") as f:
                    blank = True
                    for s, e in orphans[:64]:
                        f.seek(s)
                        blank = blank and not any(f.read(min(e - s, 65536)))
                first = next(b for b in mp4.top if b.type == b"mdat")
                add("box:/mdat#unreferenced", "orphan", first, name="mdat:Unreferenced data",
                    value=f"{total} bytes in {len(orphans)} place(s) that no track refers to"
                          + (" (zero-filled, as left behind by a removed track)" if blank else ""),
                    group="Tracks", category="padding", sensitivity="low", removable=True, stream_level=True,
                    location="/mdat", offset=orphans[0][0], size=total, datatype="binary",
                    note="Bytes between the samples of the tracks: alignment padding, or remains of tracks and edits "
                         "that were removed from the index. Removing cuts them out and recalculates every offset. "
                         "Advanced: only done on explicit request, because a few cameras keep private data here.")
        for i, (box, packet) in enumerate(carriers):
            refs[f"{carrier_key(i)}-carrier"] = ("xmp", box, None)
        return fields, refs, carriers

    def _free_field(self, add, box: Box, path: str) -> None:
        preview = iso.printable_preview(box.raw or b"")
        has_data = bool(box.raw and any(box.raw))
        add(f"box:{path}", "box", box, name=f"{box.name}:Padding",
            value=f"{box.payload_size} bytes, " + (f"contains data: {preview}" if has_data else "all zero"),
            group="Container", category="padding", sensitivity="low" if has_data else "none", removable=True,
            location=path, datatype="binary")

    def _moov_fields(self, mp4: Mp4File, moov: Box, add, carriers) -> None:
        for box in moov.walk():
            path = mp4.box_path(box)
            if box.type in (b"mvhd", b"tkhd", b"mdhd"):
                times = iso.get_times(box)
                if times:
                    for i, label in enumerate(("CreationTime", "ModificationTime")):
                        add(f"box:{path}#{'creation_time' if i == 0 else 'modification_time'}", f"time{i}", box,
                            name=f"{path[1:]}:{label}", value=iso.qt_time_to_iso(times[i]), group="QuickTime",
                            category="timestamp", removable=times[i] != 0, editable=True, location=path,
                            datatype="date", note="Stored as UTC seconds since 1904; 'remove' resets it to 0")
                if box.type == b"mdhd" and box.raw and len(box.raw) >= 24:
                    off = 20 if box.raw[0] == 0 else 32
                    if off + 2 <= len(box.raw):
                        code = struct.unpack_from(">H", box.raw, off)[0]
                        packed = code >= 0x400
                        lang = "".join(chr(((code >> s) & 0x1F) + 0x60) for s in (10, 5, 0)) if packed else str(code)
                        add(f"box:{path}#language", "lang", box, name=f"{path[1:]}:Language", value=lang,
                            group="QuickTime", category="technical", removable=False, editable=packed,
                            location=path, note="ISO 639-2 language code of the track (three letters)")
            elif box.type == b"hdlr":
                info = iso.hdlr_info(box)
                if info:
                    add(f"box:{path}#name", "hdlr", box, name=f"{path[1:]}:HandlerName", value=info["name"],
                        group="QuickTime", category="software", sensitivity="low",
                        removable=bool(info["name"]), editable=True, location=path,
                        note=f"Handler type '{info['subtype']}'"
                             + (f", manufacturer '{info['manufacturer']}'" if info["manufacturer"] else "")
                             + "; 'remove' clears the name string only")
            elif box.type == b"stsd":
                handler = ""
                trak = box
                while trak is not None and trak.type != b"trak":
                    trak = trak.parent
                if trak is not None:
                    handler = iso.track_handler(trak)
                for i, e in enumerate(iso.stsd_entries(box)):
                    desc = e["format"] + (f", {e['width']}x{e['height']}" if e.get("width") else "")
                    add(f"box:{path}#entry{i}", "info", box, name=f"{path[1:]}:SampleFormat", value=desc,
                        group="QuickTime", category="technical", protected=True, removable=False, location=path)
                    body = (box.raw or b"")[e["offset"] + 8:]
                    strings = []
                    if handler in ("vide", "soun") and len(body) >= 16:
                        vendor = body[12:16]
                        if vendor.strip(b"\x00 ") and all(32 <= c < 127 for c in vendor):
                            strings.append(("vendor", "VendorID", vendor.decode("latin-1")))
                    if handler == "vide" and e.get("compressor"):
                        strings.append(("compressor", "CompressorName", e["compressor"]))
                    for key, label, value in strings:
                        add(f"box:{path}#entry{i}.{key}", "stsd", box, (e["offset"], key),
                            name=f"{path[1:]}:{label}", value=value, group="QuickTime", category="software",
                            sensitivity="low", removable=True, editable=True, location=path,
                            note="Fixed-size informational field of the sample description; decoders ignore it. "
                                 "'Remove' zero-fills it; the box size never changes.")
            elif box.type == b"udta":
                self._udta_fields(add, box, path, carriers)
            elif box.type == b"meta" and (box.parent is None or box.parent.type != b"udta"):
                self._meta_fields(add, box, path, carriers)
            elif box.type == b"uuid" and box.parent is not None and box.parent.type != b"udta":
                label = iso.KNOWN_UUIDS.get(box.uuid, "Unknown UUID box")
                spherical = "Spherical" in label
                add(f"box:{path}", "box", box, name=f"uuid:{box.uuid.hex()}",
                    value=f"{label}, {box.payload_size} bytes: {iso.printable_preview(box.raw or b'')}",
                    group="Container", category="rendering" if spherical else "proprietary", removable=True,
                    rendering_critical=spherical, location=path, datatype="binary")
            elif box.type in (b"free", b"skip") and box.parent is not None and box.parent.type not in (b"udta", b"meta"):
                self._free_field(add, box, path)

    def _track_fields(self, mp4: Mp4File, moov: Box, add) -> None:
        """Removable non audio/video tracks and encoder information stored in the video bitstream."""
        for trak in moov.find_all(b"trak"):
            path = mp4.box_path(trak)
            handler = iso.track_handler(trak)
            stsd = trak.find(b"mdia", b"minf", b"stbl", b"stsd")
            formats = [e["format"] for e in iso.stsd_entries(stsd)] if stsd is not None else []
            fmt = formats[0] if formats else "?"
            if handler not in ("vide", "soun", "auxv", "pict", ""):
                ranges = iso.chunk_ranges(trak)
                frags = 0
                if mp4.fragmented:
                    try:
                        entry = iso.fragment_index(mp4).get(iso.track_id(trak)) or {}
                        ranges = ranges + entry.get("ranges", [])
                        frags = entry.get("count", 0)
                    except MalformedFile:
                        frags = -1
                nbytes = sum(s for _o, s in ranges)
                if fmt in TELEMETRY_FORMATS:
                    cat, what = "location", "timed metadata / telemetry (may contain GPS and sensor data)"
                elif fmt in DEVICE_FORMATS:
                    cat, what = "device", "camera real-time metadata"
                elif handler in CONTENT_HANDLERS or fmt in ("tx3g", "wvtt", "stpp", "c608", "c708", "tmcd", "text"):
                    cat, what = "technical", {"tmcd": "timecode track"}.get(handler, "text / subtitle / timecode track")
                else:
                    cat, what = "proprietary", "data track"
                add(f"box:{path}", "trak", trak, name=f"{path[1:]}:Track ({handler}/{fmt})",
                    value=f"{what}, {nbytes} bytes of sample data" + (f" in {frags} fragment(s)" if frags > 0 else ""),
                    group="Tracks", category=cat, removable=frags >= 0, location=path, datatype="binary",
                    note="Removing deletes the track from the movie" +
                         (" and from every movie fragment (traf, trex, sidx, tfra)" if frags > 0 else "") +
                         " and overwrites its sample data with zeros; video and audio streams are not touched."
                         if frags >= 0 else "The movie fragments of this file are damaged, so the track cannot be removed")
            if handler == "vide" and stsd is not None:
                codec, nlen = iso.nal_length_size(stsd)
                if codec:
                    self._sei_field(mp4, trak, path, codec, nlen, add)

    def _sei_field(self, mp4: Mp4File, trak: Box, path: str, codec: str, nlen: int, add) -> None:
        def scan(places: list[tuple[int, int]]) -> list[tuple[int, int, bytes, bytes]]:
            found = []
            for off, size in places:
                head = mp4.read_at(off, min(size, 262144))
                for rel, length, uuid in iso.find_user_data_sei(head, codec, nlen):
                    found.append((off + rel, length, uuid, head[rel:rel + length]))
            return found
        from app.containers.bitstream import KNOWN_UUIDS
        try:
            # candidates: the first sample, then every later sync sample and the first sample of every fragment
            first = [loc for _i, loc in sorted(iso.sample_locations(trak, [0]).items())]
            syncs = [s for s in iso.sync_samples(trak) if s != 0]
            later = [loc for _i, loc in sorted(iso.sample_locations(trak, syncs).items())]
            if mp4.fragmented:
                frag_firsts = (iso.fragment_index(mp4).get(iso.track_id(trak)) or {}).get("firsts", [])
                later += frag_firsts if first else frag_firsts[1:]
                first = first or frag_firsts[:1]
            occ = scan(first)
            if occ and later and scan(later[:1]):          # repeated headers: cover every candidate
                occ += scan(later)
        except (OSError, struct.error, IndexError, MalformedFile):
            return
        # encoder strings and camera records of known writers are handled for the whole stream by the bitstream
        # scanner ("bs:/..." fields); what is listed here is other user data
        occ = [o for o in occ if o[2] not in KNOWN_UUIDS]
        if not occ:
            return
        regions, texts = [], []
        for off, length, uuid, payload in occ:
            text = payload.rstrip(b"\x00")
            printable = bool(text) and all(32 <= c < 127 or c in (9, 10, 13) for c in text)
            regions.append((off, len(text) if printable else length, printable))
            texts.append(text.decode("latin-1") if printable else f"(binary user data, {length} bytes, UUID {uuid.hex()})")
        value = texts[0] + (f"   [{len(occ)} occurrences]" if len(occ) > 1 else "")
        add(f"box:{path}#sei", "sei", trak, regions, name=f"{path[1:]}:EncoderInfo (bitstream SEI)", value=value,
            group="Bitstream", category="software", sensitivity="low", removable=True,
            editable=all(r[2] for r in regions) and len(occ) == 1, stream_level=True,
            location=f"{path} first access unit", offset=occ[0][0], size=occ[0][1],
            datatype="text" if regions[0][2] else "binary",
            note="Stored inside the encoded video (user-data SEI message). Overwritten in place with spaces: no "
                 "size changes and the decoded picture is identical, but the encoded stream bytes change, so this "
                 "is only done on explicit request and verified by comparing decoded frames.")

    def _udta_fields(self, add, udta: Box, upath: str, carriers) -> None:
        for c in udta.children or []:
            same = [s for s in udta.children if s.type == c.type]
            idx = f"[{same.index(c) + 1}]" if len(same) > 1 else ""
            path = f"{upath}/{c.name}{idx}"
            if c.type == b"meta":
                self._meta_fields(add, c, path, carriers)
                continue
            if c.type == b"XMP_" and c.raw is not None:
                carriers.append((c, c.raw))
                continue
            if c.type in (b"free", b"skip"):
                self._free_field(add, c, path)
                continue
            if c.type == b"uuid":
                label = iso.KNOWN_UUIDS.get(c.uuid, "Unknown UUID box")
                add(f"box:{path}", "box", c, name=f"uuid:{c.uuid.hex()}",
                    value=f"{label}, {c.payload_size} bytes: {iso.printable_preview(c.raw or b'')}",
                    group="UserData", category="proprietary", removable=True, location=path, datatype="binary")
                continue
            tname = c.name
            if c.type == b"Xtra" and c.raw:
                try:
                    entries = iso.xtra_entries(c.raw)
                except (MalformedFile, struct.error):
                    entries = []
                seen: dict[str, int] = {}
                total = {e["name"]: sum(1 for x in entries if x["name"] == e["name"]) for e in entries}
                for e in entries:
                    n = seen.get(e["name"], 0)
                    seen[e["name"]] = n + 1
                    cat = classify.classify_name(e["name"].split("/")[-1])
                    add(f"box:{path}#{e['name']}" + (f"[{n + 1}]" if total[e["name"]] > 1 else ""), "xtra", c,
                        (e["name"], n),
                        name=f"Xtra:{e['name']}", value=e["value"], group="UserData", category=cat, removable=True,
                        editable=e["text"], location=path, datatype="text" if e["text"] else "binary",
                        note="Windows Media tag written by Windows Explorer and Microsoft applications")
                if entries:
                    continue
            friendly = ILST_NAMES.get(tname, tname)
            txt = iso.udta_text(c)
            if c.type == b"loci" and c.raw and iso.loci_info(c.raw):
                add(f"box:{path}", "udta", c, name="UserData:Location (loci)", value=iso.loci_info(c.raw),
                    group="UserData", category="location", removable=True, editable=False, location=path,
                    datatype="text", note="3GPP location information: place name and GPS coordinates")
                continue
            cat = "technical" if tname in TECH_UDTA else classify.classify_name(f"{friendly} {tname}")
            if cat == "other" and txt is None:
                cat = "proprietary"
            value = txt["text"] if txt else f"{c.payload_size} bytes: {iso.printable_preview(c.raw or b'')}"
            add(f"box:{path}", "udta", c, name=f"UserData:{friendly}" + (f" ({tname})" if friendly != tname else ""),
                value=value, group="UserData", category=cat, removable=True,
                editable=bool(txt and txt["style"] in ("qt", "3gp")), location=path,
                datatype="text" if txt else "binary",
                note=(f"Stored in {txt['records']} language versions (shown separated by ' / '). Editing replaces "
                      "all of them with the new text; removing deletes all of them.")
                if txt and txt.get("records", 1) > 1 else "")

    def _meta_fields(self, add, meta: Box, mpath: str, carriers) -> None:
        keys = iso.parse_keys(meta.find(b"keys"))
        for c in meta.children or []:
            if c.type == b"ilst":
                seen: dict[bytes, int] = {}
                for item in c.children or []:
                    n = seen.get(item.type, 0)
                    seen[item.type] = n + 1
                    path = f"{mpath}/ilst/{item.name}" + (f"[{n + 1}]" if n else "")
                    info = iso.ilst_item(item)
                    idx = int.from_bytes(item.type, "big")
                    if keys and 1 <= idx <= len(keys):
                        name, group = f"Keys:{keys[idx - 1]}", "Keys"
                        dup = sum(1 for k in keys[:idx - 1] if k == keys[idx - 1])
                        path = f"{mpath}/ilst/key:{keys[idx - 1]}" + (f"[{dup + 1}]" if dup else "")
                    elif item.type == b"----":
                        name, group = f"ItemList:{info.get('mean') or ''}:{info.get('name') or 'freeform'}", "ItemList"
                    else:
                        fr = ILST_NAMES.get(item.name, item.name)
                        name, group = f"ItemList:{fr}" + (f" ({item.name})" if fr != item.name else ""), "ItemList"
                    cat = classify.classify_name(name)
                    value = info["text"] if info["text"] is not None else f"(Binary data {info['binary']} bytes)"
                    add(f"box:{path}", "ilst", item, name=name, value=value, group=group, category=cat,
                        removable=True, editable=info["dtype"] in (1, 2), location=path,
                        datatype="text" if info["text"] is not None else "binary")
            elif c.type == b"XMP_" and c.raw is not None:
                carriers.append((c, c.raw))
            elif c.type in (b"xml ", b"ID32", b"uuid"):
                path = f"{mpath}/{c.name}"
                add(f"box:{path}", "box", c, name=f"Meta:{c.name.strip()}",
                    value=f"{c.payload_size} bytes: {iso.printable_preview(c.raw or b'')}", group="Meta",
                    category="proprietary", removable=True, location=path, datatype="binary")

    # ------------------------------------------------------------------- inspect
    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        mp4 = Mp4File(path)
        if not any(b.type in (b"ftyp", b"moov", b"mdat", b"moof") for b in mp4.top):
            raise MalformedFile("Not an MP4/QuickTime file: " + ("; ".join(mp4.warnings) or "no ftyp, moov or mdat box"))
        insp.warnings += mp4.warnings
        fields, _refs, carriers = self._index(mp4)
        insp.fields += fields
        for i, (box, packet) in enumerate(carriers):
            loc = mp4.box_path(box) if box.parent is not None else mp4.top_path(box)
            insp.fields += xmp_fields(packet, i, loc + (" (XMP uuid box)" if box.type == b"uuid" else ""),
                                      box.offset, box.size, insp)
        if any(b.type == b"uuid" and b.uuid == iso.C2PA_UUID for b in mp4.all_boxes()):
            insp.provenance.append("C2PA / Content Credentials manifest (uuid box). Any modification of this file "
                                   "invalidates its signature; removing the box removes the credentials.")
        insp.structure = [self._node(mp4, b) for b in mp4.top]
        insp.technical["container"] = {"fragmented": mp4.fragmented, "damaged": mp4.damaged,
                                       "top_level": [b.name for b in mp4.top[:64]]}

    def _node(self, mp4: Mp4File, box: Box, depth: int = 0) -> StructNode:
        detail = ""
        if box.type == b"uuid":
            detail = f"{box.uuid.hex()} - {iso.KNOWN_UUIDS.get(box.uuid, 'unknown')}"
        elif box.type == b"hdlr":
            info = iso.hdlr_info(box)
            if info:
                detail = f"{info['subtype']} \"{info['name']}\""
        elif box.type == b"stsd":
            detail = ", ".join(e["format"] for e in iso.stsd_entries(box))
        elif box.type == b"ftyp":
            detail = mp4.brands()[0]
        elif box.type in (b"stco", b"co64") and box.raw and len(box.raw) >= 8:
            detail = f"{struct.unpack_from('>I', box.raw, 4)[0]} chunk offsets"
        elif box.type == b"mdat":
            detail = "encoded media data (never re-encoded)"
        elif box.type in (b"mvhd", b"tkhd", b"mdhd"):
            t = iso.get_times(box)
            if t:
                detail = f"created {iso.qt_time_to_iso(t[0])}, modified {iso.qt_time_to_iso(t[1])}"
        elif box.children is None and box.raw and box.type[:1] == b"\xa9":
            txt = iso.udta_text(box)
            detail = txt["text"][:80] if txt else ""
        node = StructNode(label=box.name, offset=box.offset, size=box.size, detail=detail)
        if box.children is not None and depth < 32:
            node.children = [self._node(mp4, c, depth + 1) for c in box.children]
        return node

    # --------------------------------------------------------------------- apply
    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        mp4 = Mp4File(src)
        if mp4.damaged:
            raise UnsupportedOperation("Container is malformed; refusing to edit: " + "; ".join(mp4.warnings))
        _fields, refs, carriers = self._index(mp4)
        mp4.snapshot()
        removed_parents: list[Box] = []
        xtra_done: list[tuple[int, str, int]] = []
        key_metas: list[Box] = []
        moov = mp4.moov

        # ---- XMP carriers
        any_xmp_add = any(op.action == ADD and op.backend == "xmp" for op in ops)
        for i, (box, packet) in enumerate(carriers):
            new_packet, problems, changed = process_xmp(packet, ops, i)
            res.problems += problems
            if not changed:
                continue
            if new_packet is None:
                parent = box.parent
                mp4.remove(box)
                if parent is not None:
                    removed_parents.append(parent)
                res.notes.append("Removed XMP packet")
            elif box.parent is None:
                box.new_payload = new_packet
            else:
                box.raw = new_packet
        if not carriers and any_xmp_add:
            new_packet, problems, changed = process_xmp(None, ops, 0)
            res.problems += problems
            if changed and new_packet:
                mp4.add_top(iso.make_box(b"uuid", new_packet, uuid=iso.XMP_UUID))
                res.notes.append("Created a new XMP uuid box (no toolkit signature written)")

        # ---- box-backed fields
        track_ops = []
        for op in ops:
            if op.action == ADD:
                if op.backend == "box":
                    self._add_item(mp4, op, res)
                continue
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("box:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            kind, box, extra = ref
            try:
                if kind == "info":
                    res.problems.append(f"{op.field_id} is structural and cannot be modified")
                elif kind in ("time0", "time1"):
                    iso.set_time(box, int(kind[-1]), 0 if op.action == REMOVE else iso.iso_to_qt_time(op.value))
                elif kind == "hdlr":
                    iso.set_hdlr_name(box, "" if op.action == REMOVE else op.value)
                elif kind == "lang":
                    if op.action == EDIT:
                        iso.set_language(box, op.value)
                elif kind == "stsd":
                    iso.set_stsd_string(box, extra[0], extra[1], "" if op.action == REMOVE else op.value)
                elif kind == "xtra":
                    name, nth = extra
                    same = [e for e in iso.xtra_entries(box.raw) if e["name"] == name]
                    gone = sum(1 for b, n, i in xtra_done if b == id(box) and n == name and i < nth)
                    if nth - gone >= len(same):
                        raise UnsupportedOperation("Xtra entry is no longer present")
                    e = same[nth - gone]
                    new = b"" if op.action == REMOVE else iso.xtra_text_entry(name, op.value)
                    box.raw = box.raw[:e["start"]] + new + box.raw[e["end"]:]
                    if op.action == REMOVE:
                        xtra_done.append((id(box), name, nth))
                    if not box.raw:
                        parent = box.parent
                        mp4.remove(box)
                        if parent is not None:
                            removed_parents.append(parent)
                elif kind == "sei":
                    for off, length, _printable in extra:
                        if op.action == REMOVE:
                            data = bytes([iso.SEI_BLANK]) * length
                        else:
                            new = op.value.encode("latin-1", errors="replace")
                            if len(new) > length or any(c < 32 or c > 126 for c in new):
                                raise UnsupportedOperation(
                                    f"Bitstream text can only be replaced by printable ASCII of at most {length} "
                                    "characters (the encoded stream cannot change size)")
                            data = new.ljust(length, bytes([iso.SEI_BLANK]))
                        mp4.add_overlay(off, data)
                    res.extra["stream_altered"] = True
                    res.notes.append("Encoder information inside the video bitstream was overwritten in place "
                                     "(stream bytes changed, decoded frames verified identical)")
                elif kind == "trak":
                    if op.action == REMOVE:
                        track_ops.append(box)
                    else:
                        res.problems.append("Tracks can only be removed")
                elif kind == "orphan":
                    if op.action != REMOVE:
                        res.problems.append("Unreferenced data can only be removed")
                    else:
                        current = iso.unreferenced_ranges(mp4) or []
                        for s, e in current:
                            mp4.add_cut(s, e)
                        res.notes.append(f"Cut {sum(e - s for s, e in current)} bytes that no track refers to")
                elif op.action == REMOVE:
                    parent = box.parent
                    if kind == "ilst" and parent is not None and parent.parent is not None \
                            and parent.parent.find(b"keys") is not None:
                        key_metas.append(parent.parent)
                    mp4.remove(box)
                    if parent is not None:
                        removed_parents.append(parent)
                elif op.action == EDIT:
                    if kind == "ilst":
                        iso.set_ilst_item_text(box, op.value)
                    elif kind == "udta":
                        iso.set_udta_text(box, op.value)
                    else:
                        res.problems.append(f"{op.field_id} cannot be edited, only removed")
            except UnsupportedOperation as exc:
                res.problems.append(f"{op.field_id}: {exc}")
        if track_ops and moov is not None:
            self._remove_tracks(mp4, moov, track_ops, res, ctx.compact_tracks)
        for meta in key_metas:
            iso.compact_keys(meta)
        for parent in removed_parents:
            self._prune(mp4, parent)

        res.notes += mp4.write(dst, progress=lambda d, t: ctx.report("Writing container", d / t if t else None),
                               cancel=ctx.cancel)
        cuts = mp4.cut_ranges()
        # overlays inside a cut are gone with it; the others are followed to their new position
        old = [(s, e) for s, e in mp4.overlay_ranges() if mp4.last_delta_for(s) is not None]
        if old or cuts:
            new = [(s + mp4.last_delta_for(s), e + mp4.last_delta_for(s)) for s, e in old]
            ctx.scratch["mp4_exclude"] = {"before": sorted(old + cuts), "after": new}
            zero = [(s0 + mp4.last_delta_for(s0), e0 - s0) for s0, e0, data in mp4._overlays()
                    if data is None and mp4.last_delta_for(s0) is not None]
            if zero:
                ctx.scratch["mp4_wiped"] = zero
        if cuts:
            ctx.scratch["mp4_cut"] = {"bytes": sum(e - s for s, e in cuts),
                                      "media_before": sum(b.size - b.hdr for b in mp4.top if b.type == b"mdat")}
        relocated = any("relocated" in n for n in res.notes)
        res.strategy = STRAT_REBUILD if relocated else STRAT_NATIVE
        if relocated:
            res.notes.append("Structural change: box sizes/offsets updated; no stream was re-encoded or re-muxed")
        return res

    def _remove_tracks(self, mp4: Mp4File, moov: Box, traks: list[Box], res: ApplyResult,
                       compact: bool = True) -> None:
        doomed = {id(t) for t in traks}
        frag = {"wiped": {}, "kept": [], "trafs": 0}
        if mp4.fragmented:
            frag = iso.remove_fragment_tracks(mp4, {iso.track_id(t) for t in traks} - {None})
        keep_ranges: list[tuple[int, int]] = list(frag["kept"])
        unknown = False                 # a remaining track whose sample positions cannot be determined
        for t in moov.find_all(b"trak"):
            if id(t) not in doomed and iso.track_is_self_contained(t):
                try:
                    keep_ranges += iso.chunk_ranges(t)
                except MalformedFile:
                    unknown = True
        keep_ranges.sort()
        starts = [r[0] for r in keep_ranges]
        for trak in traks:
            tid = iso.track_id(trak)
            external = not iso.track_is_self_contained(trak)
            try:
                ranges = ([] if external else iso.chunk_ranges(trak)) + frag["wiped"].get(tid, [])
            except MalformedFile:
                ranges, unknown = [], True
            shared = unknown            # without exact positions nothing is cut or overwritten
            for off, size in ranges:
                i = bisect.bisect_right(starts, off) - 1
                if (i >= 0 and keep_ranges[i][0] + keep_ranges[i][1] > off) or \
                        (i + 1 < len(keep_ranges) and keep_ranges[i + 1][0] < off + size):
                    shared = True
                    break
            moov.children = [c for c in moov.children if c is not trak]
            if tid is not None:
                iso.remove_track_references(moov, tid)
                res.extra.setdefault("removed_track_ids", []).append(tid)
            if shared:
                res.problems.append(f"Track {tid}: its sample data " + (
                    "could not be told apart from the data of the other tracks" if unknown else
                    "is shared with another track") + ", so the track was removed from the index but its bytes were "
                    "left in place")
            elif external:
                res.notes.append(f"Removed track {tid}; its samples are stored in another file, which is not touched")
            elif compact:
                for off, size in ranges:
                    mp4.add_cut(off, off + size)
                res.notes.append(f"Removed track {tid} and cut {sum(s for _o, s in ranges)} bytes of its sample data "
                                 "out of the file")
            else:
                for off, size in ranges:
                    mp4.add_overlay(off, None, size)
                res.notes.append(f"Removed track {tid} and overwrote {sum(s for _o, s in ranges)} bytes of its "
                                 "sample data with zeros")
        if frag["trafs"]:
            res.notes.append(f"Removed {frag['trafs']} track fragment(s) together with the matching trex / sidx / "
                             "tfra entries; the remaining fragments were re-indexed")

    @staticmethod
    def _prune(mp4: Mp4File, box: Optional[Box]) -> None:
        """Drop metadata containers that became empty (ilst -> meta -> udta)."""
        while box is not None and box.children is not None:
            if box.parent is not None and not any(c is box for c in box.parent.children):
                return          # already detached
            if box.type == b"ilst" and not box.children:
                pass
            elif box.type == b"meta" and not any(c.type not in (b"hdlr", b"keys", b"free", b"skip") for c in box.children):
                pass
            elif box.type == b"udta" and not box.children:
                pass
            else:
                return
            if box.parent is None and box not in mp4.top:
                return
            parent = box.parent
            mp4.remove(box)
            box = parent

    def _add_item(self, mp4: Mp4File, op: Operation, res: ApplyResult) -> None:
        kind, _, name = op.name.partition(":")
        moov = mp4.moov
        if moov is None:
            res.problems.append(f"Cannot add '{op.name}' to this container")
            return
        udta = moov.find(b"udta")

        def ensure_udta() -> Box:
            nonlocal udta
            if udta is None:
                udta = iso.make_box(b"udta", children=[])
                udta.parent = moov
                moov.children.append(udta)
            return udta

        if kind == "UserData":
            code = ADD_QT.get(name, name if len(name.encode("latin-1", "replace")) == 4 else None)
            if code is None:
                res.problems.append(f"Unknown QuickTime user-data item '{name}'")
                return
            typ = code.encode("latin-1")
            existing = ensure_udta().find(typ)
            if existing is not None and iso.udta_text(existing):
                iso.set_udta_text(existing, op.value)
            else:
                item = iso.make_qt_text(typ, op.value)
                item.parent = udta
                udta.children.append(item)
            return
        if kind == "Keys":
            meta = next((m for m in (moov.find(b"meta"), udta.find(b"meta") if udta else None)
                         if m is not None and m.find(b"keys") is not None), None)
            if meta is None:
                if moov.find(b"meta") is not None:
                    res.problems.append("The movie-level metadata box is not key-based; add an ItemList or XMP field")
                    return
                hdlr = iso.make_box(b"hdlr", b"\x00" * 8 + b"mdta" + b"\x00" * 13)
                keys = iso.make_box(b"keys", b"\x00" * 8)
                ilst = iso.make_box(b"ilst", children=[])
                qt = mp4.brands()[0].strip() == "qt"
                meta = iso.make_box(b"meta", children=[hdlr, keys, ilst], prefix=b"" if qt else b"\x00\x00\x00\x00")
                meta.parent = moov
                moov.children.append(meta)
            iso.add_key_item(meta, name, op.value)
            return
        code = ADD_ITEMS.get(name)
        if code is None:
            res.problems.append(f"Cannot add '{op.name}' to this container")
            return
        typ = code.encode("latin-1")
        meta = ensure_udta().find(b"meta")
        if meta is None:
            hdlr = iso.make_box(b"hdlr", b"\x00" * 8 + b"mdir" + b"appl" + b"\x00" * 9)
            ilst = iso.make_box(b"ilst", children=[])
            meta = iso.make_box(b"meta", children=[hdlr, ilst], prefix=b"\x00\x00\x00\x00")
            meta.parent = udta
            udta.children.append(meta)
        if meta.find(b"keys") is not None:
            res.problems.append("This file uses key-based QuickTime metadata; use a 'Keys:' field instead")
            return
        ilst = meta.find(b"ilst")
        if ilst is None:
            ilst = iso.make_box(b"ilst", children=[])
            ilst.parent = meta
            meta.children.append(ilst)
        existing = ilst.find(typ)
        if existing is not None:
            iso.set_ilst_item_text(existing, op.value)
            return
        item = iso.make_ilst_text_item(typ, op.value)
        item.parent = ilst
        ilst.children.append(item)

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        mp4 = Mp4File(path)
        h = mp4.mdat_sha256(cancel=ctx.cancel, exclude=ctx.scratch.get("mp4_exclude", {}).get(role))
        return {"mdat": h} if h else {}

    def bitstream_view(self, path: str):
        mp4 = Mp4File(path)
        moov = mp4.moov
        if mp4.damaged or moov is None:
            return None
        formats = set()
        for trak in moov.find_all(b"trak"):
            stsd = trak.find(b"mdia", b"minf", b"stbl", b"stsd")
            formats |= {e["format"] for e in iso.stsd_entries(stsd)} if stsd is not None else set()
        kinds = set()
        if formats & {"avc1", "avc2", "avc3", "avc4", "encv"}:
            kinds |= {"x264", "mdpm"}
        if formats & {"hvc1", "hev1", "dvh1", "dvhe"}:
            kinds |= {"x265"}
        ranges = [(b.offset + b.hdr, b.offset + b.size) for b in mp4.top if b.type == b"mdat"]
        return BitstreamView(ranges, None, False, kinds) if ranges and kinds else None

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return [(b.offset + b.hdr, b.offset + b.size) for b in Mp4File(path).top if b.type == b"mdat"]

    def addable_fields(self):
        return (list(XMP_ADDABLE)
                + [("box", f"ItemList:{k}", f"{k} (iTunes-style item {v})") for k, v in ADD_ITEMS.items()]
                + [("box", f"UserData:{k}", f"{k} (QuickTime user-data text {v})") for k, v in ADD_QT.items()]
                + [("box", f"Keys:{k}", f"{k} (QuickTime key)") for k in ADD_KEYS])
