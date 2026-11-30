"""Native AVI and ASF / WMV / WMA adapters (no remux: media data is copied byte for byte)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.containers import riffasf as R
from app.containers.isobmff import printable_preview
from app.containers.riffasf import AsfAttr, AsfFile, AviFile, RChunk
from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, STRAT_NATIVE, STRAT_REBUILD, ApplyResult, Context, Inspection,
                             MetaField, Operation, StructNode, UnsupportedOperation)
from app.formats.base import Adapter, BitstreamView, XMP_ADDABLE, process_xmp, xmp_fields
from app.inspectors import exiftool

INFO_NAMES = {
    "INAM": "Title", "IART": "Artist", "ICMT": "Comment", "ICOP": "Copyright", "ICRD": "DateCreated",
    "ISFT": "Software", "IGNR": "Genre", "ISBJ": "Subject", "IKEY": "Keywords", "ITCH": "Technician",
    "IENG": "Engineer", "ISRC": "Source", "IPRD": "Product", "IMED": "Medium", "ISRF": "SourceForm",
    "IARL": "ArchivalLocation", "ICMS": "Commissioned", "ILNG": "Language", "IDIT": "DateTimeOriginal",
    "ISMP": "TimeCode", "strn": "StreamName", "tc_O": "TimecodeOriginal", "tc_A": "TimecodeAlternate",
    "rn_O": "ReelNameOriginal", "rn_A": "ReelNameAlternate", "IWRI": "WrittenBy", "IPRO": "ProducedBy",
    "ISTD": "ProductionStudio", "ICNT": "Country", "IDPI": "DotsPerInch",
}
INFO_ADD = {"Title": "INAM", "Artist": "IART", "Comment": "ICMT", "Copyright": "ICOP", "DateCreated": "ICRD",
            "Software": "ISFT", "Genre": "IGNR", "Subject": "ISBJ", "Keywords": "IKEY", "Source": "ISRC"}
STRUCT_CHUNKS = {b"avih", b"strh", b"strf", b"strd", b"vprp", b"dmlh", b"indx", b"idx1", b"segm"}
HDRL_STRUCT = {b"avih", b"strh", b"strf", b"vprp", b"dmlh", b"indx", b"segm", b"strn", b"IDIT", b"JUNK"}


def _text_cat(fcc: str) -> str:
    name = INFO_NAMES.get(fcc, fcc)
    if fcc in ("tc_O", "tc_A", "ISMP", "ILNG", "IDPI"):
        return "technical"
    if fcc in ("rn_O", "rn_A"):
        return "path"
    return classify.classify_name(name)


class AviAdapter(Adapter):
    name = "AVI (native RIFF)"
    kind = "video"
    extensions = (".avi",)
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "media data hash + stream hash"}

    def _index(self, avi: AviFile):
        fields: list[MetaField] = []
        refs: dict[str, tuple] = {}
        carriers: list[RChunk] = []

        def add(fid, ref, name, value, category, **kw):
            kw.setdefault("sensitivity", classify.sensitivity_for(category))
            fields.append(MetaField(id=fid, name=name, value=value, group=kw.pop("group", "RIFF"), category=category,
                                    backend="avi", **kw))
            refs[fid] = ref

        def text_fields(parent: RChunk, base: str, label: str) -> None:
            seen: dict[bytes, int] = {}
            for c in parent.children or []:
                if c.children is not None or c.id == b"JUNK":
                    continue
                n = seen.get(c.id, 0)
                seen[c.id] = n + 1
                fcc = c.id.decode("latin-1")
                add(f"{base}/{fcc}" + (f"[{n + 1}]" if n else ""), ("text", parent, c),
                    f"{label}:{INFO_NAMES.get(fcc, fcc)} ({fcc})", R.riff_text(c.data or b""), _text_cat(fcc),
                    removable=True, editable=True, location=f"LIST {label}", offset=c.offset, size=c.size)

        def junk(c: RChunk, fid: str, parent) -> None:
            data = c.data or b""
            has = any(data)
            add(fid, ("chunk", parent, c), "JUNK:Padding",
                f"{len(data)} bytes, " + (f"contains data: {printable_preview(data, 80)}" if has else "all zero"),
                "padding", sensitivity="low" if has else "none", removable=True, location="RIFF", datatype="binary",
                offset=c.offset, size=c.size)

        seen_extra: dict[str, int] = {}

        def extra(c: RChunk, fid: str, parent, where: str) -> None:
            """A chunk of unknown purpose inside the header lists: shown with a preview, removable as a whole."""
            n = seen_extra.get(fid, 0)
            seen_extra[fid] = n + 1
            data = c.data or b""
            add(fid + (f"[{n + 1}]" if n else ""), ("chunk", parent, c), f"{where}:{c.name} chunk",
                f"{len(data)} bytes: {printable_preview(data, 80)}", "proprietary", removable=True, location=where,
                datatype="binary", offset=c.offset, size=c.size)

        hdrl = avi.hdrl
        if hdrl is not None:
            j = 0
            for c in hdrl.children:
                if c.id == b"IDIT":
                    add("avi:/hdrl/IDIT", ("text", hdrl, c), "hdrl:DateTimeOriginal (IDIT)", R.riff_text(c.data or b""),
                        "timestamp", removable=True, editable=True, location="LIST hdrl", datatype="date")
                elif c.id == b"JUNK":
                    j += 1
                    junk(c, f"avi:/hdrl/JUNK[{j}]", hdrl)
                elif c.children is None and c.id not in HDRL_STRUCT:
                    extra(c, f"avi:/hdrl/{c.name.strip()}", hdrl, "LIST hdrl")
            for n, strl in enumerate(hdrl.find_all(b"LIST", b"strl"), 1):
                sj = 0
                for c in strl.children or []:
                    if c.id == b"JUNK":
                        sj += 1
                        junk(c, f"avi:/hdrl/strl[{n}]/JUNK[{sj}]", strl)
                    elif c.id == b"strd":
                        data = c.data or b""
                        add(f"avi:/hdrl/strl[{n}]/strd", ("chunk", strl, c), f"Stream{n}:Stream header data (strd)",
                            f"{len(data)} bytes: {printable_preview(data, 80)}", "device", removable=True,
                            stream_level=True, location=f"LIST strl[{n}]", datatype="binary", offset=c.offset,
                            size=c.size,
                            note="Extra data for the codec or written by the camera (maker and EXIF-like records). "
                                 "A few codecs need it to decode, so it is only removed on explicit request and the "
                                 "decode check then confirms that the video still plays identically.")
                    elif c.children is None and c.id not in HDRL_STRUCT:
                        extra(c, f"avi:/hdrl/strl[{n}]/{c.name.strip()}", strl, f"LIST strl[{n}]")
                strh = strl.find(b"strh")
                if strh is not None and strh.data and len(strh.data) >= 8:
                    add(f"avi:/hdrl/strl[{n}]/strh", ("info",), f"Stream{n}:Codec",
                        strh.data[:4].decode("latin-1") + " / " + strh.data[4:8].decode("latin-1", "replace"),
                        "technical", protected=True, removable=False, location=f"LIST strl[{n}]")
                strn = strl.find(b"strn")
                if strn is not None:
                    add(f"avi:/hdrl/strl[{n}]/strn", ("text", strl, strn), f"Stream{n}:StreamName (strn)",
                        R.riff_text(strn.data or b""), "description", removable=True, editable=True,
                        location=f"LIST strl[{n}]")
        j = u = 0
        for c in avi.chunks:
            if c.copy or (c.id == b"LIST" and c.list_type == b"hdrl") or c.id in STRUCT_CHUNKS:
                continue
            if c.id == b"LIST" and c.list_type in (b"INFO", b"Tdat"):
                lt = c.list_type.decode("latin-1")
                text_fields(c, f"avi:/{lt}", lt)
            elif c.id == b"_PMX":
                carriers.append(c)
            elif c.id == b"JUNK":
                j += 1
                junk(c, f"avi:/JUNK[{j}]", None)
            elif c.id in (b"IDIT", b"ISMP"):
                fcc = c.id.decode("latin-1")
                add(f"avi:/{fcc}", ("text", None, c), f"RIFF:{INFO_NAMES[fcc]} ({fcc})", R.riff_text(c.data or b""),
                    _text_cat(fcc), removable=True, editable=True, location="RIFF")
            else:
                u += 1
                data = riff_bytes(c)
                add(f"avi:/chunk[{u}]", ("chunk", None, c), f"RIFF:{c.name} chunk",
                    f"{len(data)} bytes: {printable_preview(data, 80)}", "proprietary", removable=True,
                    location="RIFF", datatype="binary", offset=c.offset, size=c.size)
        return fields, refs, carriers

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        avi = AviFile(path)
        fields, _refs, carriers = self._index(avi)
        insp.fields += fields
        for i, c in enumerate(carriers):
            insp.fields += xmp_fields(c.data or b"", i, "RIFF '_PMX' chunk (Adobe XMP)", c.offset, c.size, insp)
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)

        def node(c: RChunk) -> StructNode:
            n = StructNode(f"LIST {c.name}" if c.id == b"LIST" else c.name, c.offset, c.size,
                           "encoded audio / video (never modified)" if c.copy else "")
            n.children = [node(k) for k in c.children or []]
            return n
        insp.structure = [StructNode("RIFF AVI", 0, avi.riff_end, "", [node(c) for c in avi.chunks])]
        for off, size in avi.extra:
            insp.structure.append(StructNode("RIFF AVIX / trailing data", off, size, "copied unchanged"))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        avi = AviFile(src)
        _fields, refs, carriers = self._index(avi)

        def drop(parent, chunk) -> None:
            if parent is None:
                avi.chunks = [c for c in avi.chunks if c is not chunk]
            else:
                parent.children = [c for c in parent.children if c is not chunk]
                if parent.list_type in (b"INFO", b"Tdat") and not parent.children:
                    avi.chunks = [c for c in avi.chunks if c is not parent]

        for op in ops:
            if op.action == ADD:
                if op.backend == "avi":
                    code = INFO_ADD.get(op.name.split(":")[-1], op.name.split(":")[-1])
                    if len(code.encode("latin-1", "replace")) != 4:
                        res.problems.append(f"'{op.name}' is not a RIFF INFO item")
                        continue
                    info = avi.find(b"LIST", b"INFO")
                    if info is None:
                        info = RChunk(b"LIST", b"INFO", children=[])
                        at = next((i + 1 for i, c in enumerate(avi.chunks) if c.list_type == b"hdrl"), 0)
                        avi.chunks.insert(at, info)
                    existing = info.find(code.encode("latin-1"))
                    data = op.value.encode("utf-8") + b"\x00"
                    if existing is not None:
                        existing.data = data
                    else:
                        info.children.append(RChunk(code.encode("latin-1"), data=data))
                continue
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("avi:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            if ref[0] == "info":
                res.problems.append(f"{op.field_id} is structural and cannot be modified")
            elif op.action == REMOVE:
                drop(ref[1], ref[2])
            elif ref[0] == "text":
                ref[2].data = op.value.encode("utf-8") + b"\x00"
            else:
                res.problems.append(f"{op.field_id} can only be removed")
        for i, c in enumerate(carriers):
            new_packet, problems, changed = process_xmp(c.data, ops, i)
            res.problems += problems
            if changed:
                if new_packet is None:
                    avi.chunks = [x for x in avi.chunks if x is not c]
                else:
                    c.data = new_packet
        if not carriers and any(op.action == ADD and op.backend == "xmp" for op in ops):
            new_packet, problems, changed = process_xmp(None, ops, 0)
            res.problems += problems
            if changed and new_packet:
                at = next((i for i, c in enumerate(avi.chunks) if c.copy), len(avi.chunks))
                avi.chunks.insert(at, RChunk(b"_PMX", data=new_packet))
                res.notes.append("Created an Adobe-style '_PMX' XMP chunk (no toolkit signature written)")
        res.notes += avi.write(dst, cancel=ctx.cancel)
        res.strategy = STRAT_REBUILD if any("relocated" in n for n in res.notes) else STRAT_NATIVE
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"avi_media_data": AviFile(path).media_sha256(ctx.cancel)}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return AviFile(path).media_ranges()

    def bitstream_view(self, path: str):
        from app.containers import bitstream as BS
        ranges = AviFile(path).media_ranges()
        return BitstreamView(ranges, None, BS.has_mpeg_video(path, ranges))

    def addable_fields(self):
        return list(XMP_ADDABLE) + [("avi", f"INFO:{k}", f"{k} (RIFF INFO {v})") for k, v in INFO_ADD.items()]


def riff_bytes(c: RChunk) -> bytes:
    return c.data if c.children is None else R.riff_serialize(c)[8:]


# ================================================================================ ASF
ASF_TECH = {"isvbr", "deviceconformancetemplate", "wm/wmadrcpeakreference", "wm/wmadrcaveragereference",
            "wm/wmadrcpeaktarget", "wm/wmadrcaveragetarget", "wm/streamtypeinfo", "wm/mediaclassprimaryid",
            "wm/mediaclasssecondaryid", "wm/videoheight", "wm/videowidth", "wm/videoframerate"}
ASF_RENDER = {"aspectratiox", "aspectratioy", "wm/videoclosedcaptioning"}


def _ft_text(ft: int) -> str:
    if ft == 0:
        return "0 (not set)"
    try:
        return (datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ft // 10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OverflowError:
        return str(ft)


def _ft_value(text: str) -> int:
    t = text.strip()
    if t in ("", "0", "0 (not set)"):
        return 0
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        raise UnsupportedOperation(f"'{text}' is not a valid ISO-8601 date/time") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int((dt - datetime(1601, 1, 1, tzinfo=timezone.utc)).total_seconds() * 10_000_000)


class AsfAdapter(Adapter):
    name = "ASF / WMV / WMA (native header objects)"
    kind = "video"
    extensions = (".wmv", ".asf", ".wma")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "data object hash + stream hash"}
    LISTS = (("ext", "Extended", None), ("meta", "Metadata", R.G_METADATA), ("lib", "MetadataLibrary", R.G_METADATA_LIB))

    def _attrs(self, asf: AsfFile, key: str) -> list[AsfAttr]:
        guid = next(g for k, _l, g in self.LISTS if k == key)
        return asf.extended() if guid is None else asf.metadata(guid)

    def _index(self, asf: AsfFile):
        fields: list[MetaField] = []
        refs: dict[str, tuple] = {}

        def add(fid, ref, name, value, category, **kw):
            kw.setdefault("sensitivity", classify.sensitivity_for(category))
            fields.append(MetaField(id=fid, name=name, value=value, group="ASF", category=category, backend="asf", **kw))
            refs[fid] = ref

        for name, value in asf.content_description().items():
            if value:
                cat = classify.classify_name(name)
                add(f"asf:cd:{name}", ("cd", name), f"ContentDescription:{name}", value, cat, removable=True,
                    editable=True, location="Header / Content Description")
        for key, label, _guid in self.LISTS:
            seen: dict[str, int] = {}
            for i, a in enumerate(self._attrs(asf, key)):
                ident = f"{a.stream}:{a.name}".replace("/", "|") if key != "ext" else a.name.replace("/", "|")
                n = seen.get(ident, 0)
                seen[ident] = n + 1
                low = a.name.lower()
                render = low in ASF_RENDER
                cat = "rendering" if render else "technical" if low in ASF_TECH else classify.classify_name(a.name)
                add(f"asf:{key}:{ident}" + (f"#{n}" if n else ""), ("attr", key, i),
                    f"{label}:{a.name}" + (f" (stream {a.stream})" if a.stream else ""), a.text(), cat,
                    removable=True, editable=a.type in (0, 2, 3, 4, 5), rendering_critical=render,
                    location=f"Header / {label}", datatype="text" if a.type == 0 else "integer" if a.type in (2, 3, 4, 5) else "binary")
        for n, c in enumerate(asf.codecs(), 1):
            for part, label in (("name", "CodecName"), ("desc", "CodecDescription")):
                if c[part]:
                    add(f"asf:codec:{n}:{part}", ("codec", n - 1, part), f"CodecList{n}:{label}", c[part], "software",
                        sensitivity="low", removable=True, editable=True, location="Header / Codec List",
                        note="Informational text; decoders use the stream properties, not this list")
        fp = asf.file_props()
        if fp is not None:
            add("asf:file:creation", ("creation",), "FileProperties:CreationDate", _ft_text(fp["creation"]), "timestamp",
                removable=fp["creation"] != 0, editable=True, location="Header / File Properties", datatype="date")
            add("asf:file:id", ("file_id",), "FileProperties:FileID", fp["file_id"].hex() if any(fp["file_id"]) else "", "identifier",
                removable=any(fp["file_id"]), editable=True, location="Header / File Properties + Data Object",
                note="Unique file GUID; it is stored twice and both copies are updated together")
        pads = [o for o in asf.objects if o.guid == R.G_PADDING] + [o for o in asf.ext_children() if o.guid == R.G_PADDING]
        for n, o in enumerate(pads, 1):
            add(f"asf:padding[{n}]", ("padding", o), "Padding", f"{len(o.data)} bytes of padding", "padding",
                sensitivity="none", removable=True, location="Header", datatype="binary")
        return fields, refs

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        asf = AsfFile(path)
        fields, _ = self._index(asf)
        insp.fields += fields
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        if asf.find(R.G_CONTENT_ENC) is not None:
            insp.warnings.append("This file is DRM-protected (Content Encryption object); its media cannot be verified by decoding")
        kids = []
        for o in asf.objects:
            n = StructNode(R.ASF_NAMES.get(o.guid, "Object " + o.guid.hex()[:8]), o.offset, 24 + len(o.data))
            n.children = [StructNode(R.ASF_NAMES.get(c.guid, "Object " + c.guid.hex()[:8]), c.offset, 24 + len(c.data))
                          for c in o.children or []]
            kids.append(n)
        insp.structure = [StructNode("Header Object", 0, asf.header_size, f"{len(asf.objects)} objects", kids),
                          StructNode("Data Object + indexes", asf.data_offset, asf.size - asf.data_offset,
                                     "encoded packets (never modified)")]

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        asf = AsfFile(src)
        _fields, refs = self._index(asf)
        cd = asf.content_description()
        lists = {key: self._attrs(asf, key) for key, _l, _g in self.LISTS}
        drop: dict[str, set[int]] = {key: set() for key in lists}
        codecs = asf.codecs()
        cd_changed = codecs_changed = False
        touched: set[str] = set()
        for op in ops:
            if op.action == ADD:
                if op.backend == "asf":
                    name = op.name.split(":", 1)[-1]
                    if name in R.CD_FIELDS:
                        cd[name], cd_changed = op.value, True
                    else:
                        existing = next((a for a in lists["ext"] if a.name == name), None)
                        if existing is not None:
                            existing.type, existing.value = 0, R.utf16z(op.value)
                        else:
                            lists["ext"].append(AsfAttr(name, 0, R.utf16z(op.value)))
                        touched.add("ext")
                continue
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("asf:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            try:
                if ref[0] == "cd":
                    cd[ref[1]], cd_changed = ("" if op.action == REMOVE else op.value), True
                elif ref[0] == "attr":
                    _k, key, i = ref
                    touched.add(key)
                    if op.action == REMOVE:
                        drop[key].add(i)
                    else:
                        a = lists[key][i]
                        if a.type == 0:
                            a.value = R.utf16z(op.value)
                        else:
                            try:
                                a.value = int(op.value).to_bytes(len(a.value) or 4, "little")
                            except (ValueError, OverflowError):
                                raise UnsupportedOperation("This attribute needs a whole number") from None
                elif ref[0] == "codec":
                    codecs[ref[1]][ref[2]] = "" if op.action == REMOVE else op.value
                    codecs_changed = True
                elif ref[0] == "creation":
                    asf.set_creation(0 if op.action == REMOVE else _ft_value(op.value))
                elif ref[0] == "file_id":
                    try:
                        guid = bytes(16) if op.action == REMOVE else bytes.fromhex(op.value.strip().replace("-", ""))
                    except ValueError:
                        raise UnsupportedOperation("File ID must be 32 hexadecimal digits") from None
                    if len(guid) != 16:
                        raise UnsupportedOperation("File ID must be 32 hexadecimal digits")
                    asf.set_file_id(guid)
                elif ref[0] == "padding" and op.action == REMOVE:
                    asf.objects = [o for o in asf.objects if o is not ref[1]]
                    he = asf.find(R.G_HEADER_EXT)
                    if he is not None and he.children is not None:
                        he.children = [o for o in he.children if o is not ref[1]]
            except UnsupportedOperation as exc:
                res.problems.append(f"{op.field_id}: {exc}")
        if cd_changed:
            asf.set_content_description(cd)
        for key, _label, guid in self.LISTS:
            if key in touched:
                kept = [a for i, a in enumerate(lists[key]) if i not in drop[key]]
                asf.set_extended(kept) if guid is None else asf.set_metadata(guid, kept)
        if codecs_changed:
            asf.set_codecs(codecs)
        res.notes += asf.write(dst, cancel=ctx.cancel)
        res.strategy = STRAT_REBUILD if res.notes else STRAT_NATIVE
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"asf_data_and_index": AsfFile(path).media_sha256(ctx.cancel)}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return [AsfFile(path).media_range()]

    def addable_fields(self):
        return [("asf", f"ContentDescription:{k}", f"{k} (Content Description)") for k in R.CD_FIELDS] + \
               [("asf", f"Extended:{k}", f"{k} (Extended Content Description)") for k in
                ("WM/AlbumTitle", "WM/Genre", "WM/Year", "WM/Publisher", "WM/ToolName", "WM/SubTitle", "WM/Category")]
