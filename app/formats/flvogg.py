"""Native FLV and Ogg adapters (no remux: audio / video data is copied byte for byte)."""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone

from app.containers import flvogg as C
from app.containers.flvogg import FlvFile, OggFile
from app.core import classify
from app.core.models import (ADD, REMOVE, STRAT_NATIVE, STRAT_REBUILD, ApplyResult, Context, Inspection, MetaField,
                             Operation, StructNode, UnsupportedOperation)
from app.formats.base import Adapter, BitstreamView, XMP_ADDABLE, process_xmp, xmp_fields
from app.inspectors import exiftool

FLV_TEXT_LIMIT = 1023       # FFmpeg's FLV demuxer reads onMetaData strings into a 1024-byte buffer
FLV_CATEGORY = {"encoder": "software", "metadatacreator": "software", "creationdate": "timestamp",
                "metadatadate": "timestamp", "creator": "identity", "publisher": "identity"}


def _flv_text(v) -> tuple[str, str]:
    """(display text, datatype) of an AMF value."""
    if isinstance(v, bool):
        return ("true" if v else "false"), "boolean"
    if isinstance(v, C.AmfDate):
        try:
            return datetime.fromtimestamp(float(v) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "date"
        except (OverflowError, OSError, ValueError):
            return str(float(v)), "real"
    if isinstance(v, float):
        return (str(int(v)) if v == int(v) and abs(v) < 1e15 else repr(v)), "real"
    if isinstance(v, str):
        return v, "text"
    if v is None or v is C.UNDEFINED:
        return "", "text"
    try:
        return json.dumps(v, default=str)[:300], "binary"
    except (TypeError, ValueError):
        return f"({type(v).__name__})", "binary"


class FlvAdapter(Adapter):
    name = "FLV (native script-data editor)"
    kind = "video"
    extensions = (".flv",)
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "tag payload hash + stream hash"}

    def _index(self, flv: FlvFile):
        fields, refs = [], {}
        meta = flv.metadata
        if meta is not None:
            for key, value in meta.value.items():
                text, dtype = _flv_text(value)
                structural = key in C.FLV_STRUCTURAL
                if key in ("filesize", "lastkeyframelocation", "keyframes", "datasize"):
                    dtype = "layout"                    # follows the file layout; never a user choice
                    if key == "keyframes" and isinstance(value, dict):
                        text = f"(seek index, {len(value.get('times') or [])} keyframes)"
                cat = "technical" if structural else FLV_CATEGORY.get(key.lower(), classify.classify_name(key))
                fid = f"flv:/onMetaData/{key}"
                fields.append(MetaField(
                    id=fid, name=f"onMetaData:{key}", value=text, group="FLV", category=cat,
                    sensitivity="none" if structural else classify.sensitivity_for(cat), protected=structural,
                    removable=not structural, editable=not structural and dtype not in ("binary", "layout"),
                    backend="flv",
                    location="script data tag onMetaData", offset=meta.offset, size=meta.size, datatype=dtype,
                    note="Describes the streams; players rely on it" if structural else ""))
                refs[fid] = ("meta", key)
        n = 0
        for s in flv.scripts:
            if s is meta or s is flv.xmp_script():
                continue
            n += 1
            fid = f"flv:/script[{n}]"
            fields.append(MetaField(
                id=fid, name=f"ScriptData:{s.name}",
                value=f"{len(s.tail)} bytes that could not be decoded" if s.opaque else _flv_text(s.value)[0],
                group="FLV", category="proprietary",
                sensitivity="low", removable=True, backend="flv", location=f"script data tag @ {s.offset}",
                offset=s.offset, size=s.size, datatype="binary"))
            refs[fid] = ("script", s)
        return fields, refs

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        flv = FlvFile(path)
        fields, _ = self._index(flv)
        insp.fields += fields
        xs = flv.xmp_script()
        if xs is not None:
            insp.fields += xmp_fields(xs.value["liveXML"].encode("utf-8"), 0, "script data tag onXMPData", xs.offset,
                                      xs.size, insp)
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        if any(x.opaque for x in flv.scripts):
            insp.warnings.append("A script-data tag of this file could not be decoded (AMF3 or damaged data); it is "
                                 "listed as one block that can be kept or removed as a whole.")
        media = sum(e - s for s, e in flv.media_ranges)
        insp.structure = [StructNode("FLV header", 0, flv.body_start)] + \
            [StructNode(f"script data: {s.name}", s.offset, s.size) for s in flv.scripts] + \
            [StructNode(f"{len(flv.media_ranges)} audio / video tags", None, media, "never modified")]

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        flv = FlvFile(src)
        _fields, refs = self._index(flv)
        meta = flv.metadata
        removed = []
        for op in ops:
            if op.action == ADD:
                if op.backend == "flv":
                    key = op.name.split(":", 1)[-1]
                    if meta is None:
                        res.problems.append("This FLV has no onMetaData tag to add a field to")
                    elif key in C.FLV_STRUCTURAL:
                        res.problems.append(f"'{key}' is a structural field")
                    elif len(op.value.encode("utf-8")) > FLV_TEXT_LIMIT:
                        res.problems.append(f"{op.name}: FLV readers based on FFmpeg stop parsing the metadata tag at a "
                                            f"text value longer than {FLV_TEXT_LIMIT} bytes, so the value was not written")
                    else:
                        meta.value[key], meta.dirty = op.value, True
                continue
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("flv:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            if ref[0] == "script":
                if op.action == REMOVE:
                    removed.append(ref[1])
                else:
                    res.problems.append(f"{op.field_id} can only be removed")
                continue
            key = ref[1]
            if op.action == REMOVE:
                meta.value.pop(key, None)
            else:
                old = meta.value.get(key)
                try:
                    if isinstance(old, bool):
                        meta.value[key] = op.value.strip().lower() in ("true", "1", "yes")
                    elif isinstance(old, C.AmfDate):
                        dt = datetime.fromisoformat(op.value.strip().replace("Z", "+00:00"))
                        new = C.AmfDate((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp() * 1000)
                        new.tz = old.tz
                        meta.value[key] = new
                    elif isinstance(old, float):
                        meta.value[key] = float(op.value)
                    elif len(op.value.encode("utf-8")) > FLV_TEXT_LIMIT:
                        res.problems.append(f"{op.field_id}: FLV readers based on FFmpeg stop parsing the metadata tag at "
                                            f"a text value longer than {FLV_TEXT_LIMIT} bytes, so the value was not written")
                        continue
                    else:
                        meta.value[key] = op.value
                except ValueError:
                    res.problems.append(f"{op.field_id}: '{op.value}' is not valid for this field")
                    continue
            meta.dirty = True
        xs = flv.xmp_script()
        if xs is not None:
            new_packet, problems, changed = process_xmp(xs.value["liveXML"].encode("utf-8"), ops, 0)
            res.problems += problems
            if changed:
                if new_packet is None:
                    removed.append(xs)
                else:
                    xs.value["liveXML"], xs.dirty = new_packet.decode("utf-8", "replace"), True
        elif any(op.action == ADD and op.backend == "xmp" for op in ops):
            new_packet, problems, changed = process_xmp(None, ops, 0)
            res.problems += problems
            if changed and new_packet:
                flv.add_script("onXMPData", C.EcmaArray({"liveXML": new_packet.decode("utf-8", "replace")}))
                res.notes.append("Created an Adobe-style 'onXMPData' script tag (no toolkit signature written)")
        res.notes += flv.write(dst, removed, cancel=ctx.cancel)
        res.extra["metadata_stream_types"] = ["data"]       # FFmpeg lists unknown script tags as a data stream
        res.strategy = STRAT_REBUILD if res.notes else STRAT_NATIVE
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"flv_audio_video_tags": FlvFile(path).media_sha256(ctx.cancel)}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return FlvFile(path).media_ranges

    def bitstream_view(self, path: str):
        return BitstreamView(FlvFile(path).media_ranges)

    def addable_fields(self):
        return [("flv", f"onMetaData:{k}", f"{k} (FLV onMetaData)") for k in
                ("title", "artist", "comment", "description", "copyright", "creationdate", "encoder")] + list(XMP_ADDABLE)


# ================================================================================ Ogg
class OggAdapter(Adapter):
    name = "Ogg: Vorbis, Opus, Theora, FLAC, Speex (native comment headers)"
    kind = "video"
    extensions = (".ogg", ".ogv", ".oga", ".ogx", ".opus", ".spx")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "page body hash + stream hash"}

    def _index(self, ogg: OggFile):
        fields, refs = [], {}
        for n, st in enumerate(ogg.streams.values(), 1):
            fields.append(MetaField(id=f"ogg:/stream[{n}]/codec", name=f"Stream{n}:Codec", value=st.codec or "unknown",
                                    group="Ogg", category="technical", protected=True, removable=False, backend="ogg",
                                    location=f"logical stream {st.serial:#x}"))
            ordinal = 0
            for idx, btype, size in ogg.flac_blocks(st):
                if btype in (0, 3, 4):
                    continue                    # stream info, seek table, comments (listed below)
                ordinal += 1
                label = C.FLAC_BLOCKS.get(btype, f"block type {btype}")
                cat = "thumbnail" if btype == 6 else "technical" if btype == 5 else "other"
                fid = f"ogg:/stream[{n}]/flac_block[{ordinal}]"
                fields.append(MetaField(
                    id=fid, name=f"Stream{n}:FLAC {label}", value=f"({label} block, {size - 4} bytes)", group="Ogg",
                    category=cat, sensitivity=classify.sensitivity_for(cat), removable=True, backend="ogg",
                    location=f"FLAC metadata block in stream {st.serial:#x}", size=size, datatype="binary"))
                refs[fid] = ("block", st.serial, idx)
            vc = ogg.comment(st)
            if vc is None:
                continue
            loc = f"comment header of {st.codec} stream {st.serial:#x}"
            note = "" if st.clean else "Headers share pages with media data in this file; edits are refused"
            fid = f"ogg:/stream[{n}]/vendor"
            fields.append(MetaField(id=fid, name=f"Stream{n}:Vendor", value=vc.vendor, group="Ogg", category="software",
                                    sensitivity="low", removable=bool(vc.vendor), editable=True, backend="ogg",
                                    location=loc, note=note or "Encoder library identification; 'remove' empties it"))
            refs[fid] = ("vendor", st.serial, None)
            for k, (key, value) in enumerate(vc.items, 1):
                picture = key.upper() in ("METADATA_BLOCK_PICTURE", "COVERART")
                try:
                    text = f"(cover art, {len(base64.b64decode(value, validate=False))} bytes)" if picture \
                        else value.decode("utf-8")
                    binary = picture
                except (UnicodeDecodeError, ValueError):
                    text, binary = f"(Binary data {len(value)} bytes)", True
                cat = "thumbnail" if picture else {"ENCODER": "software", "ENCODED-BY": "software",
                                                    "ENCODED_BY": "software"}.get(key.upper(), classify.classify_name(key))
                if key.upper() in ("DURATION", "REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_TRACK_PEAK", "REPLAYGAIN_ALBUM_GAIN",
                                   "REPLAYGAIN_ALBUM_PEAK", "R128_TRACK_GAIN", "R128_ALBUM_GAIN"):
                    cat = "technical"
                fid = f"ogg:/stream[{n}]/comment[{k}]"
                fields.append(MetaField(id=fid, name=f"Stream{n}:{key}", value=text, group="Ogg", category=cat,
                                        sensitivity=classify.sensitivity_for(cat), removable=True, editable=not binary,
                                        backend="ogg", location=loc, datatype="binary" if binary else
                                        classify.guess_datatype(key, text), note=note))
                refs[fid] = ("comment", st.serial, k - 1)
        return fields, refs

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        ogg = OggFile(path, ctx.cancel)
        fields, _ = self._index(ogg)
        insp.fields += fields
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        insp.structure = [StructNode(f"logical stream {st.serial:#x} ({st.codec or 'unknown'})", st.header_pages[0].offset,
                                     sum(p.size for p in st.header_pages), f"{len(st.packets)} header packet(s)")
                          for st in ogg.streams.values()]
        media = sum(e - b for b, e in ogg.data_runs)
        insp.structure.append(StructNode(f"{ogg.pages} pages in total, audio / video data pages", None, media,
                                         "packets never modified"))
        if ogg.end < ogg.size:
            insp.structure.append(StructNode("trailing data", ogg.end, ogg.size - ogg.end, "copied unchanged"))
        for st in ogg.streams.values():
            if not st.clean and st.codec:
                insp.warnings.append(f"Ogg stream {st.serial:#x}: headers share pages with media data; "
                                     "its comments can be read but not rewritten")

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        ogg = OggFile(src, ctx.cancel)
        _fields, refs = self._index(ogg)
        comments = {st.serial: ogg.comment(st) for st in ogg.streams.values()}
        drop: dict[int, set[int]] = {}
        blocks: dict[int, set[int]] = {}
        touched: set[int] = set()
        for op in ops:
            if op.action == ADD:
                if op.backend == "ogg":
                    key = op.name.split(":", 1)[-1].strip().upper()
                    # "Comment:KEY" goes to the first stream, "Stream<n>:KEY" to a specific one
                    wanted = re.match(r"(?i)stream(\d+):", op.name)
                    serials = [s for s, vc in comments.items() if vc is not None]
                    if wanted:
                        order = list(ogg.streams)
                        n = int(wanted.group(1))
                        serials = [s for s in serials if 0 < n <= len(order) and s == order[n - 1]]
                    serial = serials[0] if serials else None
                    if not key or "=" in key or serial is None:
                        res.problems.append(f"Cannot add '{op.name}' to this Ogg file")
                        continue
                    vc = comments[serial]
                    idx = next((i for i, (k, _v) in enumerate(vc.items) if k.upper() == key), None)
                    if idx is None:
                        vc.items.append((key, op.value.encode("utf-8")))
                    else:
                        vc.items[idx] = (vc.items[idx][0], op.value.encode("utf-8"))
                    touched.add(serial)
                continue
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("ogg:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            kind, serial, idx = ref
            if kind == "block":
                if op.action == REMOVE:
                    blocks.setdefault(serial, set()).add(idx)
                else:
                    res.problems.append(f"{op.field_id} can only be removed")
                continue
            vc = comments[serial]
            touched.add(serial)
            if kind == "vendor":
                vc.vendor = "" if op.action == REMOVE else op.value
            elif op.action == REMOVE:
                drop.setdefault(serial, set()).add(idx)
            else:
                vc.items[idx] = (vc.items[idx][0], op.value.encode("utf-8"))
        for serial in touched:
            vc = comments[serial]
            vc.items = [it for i, it in enumerate(vc.items) if i not in drop.get(serial, set())]
            st = ogg.streams[serial]
            ogg.set_comment(st, vc)
            if st.codec == "theora" and len(st.packets[st.comment_index]) > 0xFFFF:
                raise UnsupportedOperation(
                    "A Theora comment header larger than 64 KB cannot be read by FFmpeg-based players (they store each "
                    "Theora header with a 16-bit length). Shorten the values or put them on the audio stream.")
        for serial, indexes in blocks.items():
            ogg.remove_packets(ogg.streams[serial], indexes)
        res.notes += ogg.write(dst, cancel=ctx.cancel)
        res.strategy = STRAT_REBUILD if res.notes else STRAT_NATIVE
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"ogg_data_pages": OggFile(path).media_sha256(ctx.cancel)}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return list(OggFile(path).data_runs)

    def addable_fields(self):
        return [("ogg", f"Comment:{k}", f"{k} (Vorbis comment)") for k in
                ("TITLE", "ARTIST", "ALBUM", "DATE", "COMMENT", "DESCRIPTION", "COPYRIGHT", "LICENSE", "ENCODER")]
