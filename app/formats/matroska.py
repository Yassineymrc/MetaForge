"""Native Matroska / WebM adapter (no remux: clusters are copied byte for byte)."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.containers import matroska as K
from app.containers.isobmff import printable_preview
from app.containers.matroska import El, MkvFile
from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, STRAT_NATIVE, STRAT_REBUILD, ApplyResult, Context, Inspection,
                             MetaField, Operation, StructNode, UnsupportedOperation)
from app.formats.base import Adapter, BitstreamView
from app.inspectors import exiftool

MKV_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
# id: (name, category, removable, kind)   kind: text | date | hex
INFO_FIELDS = {
    0x7BA9: ("Title", "description", True, "text"), 0x4D80: ("MuxingApp", "software", True, "text"),
    0x5741: ("WritingApp", "software", True, "text"), 0x4461: ("DateUTC", "timestamp", True, "date"),
    0x73A4: ("SegmentUID", "identifier", True, "hex"), 0x7384: ("SegmentFilename", "path", True, "text"),
    0x3C83AB: ("PrevFilename", "path", True, "text"), 0x3E83BB: ("NextFilename", "path", True, "text"),
    0x3CB923: ("PrevUID", "identifier", True, "hex"), 0x3EB923: ("NextUID", "identifier", True, "hex"),
    0x4444: ("SegmentFamily", "identifier", True, "hex"),
}
MANDATORY_INFO = {0x4D80, 0x5741}        # must exist: "remove" empties the string instead
TRACK_FIELDS = {0x536E: ("Name", "description", True), 0x258688: ("CodecName", "software", True),
                0x22B59C: ("Language", "technical", False), 0x22B59D: ("LanguageBCP47", "technical", False)}
TECH_TAGS = {"DURATION", "NUMBER_OF_FRAMES", "NUMBER_OF_BYTES", "BPS", "_STATISTICS_TAGS", "BPS-eng",
             "DURATION-eng", "NUMBER_OF_FRAMES-eng", "NUMBER_OF_BYTES-eng", "_STATISTICS_TAGS-eng"}
TAG_CATEGORY = {"ENCODER": "software", "ENCODED_BY": "software", "_STATISTICS_WRITING_APP": "software",
                "_STATISTICS_WRITING_APP-eng": "software", "_STATISTICS_WRITING_DATE_UTC": "timestamp",
                "_STATISTICS_WRITING_DATE_UTC-eng": "timestamp", "VENDOR_ID": "software", "HANDLER_NAME": "software"}
ID_TAGNAME, ID_TAGSTRING, ID_TAGBINARY, ID_TAGLANG = 0x45A3, 0x4487, 0x4485, 0x447A
ID_FILENAME, ID_FILEMIME, ID_FILEDATA, ID_FILEDESC = 0x466E, 0x4660, 0x465C, 0x467E
ID_EDITION, ID_CHAPATOM, ID_CHAPDISPLAY, ID_CHAPSTRING = 0x45B9, 0xB6, 0x80, 0x85


ID_EDITIONUID, ID_CHAPUID, ID_CHAPSTART, ID_CHAPLANG, ID_FILEUID = 0x45BC, 0x73C4, 0x91, 0x437C, 0x46AE


def _clock(ns: int) -> str:
    ms = ns // 1_000_000
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def _parse_clock(text: str) -> Optional[int]:
    """'01:02:03.500', '02:03' or '75.5' (seconds) -> nanoseconds."""
    try:
        parts = [float(p) for p in text.strip().split(":")]
    except ValueError:
        return None
    if not parts or len(parts) > 3 or any(p < 0 for p in parts):
        return None
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return int(round(seconds * 1000)) * 1_000_000


def _read_attachment(path: str) -> bytes:
    p = Path(path.strip().strip('"'))
    if not p.is_file():
        raise UnsupportedOperation(f"The file to attach was not found: {path}")
    return p.read_bytes()


def _date_text(el: El) -> str:
    try:
        ns = int.from_bytes(el.data, "big", signed=True)
        return (MKV_EPOCH + timedelta(microseconds=ns // 1000)).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, ValueError):
        return el.data.hex()


def _date_bytes(text: str) -> bytes:
    t = text.strip().replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        raise UnsupportedOperation(f"'{text}' is not a valid ISO-8601 date/time") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return int((dt - MKV_EPOCH).total_seconds() * 1_000_000_000).to_bytes(8, "big", signed=True)
    except OverflowError:
        raise UnsupportedOperation(f"'{text}' is outside the date range a Matroska file can store (1709 - 2293)") from None


class MatroskaAdapter(Adapter):
    name = "Matroska / WebM (native EBML)"
    kind = "video"
    extensions = (".mkv", ".webm", ".mka", ".mk3d", ".mks")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "cluster hash + stream hash"}

    # ------------------------------------------------------------------ indexing
    def _index(self, mkv: MkvFile) -> tuple[list[MetaField], dict[str, tuple]]:
        fields: list[MetaField] = []
        refs: dict[str, tuple] = {}

        def add(fid: str, ref: tuple, name: str, value: str, category: str, **kw) -> None:
            kw.setdefault("sensitivity", classify.sensitivity_for(category))
            fields.append(MetaField(id=fid, name=name, value=value, group=kw.pop("group", "Matroska"),
                                    category=category, backend="mkv", **kw))
            refs[fid] = ref

        add("mkv:/EBML", ("info",), "EBML:DocType", mkv.doctype, "structure", protected=True, removable=False,
            location="EBML header")
        info = mkv.first(K.ID_INFO)
        if info is not None:
            for c in info.children:
                spec = INFO_FIELDS.get(c.id)
                if spec is None:
                    continue
                name, cat, removable, kind = spec
                value = _date_text(c) if kind == "date" else c.data.hex() if kind == "hex" else c.text()
                add(f"mkv:/Info/{name}", ("info_el", info, c, kind), f"Info:{name}", value, cat,
                    removable=removable and bool(c.data), editable=True, location="Segment/Info",
                    datatype="date" if kind == "date" else "text",
                    note="Mandatory element: 'remove' empties it" if c.id in MANDATORY_INFO else "")
        tracks = mkv.first(K.ID_TRACKS)
        for n, te in enumerate(tracks.find_all(K.ID_TRACKENTRY) if tracks is not None else [], 1):
            codec = te.find(0x86)
            add(f"mkv:/Tracks/Track[{n}]/CodecID", ("info",), f"Track{n}:CodecID", codec.text() if codec else "",
                "technical", protected=True, removable=False, location=f"Segment/Tracks/TrackEntry[{n}]")
            for c in te.children:
                spec = TRACK_FIELDS.get(c.id)
                if spec:
                    name, cat, removable = spec
                    add(f"mkv:/Tracks/Track[{n}]/{name}", ("track_el", te, c), f"Track{n}:{name}", c.text(), cat,
                        removable=removable, editable=True, location=f"Segment/Tracks/TrackEntry[{n}]")
        for t_i, tags in enumerate(mkv.all(K.ID_TAGS), 1):
            tbase = "mkv:/Tags" + (f"#{t_i}" if t_i > 1 else "")
            for g, tag in enumerate(tags.find_all(K.ID_TAG), 1):
                targets = tag.find(K.ID_TARGETS)
                scope = ""
                if targets is not None and targets.children:
                    scope = " (" + ", ".join(f"{ {0x63C5: 'track', 0x63C4: 'chapter', 0x63C6: 'attachment', 0x63C9: 'edition', 0x68CA: 'level'}.get(c.id, 'target')} "
                                             f"{c.uint()}" for c in targets.children if c.id != 0x63CA) + ")"
                self._simple_tags(add, tags, tag, tag, f"{tbase}/Tag[{g}]", f"Tag{g}{scope}", "")
        chapters = mkv.first(K.ID_CHAPTERS)
        if chapters is not None:
            n = 0
            for ed in chapters.find_all(ID_EDITION):
                for atom in ed.find_all(ID_CHAPATOM):
                    n += 1
                    start = atom.find(ID_CHAPSTART)
                    add(f"mkv:/Chapters/Chapter[{n}]", ("chapter", chapters, ed, atom), f"Chapter{n}:Start",
                        _clock(start.uint() if start is not None else 0), "technical", removable=True,
                        location="Segment/Chapters", note="Removing this deletes the chapter mark and its titles")
                    for d_i, disp in enumerate(atom.find_all(ID_CHAPDISPLAY), 1):
                        s = disp.find(ID_CHAPSTRING)
                        if s is not None:
                            add(f"mkv:/Chapters/Chapter[{n}]/Title[{d_i}]", ("text_el", disp, s), f"Chapter{n}:Title",
                                s.text(), "technical", removable=False, editable=True, location="Segment/Chapters")
            add("mkv:/Chapters", ("level1", chapters), "Chapters (entire)", "chapter list", "technical",
                removable=True, location="Segment/Chapters", datatype="container",
                note="Chapters are navigation content; they are kept unless explicitly selected")
        att = mkv.first(K.ID_ATTACHMENTS)
        for n, af in enumerate(att.find_all(K.ID_ATTACHED) if att is not None else [], 1):
            fname = af.find(ID_FILENAME)
            mime = af.find(ID_FILEMIME)
            data = af.find(ID_FILEDATA)
            m = mime.text() if mime else ""
            font = "font" in m or (fname is not None and fname.text().lower().endswith((".ttf", ".otf", ".ttc")))
            cat = "rendering" if font else "thumbnail" if m.startswith("image/") else "proprietary"
            add(f"mkv:/Attachments/File[{n}]", ("attachment", att, af),
                f"Attachment{n}:{fname.text() if fname else 'file'}", f"{m}, {len(data.data) if data else 0} bytes", cat,
                removable=True, editable=True, rendering_critical=font, location="Segment/Attachments",
                datatype="binary", note=("Fonts are needed to render styled subtitles. " if font else "") +
                "To replace the attachment, edit this field and enter the path of the new file.")
            desc = af.find(ID_FILEDESC)
            if desc is not None:
                add(f"mkv:/Attachments/File[{n}]/Description", ("text_el", af, desc), f"Attachment{n}:Description",
                    desc.text(), "description", removable=True, editable=True, location="Segment/Attachments")
        for n, item in enumerate([i for i in mkv.level1 if i.id == K.ID_VOID], 1):
            add(f"mkv:/Void[{n}]", ("void", item), "Void:Padding", f"{item.size} bytes of padding", "padding",
                sensitivity="none", removable=True, location="Segment", datatype="binary",
                offset=mkv.seg_start + item.old_pos, size=item.size)
        return fields, refs

    def _simple_tags(self, add, tags: El, tag: El, parent: El, base: str, label: str, prefix: str) -> None:
        for n, st in enumerate(parent.find_all(K.ID_SIMPLETAG), 1):
            name_el, s, b = st.find(ID_TAGNAME), st.find(ID_TAGSTRING), st.find(ID_TAGBINARY)
            tname = name_el.text() if name_el else "?"
            full = f"{prefix}{tname}"
            if tname in TECH_TAGS:
                cat = "technical"
            else:
                cat = TAG_CATEGORY.get(tname.upper(), classify.classify_name(tname))
            value = s.text() if s is not None else f"(Binary data {len(b.data) if b else 0} bytes)"
            add(f"{base}/SimpleTag[{n}]", ("simpletag", tags, tag, parent, st), f"{label}:{full}", value, cat,
                removable=True, editable=s is not None, location="Segment/Tags", group="Tags",
                datatype=classify.guess_datatype(tname, value) if s is not None else "binary")
            if st.find(K.ID_SIMPLETAG) is not None:
                self._simple_tags(add, tags, tag, st, f"{base}/SimpleTag[{n}]", label, full + "/")

    # ------------------------------------------------------------------- inspect
    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        mkv = MkvFile(path, ctx.cancel)
        insp.warnings += mkv.warnings
        fields, _ = self._index(mkv)
        insp.fields += fields
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        clusters = [i for i in mkv.level1 if i.id == K.ID_CLUSTER]
        nodes, shown = [], False
        for i in mkv.level1:
            if i.id == K.ID_CLUSTER:
                if not shown:
                    nodes.append(StructNode(f"Cluster x {len(clusters)}", mkv.seg_start + i.old_pos,
                                            sum(c.size for c in clusters), "encoded audio / video (never modified)"))
                    shown = True
                continue
            nodes.append(StructNode(K.NAMES.get(i.id, f"0x{i.id:X}"), mkv.seg_start + i.old_pos, i.size))
        insp.structure = [StructNode("EBML header", 0, len(mkv.header), mkv.doctype),
                          StructNode("Segment", len(mkv.header), mkv.seg_end - len(mkv.header),
                                     "unknown size (live)" if mkv.seg_unknown else "", nodes)]
        insp.technical["container"] = {"doctype": mkv.doctype, "clusters": len(clusters)}

    # --------------------------------------------------------------------- apply
    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        mkv = MkvFile(src, ctx.cancel)
        _fields, refs = self._index(mkv)
        touched_tags: list[tuple[El, El]] = []
        for op in ops:
            if op.action == ADD:
                if op.backend == "mkv":
                    self._add(mkv, op, res)
                continue
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("mkv:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            kind = ref[0]
            try:
                if kind == "info":
                    res.problems.append(f"{op.field_id} is structural and cannot be modified")
                elif kind == "info_el":
                    _k, info, el, vkind = ref
                    if op.action == REMOVE:
                        if el.id in MANDATORY_INFO:
                            el.data = b""
                        else:
                            info.remove(el)
                    elif vkind == "date":
                        el.data = _date_bytes(op.value)
                    elif vkind == "hex":
                        try:
                            el.data = bytes.fromhex(op.value.strip())
                        except ValueError:
                            raise UnsupportedOperation("Value must be hexadecimal") from None
                    else:
                        el.data = op.value.encode("utf-8")
                elif kind in ("track_el", "text_el"):
                    _k, parent, el = ref
                    if op.action == REMOVE:
                        parent.remove(el)
                    else:
                        el.data = op.value.encode("utf-8")
                elif kind == "simpletag":
                    _k, tags, tag, parent, st = ref
                    if op.action == REMOVE:
                        parent.remove(st)
                        touched_tags.append((tags, tag))
                    else:
                        s = st.find(ID_TAGSTRING)
                        if s is None:
                            raise UnsupportedOperation("Binary tags can only be removed")
                        s.data = op.value.encode("utf-8")
                elif kind == "attachment":
                    _k, att, af = ref
                    if op.action == REMOVE:
                        att.remove(af)
                        if not att.find_all(K.ID_ATTACHED):
                            mkv.remove_level1(att)
                    else:
                        data = _read_attachment(op.value)
                        af.set_child(ID_FILEDATA, data)
                        res.notes.append(f"Attachment replaced with {len(data)} bytes read from the given file")
                elif kind == "chapter":
                    _k, chapters, edition, atom = ref
                    if op.action != REMOVE:
                        res.problems.append("A chapter mark can be removed; edit its title to rename it")
                    else:
                        edition.remove(atom)
                        if not edition.find_all(ID_CHAPATOM):
                            chapters.remove(edition)
                        if not chapters.find_all(ID_EDITION):
                            mkv.remove_level1(chapters)
                        res.extra["chapters_changed"] = True
                elif kind == "level1":
                    if op.action == REMOVE:
                        mkv.remove_level1(ref[1])
                        res.extra["chapters_changed"] = res.extra.get("chapters_changed") or ref[1].id == K.ID_CHAPTERS
                elif kind == "void":
                    if op.action == REMOVE:
                        mkv.level1 = [i for i in mkv.level1 if i is not ref[1]]
            except UnsupportedOperation as exc:
                res.problems.append(f"{op.field_id}: {exc}")
        for tags, tag in touched_tags:      # drop tag groups and the Tags element once they are empty
            if tag in tags.children and not tag.find_all(K.ID_SIMPLETAG):
                tags.remove(tag)
            if not tags.find_all(K.ID_TAG):
                mkv.remove_level1(tags)
        res.notes += mkv.write(dst, progress=lambda d, t: ctx.report("Writing container", d / t if t else None),
                               cancel=ctx.cancel)
        relocated = any("relocated" in n for n in res.notes)
        res.strategy = STRAT_REBUILD if relocated else STRAT_NATIVE
        return res

    def _add(self, mkv: MkvFile, op: Operation, res: ApplyResult) -> None:
        scope, _, name = op.name.partition(":")
        if scope == "Info" and name == "Title":
            info = mkv.first(K.ID_INFO)
            if info is None:
                res.problems.append("File has no Info element")
            else:
                info.set_child(0x7BA9, op.value.encode("utf-8"))
            return
        if scope == "Chapter":
            start = _parse_clock(name)
            if start is None:
                res.problems.append(f"'{name}' is not a chapter time (use HH:MM:SS.mmm or seconds)")
                return
            chapters = mkv.first(K.ID_CHAPTERS)
            if chapters is None:
                chapters = El(K.ID_CHAPTERS, children=[])
                mkv.add_level1(chapters)
            edition = chapters.find(ID_EDITION)
            if edition is None:
                edition = El(ID_EDITION, children=[El(ID_EDITIONUID, K.enc_uint(1))])
                chapters.children.append(edition)
            used = {a.find(ID_CHAPUID).uint() for e in chapters.find_all(ID_EDITION) for a in e.find_all(ID_CHAPATOM)
                    if a.find(ID_CHAPUID) is not None}
            uid = next(i for i in range(1, len(used) + 2) if i not in used)
            atom = El(ID_CHAPATOM, children=[
                El(ID_CHAPUID, K.enc_uint(uid)), El(ID_CHAPSTART, K.enc_uint(start)),
                El(ID_CHAPDISPLAY, children=[El(ID_CHAPSTRING, op.value.encode("utf-8")), El(ID_CHAPLANG, b"und")])])
            atoms = edition.find_all(ID_CHAPATOM)
            later = next((a for a in atoms if a.find(ID_CHAPSTART) is not None and a.find(ID_CHAPSTART).uint() > start), None)
            edition.children.insert(edition.children.index(later) if later is not None else len(edition.children), atom)
            res.extra["chapters_changed"] = True
            return
        if scope == "Attachment" and name:
            data = _read_attachment(op.value)
            att = mkv.first(K.ID_ATTACHMENTS)
            if att is None:
                att = El(K.ID_ATTACHMENTS, children=[])
                mkv.add_level1(att)
            used = {f.find(ID_FILEUID).uint() for f in att.find_all(K.ID_ATTACHED) if f.find(ID_FILEUID) is not None}
            uid = next(i for i in range(1, len(used) + 2) if i not in used)
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            att.children.append(El(K.ID_ATTACHED, children=[
                El(ID_FILENAME, name.encode("utf-8")), El(ID_FILEMIME, mime.encode("ascii")),
                El(ID_FILEDATA, data), El(ID_FILEUID, K.enc_uint(uid))]))
            res.notes.append(f"Attached '{name}' ({mime}, {len(data)} bytes)")
            return
        if scope != "Tag" or not name:
            res.problems.append(f"Cannot add '{op.name}' to a Matroska file")
            return
        tags = mkv.first(K.ID_TAGS)
        if tags is None:
            tags = El(K.ID_TAGS, children=[])
            mkv.add_level1(tags)
        tag = next((t for t in tags.find_all(K.ID_TAG)
                    if t.find(K.ID_TARGETS) is None or not [c for c in t.find(K.ID_TARGETS).children if c.id != 0x68CA]),
                   None)
        if tag is None:
            tag = El(K.ID_TAG, children=[El(K.ID_TARGETS, children=[])])
            tags.children.append(tag)
        for st in tag.find_all(K.ID_SIMPLETAG):
            n = st.find(ID_TAGNAME)
            if n is not None and n.text().upper() == name.upper():
                st.set_child(ID_TAGSTRING, op.value.encode("utf-8"))
                return
        tag.children.append(El(K.ID_SIMPLETAG, children=[El(ID_TAGNAME, name.encode("utf-8")),
                                                         El(ID_TAGSTRING, op.value.encode("utf-8"))]))

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"clusters": MkvFile(path).clusters_sha256(ctx.cancel)}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return MkvFile(path).cluster_ranges()

    def after_bitstream(self, path: str, undo: list) -> list:
        """A Cluster may start with a CRC-32 element covering the rest of its data: recompute it for every
        cluster in which bytes were overwritten."""
        import bisect
        import zlib
        clusters = MkvFile(path).cluster_ranges()
        starts = [c[0] for c in clusters]
        touched = sorted({bisect.bisect_right(starts, off) - 1 for off, _old in undo})
        fixed = []
        with open(path, "r+b") as f:
            for i in touched:
                if i < 0:
                    continue
                start, end = clusters[i]
                f.seek(start)
                head = f.read(16)
                _eid, n = K.read_id(head, 0)
                _size, m = K.read_size(head, n)
                data = start + n + m
                f.seek(data)
                first = f.read(6)
                if len(first) < 6 or first[0] != 0xBF or first[1] != 0x84:
                    continue                        # this cluster carries no checksum
                f.seek(data + 6)
                crc = (zlib.crc32(f.read(end - data - 6)) & 0xFFFFFFFF).to_bytes(4, "little")
                if crc != first[2:6]:
                    f.seek(data + 2)
                    f.write(crc)
                    fixed.append((data + 2, first[2:6]))
        return fixed

    def bitstream_view(self, path: str):
        mkv = MkvFile(path)
        tracks = mkv.first(K.ID_TRACKS)
        codecs = [e.find(0x86).text() for e in (tracks.find_all(K.ID_TRACKENTRY) if tracks is not None else [])
                  if e.find(0x86) is not None]
        return BitstreamView(mkv.cluster_ranges(), None, any(c.startswith(("V_MPEG1", "V_MPEG2")) for c in codecs))

    def addable_fields(self):
        return [("mkv", "Info:Title", "Title (Segment Info)"),
                ("mkv", "Chapter:00:00:00.000", "Chapter (name = Chapter:HH:MM:SS.mmm, value = title)"),
                ("mkv", "Attachment:cover.jpg", "Attachment (name = Attachment:<file name>, value = path of the file)")] + \
               [("mkv", f"Tag:{k}", f"{k} (global tag)") for k in
                ("TITLE", "ARTIST", "COMMENT", "DESCRIPTION", "COPYRIGHT", "DATE_RELEASED", "ENCODER", "ENCODED_BY")]
