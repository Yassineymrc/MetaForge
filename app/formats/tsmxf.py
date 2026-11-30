"""Native MPEG transport stream and MXF adapters (strictly in place: no media byte moves)."""
from __future__ import annotations

import shutil

from app.containers import bitstream as BS
from app.containers import tsmxf as X
from app.containers.tsmxf import MxfFile, TsFile
from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, STRAT_NATIVE, ApplyResult, Context, Inspection, MetaField, Operation,
                             StructNode, UnsupportedOperation)
from app.formats.base import Adapter, BitstreamView
from app.inspectors import exiftool


class TsAdapter(Adapter):
    name = "MPEG transport stream TS / MTS / M2TS (native, in place)"
    kind = "video"
    extensions = (".ts", ".mts", ".m2ts", ".m2t")
    capabilities = {"inspect": "full", "remove": "service name / provider", "edit": "service name / provider",
                    "native": "yes (in place)", "lossless": "yes", "verify": "packet hash + stream hash"}

    def _fields(self, ts: TsFile) -> list[MetaField]:
        out = []
        for n, s in enumerate(ts.services, 1):
            if not s.has_descriptor:
                continue
            for key, raw, label in (("provider", s.provider, "ServiceProvider"), ("name", s.name, "ServiceName")):
                text = X.dvb_text(raw)
                out.append(MetaField(
                    id=f"ts:/service[{n}]/{key}", name=f"Service{n}:{label}", value=text, group="SDT",
                    category="software" if key == "provider" else "description", sensitivity="low",
                    removable=bool(text), editable=True, backend="ts",
                    location="Service Description Table (PID 0x0011)",
                    note="Repeated throughout the stream; every occurrence is rewritten inside the packets that "
                         "carry it" + (" (service table of another transport stream)" if s.key and s.key[0] == 0x46
                                       else "")))
        return out

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        ts = TsFile(path)
        insp.fields += self._fields(ts)
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        insp.structure = [StructNode(f"{ts.psize}-byte transport packets", 0, ts.size,
                                     f"{ts.size // ts.psize} packets" + ("" if ts.sdt_seen else ", no service description table"))]
        if ts.sections_seen > 1 or ts.spanning:
            insp.technical["service_tables"] = {"sections": ts.sections_seen, "spanning_packets": ts.spanning}
        insp.warnings.append("A transport stream has no descriptive metadata besides its service description. "
                             "Camera data in AVCHD files (date, GPS) is stored inside the video bitstream; it is "
                             "listed in the Bitstream group when present.")

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult(strategy=STRAT_NATIVE)
        ts = TsFile(src)
        for op in ops:
            if not op.field_id.startswith("ts:/service["):
                continue
            n = int(op.field_id[len("ts:/service["):op.field_id.index("]")]) - 1
            key = op.field_id.rsplit("/", 1)[1]
            if n >= len(ts.services):
                res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            s = ts.services[n]
            old = s.provider if key == "provider" else s.name
            new = b"" if op.action == REMOVE else X.dvb_encode(op.value, old)
            if key == "provider":
                s.provider = new
            else:
                s.name = new
        if not any(op.field_id.startswith("ts:/service[") for op in ops):
            shutil.copyfile(src, dst)           # nothing in the tables changes: they are not regenerated
            return res
        count = ts.write(dst, cancel=ctx.cancel)
        if count == 0:
            res.problems.append("No rewritable service description section was found")
        res.notes.append(f"{count} service description packet(s) rewritten in place; no other packet was touched")
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"ts_packets_except_sdt": TsFile(path).media_sha256(ctx.cancel)}

    def bitstream_view(self, path: str):
        ts = TsFile(path)

        def make(mm, psize=ts.psize, shift=ts.shift):
            return BS.TsSegmenter(mm, psize, shift)
        ranges = [(0, ts.size - ts.size % ts.psize)]
        return BitstreamView(ranges, make, BS.has_mpeg_video(path, ranges, make))

    def addable_fields(self):
        return []


class MxfAdapter(Adapter):
    name = "MXF (native header metadata, in place)"
    kind = "video"
    extensions = (".mxf",)
    capabilities = {"inspect": "full", "remove": "identification, names, dates", "edit": "identification, names, dates",
                    "native": "yes (in place)", "lossless": "yes", "verify": "essence hash + stream hash"}

    def _index(self, mxf: MxfFile):
        fields, refs = [], {}
        counts: dict[str, int] = {}
        for k in mxf.sets(0):
            sname = X.SET_NAMES[k.set_id]
            counts[sname] = counts.get(sname, 0) + 1
            for tag, value in k.items:
                spec = X.ITEMS.get(tag)
                if spec is None:
                    continue
                name, kind, cat = spec
                text = (value.decode("utf-16-be", "replace").split("\x00", 1)[0] if kind == "str"
                        else X.mxf_ts(value) if kind == "ts" else (value.hex() if any(value) else ""))
                fid = f"mxf:/{sname}[{counts[sname]}]/{name}"
                fields.append(MetaField(
                    id=fid, name=f"{sname}{counts[sname]}:{name}", value=text, group="MXF", category=cat,
                    sensitivity=classify.sensitivity_for(cat), removable=bool(value) and any(value), editable=True,
                    backend="mxf", location="header metadata", datatype="date" if kind == "ts" else "text",
                    note="'Remove' empties the value; the set and its references stay intact"))
                inst = k.item(X.T_INSTANCE)
                refs[fid] = (inst[1] if inst else None, k, tag, kind)
        return fields, refs

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        mxf = MxfFile(path)
        fields, _ = self._index(mxf)
        insp.fields += fields
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        insp.structure = [StructNode("header metadata" if i == 0 else "header metadata (copy in a later partition)",
                                     r.start, r.size, f"{len(r.klvs)} KLV items") for i, r in enumerate(mxf.regions)]
        insp.technical["mxf"] = {"partitions": mxf.partitions, "metadata_copies": len(mxf.regions)}

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult(strategy=STRAT_NATIVE)
        mxf = MxfFile(src)
        _fields, refs = self._index(mxf)
        for op in ops:
            ref = refs.get(op.field_id)
            if ref is None:
                if op.field_id.startswith("mxf:"):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            inst, klv, tag, kind = ref
            try:
                if kind == "str":
                    # an empty string is stored as a lone terminator: zero-length items upset some readers
                    new = b"\x00\x00" if op.action == REMOVE or not op.value else op.value.encode("utf-16-be")
                elif kind == "ts":
                    new = bytes(8) if op.action == REMOVE else X.mxf_ts_bytes(op.value)
                else:
                    new = bytes(16) if op.action == REMOVE else bytes.fromhex(op.value.strip())
                    if len(new) != 16:
                        raise ValueError
            except ValueError:
                res.problems.append(f"{op.field_id}: value must be 32 hexadecimal digits")
                continue
            except UnsupportedOperation as exc:
                res.problems.append(f"{op.field_id}: {exc}")
                continue
            targets = [klv]
            for region in mxf.regions[1:]:          # footer and body partitions may repeat the header metadata
                for other in region.klvs:
                    oi = other.item(X.T_INSTANCE) if other.items is not None else None
                    if oi is not None and inst is not None and oi[1] == inst and other.key == klv.key:
                        targets.append(other)
            for t in targets:
                item = t.item(tag)
                if item is not None:
                    item[1] = new
        if not any(op.field_id.startswith("mxf:") for op in ops):
            shutil.copyfile(src, dst)           # the header metadata is not regenerated when nothing in it changes
            return res
        mxf.write(dst, cancel=ctx.cancel)
        res.notes.append("Header metadata rewritten inside its reserved space"
                         + (f" (all {len(mxf.regions)} copies in the file)" if len(mxf.regions) > 1 else "")
                         + "; partition offsets and essence untouched")
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"mxf_outside_header_metadata": MxfFile(path).media_sha256(ctx.cancel)}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return MxfFile(path).essence_ranges()

    def bitstream_view(self, path: str):
        ranges = MxfFile(path).essence_ranges()
        return BitstreamView(ranges, None, BS.has_mpeg_video(path, ranges))

    def addable_fields(self):
        return []
