"""Native HEIC / HEIF / AVIF adapter.

Metadata items (Exif, XMP) are edited at item level through the item location box:
EXIF tags are removed or overwritten in place, XMP packets are edited by the XMP engine and
stored back in place or relocated, whole items are removed with all their references.
Coded image items are never read or modified.
"""
from __future__ import annotations

from app.containers.heif import HeifItems, Item
from app.containers import isobmff as iso
from app.containers.isobmff import Mp4File, printable_preview
from app.core import classify
from app.core.models import (ADD, REMOVE, STRAT_NATIVE, STRAT_REBUILD, ApplyResult, Context, Inspection,
                             MalformedFile, MetaField, Operation, StructNode, UnsupportedOperation)
from app.formats.base import (EXIF_ADDABLE, XMP_ADDABLE, carrier_key, exif_stage, exiftool_fields,
                              native_exif_addable, process_xmp, remaining_ops, run_exiftool_stage, xmp_fields)
from app.formats.mp4 import Mp4Adapter
from app.inspectors import exiftool

HIDE_G0 = {"XMP", "ICC_Profile"}
TOP_STRUCT = {b"ftyp", b"meta", b"mdat", b"moov", b"moof", b"mfra", b"free", b"skip", b"wide", b"styp", b"sidx"}
META_STRUCT = {b"hdlr", b"pitm", b"iloc", b"iinf", b"iref", b"iprp", b"idat", b"dinf", b"grpl", b"ipro", b"free",
               b"skip"}


def extra_boxes(mp4: Mp4File) -> list[tuple[str, object]]:
    """Boxes that are neither part of the item structure nor image data: [(stable key, box)].

    Top-level boxes of unknown purpose (vendor 'uuid' boxes, C2PA manifests), extra children of the item 'meta'
    box and the user data of an image sequence. None of them is referenced by an offset, so each can be turned
    into unused space of the same size without moving anything else.
    """
    out: list[tuple[str, object]] = []
    counts: dict[str, int] = {}

    def add(prefix: str, b) -> None:
        ident = prefix + (b.name.strip() or "box") + ("-" + b.uuid.hex() if b.uuid else "")
        counts[ident] = counts.get(ident, 0) + 1
        out.append((f"{ident}#{counts[ident] - 1}", b))
    for b in mp4.top:
        if b.type not in TOP_STRUCT:
            add("", b)
        elif b.type == b"meta":
            for c in b.children or []:
                if c.type not in META_STRUCT:
                    add("meta/", c)
        elif b.type == b"moov":
            for c in b.children or []:
                if c.type in (b"udta", b"meta"):
                    add("moov/", c)
    return out
STRUCT_G0 = {"QuickTime", "Meta", "File", "Composite", "MPF", "JFIF", "HEVC", "AV1"}


class HeifAdapter(Mp4Adapter):
    name = "HEIC / HEIF / AVIF (native items + ExifTool tag names)"
    kind = "image"
    extensions = (".heic", ".heif", ".hif", ".avif")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full (XMP and EXIF native, items created natively)",
                    "native": "yes (item level)", "lossless": "yes", "verify": "coded image data hash + pixels"}

    def _xmp_items(self, items: HeifItems) -> list[Item]:
        xs = [i for i in items.metadata_items() if i.is_xmp and i.extents and i.method in (0, 1)]
        # the packet describing the primary image comes first, so it is carrier 0
        return sorted(xs, key=lambda i: (items.primary not in i.describes and bool(i.describes), i.id))

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        mp4 = Mp4File(path)
        items = HeifItems(mp4)
        if items.meta is None:
            raise MalformedFile("Not a HEIF/AVIF file: no item metadata box")
        insp.warnings += mp4.warnings
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
            # stand-alone boxes (vendor 'uuid', C2PA / JUMBF, free space) are listed natively further down
            insp.fields += [f for f in exiftool_fields(insp.exiftool, hide_g0=HIDE_G0 | {"JUMBF"},
                                                       protect_g0=STRUCT_G0, ids=exiftool.tag_ids(path))
                            if not f.name.startswith(("QuickTime:UUID-", "QuickTime:Free", "QuickTime:Skip"))]
        else:
            insp.warnings.append("ExifTool not found: EXIF tags are shown as a whole item only")
        for n, item in enumerate(self._xmp_items(items)):
            aux = bool(item.describes) and items.primary not in item.describes
            fields = xmp_fields(items.read(item), n, f"item {item.id} (XMP"
                                + (", describes an auxiliary image" if aux else "") + ")", item.extents[0][0],
                                item.size, insp)
            if aux:
                for f in fields:
                    f.rendering_critical, f.category = True, "rendering"
                    f.note = ("Belongs to an auxiliary image (for example an HDR gain map); removing it can change "
                              "how the picture is rendered")
            insp.fields += fields
        for item in items.metadata_items():
            if item.is_xmp or (item.type == "Exif" and insp.exiftool):
                continue          # EXIF is offered tag by tag; an item emptied of all tags is removed automatically
            label = {"Exif": "EXIF item"}.get(item.type, f"{item.type.strip()} item {item.name}".strip())
            insp.fields.append(MetaField(
                id=f"item:{item.id}", name=f"{label} (entire)", value=f"{item.size} bytes"
                + ("" if item.type == "Exif" else ": " + printable_preview(items.read(item)[:4096], 80)),
                group="Items", category="device" if item.type == "Exif" else "proprietary",
                sensitivity="medium", removable=True, backend="item", location=f"item {item.id}",
                offset=item.extents[0][0] if item.extents else None, size=item.size, datatype="binary",
                note="Removing this deletes the whole item including every tag in it"))
        with open(path, "rb") as fh:
            for key, b in extra_boxes(mp4):
                if b.offset is None:
                    continue
                fh.seek(b.offset + b.hdr)
                head = fh.read(min(2048, b.size - b.hdr))
                c2pa = b.uuid == iso.C2PA_UUID or b.type == b"jumb"
                label = iso.KNOWN_UUIDS.get(b.uuid) if b.uuid else None
                insp.fields.append(MetaField(
                    id=f"hbox:{key}", name=(label or f"'{b.name}' box") + " (entire)",
                    value=f"{b.size} bytes: {printable_preview(head, 80)}", group="Container",
                    category="provenance" if c2pa else "proprietary", sensitivity="medium", removable=True,
                    backend="hbox", location=f"box {b.path()}", offset=b.offset, size=b.size, datatype="binary",
                    note=("Removing it invalidates the Content Credentials signature. " if c2pa else "")
                    + "Removed by turning the box into unused space of the same size; nothing else in the file "
                      "moves."))
                if c2pa and not insp.provenance:
                    insp.provenance.append("JUMBF / C2PA Content Credentials detected. Editing invalidates the "
                                           "signature.")
        if any(k.startswith("JUMBF:") for k in insp.exiftool) and not insp.provenance:
            insp.provenance.append("JUMBF / C2PA Content Credentials detected. Editing invalidates the signature.")
        insp.structure = [self._node(mp4, b) for b in mp4.top]
        insp.structure.append(StructNode("items", None, None, f"primary item {items.primary}", [
            StructNode(f"item {i.id}: {i.type}", i.extents[0][0] if i.extents else None, i.size,
                       (i.content_type or i.name) + (f" -> describes {i.describes}" if i.describes else ""))
            for i in sorted(items.items.values(), key=lambda x: x.id)]))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        mp4 = Mp4File(src)
        items = HeifItems(mp4)
        if mp4.damaged or items.meta is None:
            raise UnsupportedOperation("Container is malformed; refusing to edit")
        mp4.snapshot()
        before_ranges = [e for i in items.metadata_items() for e in i.extents]
        handled: set[str] = set()
        deferred_xmp = None

        # ---- XMP items
        xmp_items = self._xmp_items(items)
        for n, item in enumerate(xmp_items):
            new_packet, problems, changed = process_xmp(items.read(item), ops, n)
            res.problems += problems
            if not changed:
                continue
            if new_packet is None:
                items.remove(item)
                res.notes.append(f"Removed XMP item {item.id} with its references")
            else:
                how = items.replace_data(item, new_packet)
                res.notes.append(f"XMP item {item.id} rewritten ({how})")
        if not xmp_items and any(op.action == ADD and op.backend == "xmp" for op in ops):
            new_packet, problems, _changed = process_xmp(None, ops, 0)
            res.problems += problems
            if new_packet:
                try:
                    item = items.add_item("mime", new_packet, "application/rdf+xml")
                    res.notes.append(f"Created XMP item {item.id} describing the primary image (no toolkit "
                                     "signature written)")
                except UnsupportedOperation:
                    deferred_xmp = new_packet            # unusual item tables: let ExifTool create the item
        handled |= {op.field_id for op in ops if op.field_id.startswith("xmp")}

        # ---- whole items and EXIF tags
        exif_item = next((i for i in items.metadata_items() if i.type == "Exif"), None)
        had_exif = exif_item is not None
        for op in ops:
            if op.field_id.startswith("item:") and op.action == REMOVE:
                item = items.items.get(int(op.field_id[5:]))
                if item is not None:
                    if item is exif_item:
                        exif_item = None
                    items.remove(item)
                    handled.add(op.field_id)
        if exif_item is not None:
            whole = items.read(exif_item)
            skip = 4 + int.from_bytes(whole[:4], "big") if len(whole) >= 4 else len(whole)
            if skip < len(whole):
                st = exif_stage(whole, skip, insp, ops, grow=True)
                handled |= st.handled
                in_place = not st.tail and len(exif_item.extents) == 1 and exif_item.method == 0
                if st.empty and st.handled:
                    items.remove(exif_item)
                    res.notes.append("EXIF item became empty and was removed")
                elif st.handled and in_place:
                    for pos, blob in st.patches:
                        mp4.add_overlay(exif_item.extents[0][0] + pos, blob)
                    res.notes.append("EXIF tags removed / overwritten in place (no data moved)")
                elif st.handled:
                    buf = bytearray(whole)
                    for pos, blob in st.patches:
                        buf[pos:pos + len(blob)] = blob
                    how = items.replace_data(exif_item, bytes(buf) + st.tail)
                    res.notes.append(f"EXIF item {exif_item.id} rewritten as one block ({how}); offsets inside the "
                                     "EXIF data did not change")
        elif not had_exif:
            from app.containers.tiffexif import TiffBlob
            if any(op.action == ADD and op.backend == "exiftool" and native_exif_addable(op.name) for op in ops):
                prefix = b"\x00\x00\x00\x06Exif\x00\x00"
                fresh = bytes(TiffBlob.new(prefix).data)
                st = exif_stage(fresh, len(prefix), insp, ops, grow=True)
                if st.handled and not st.empty:
                    buf = bytearray(fresh)
                    for pos, blob in st.patches:
                        buf[pos:pos + len(blob)] = blob
                    try:
                        item = items.add_item("Exif", bytes(buf) + st.tail)
                        handled |= st.handled
                        res.notes.append(f"Created EXIF item {item.id} describing the primary image")
                    except UnsupportedOperation:
                        pass                               # left to the ExifTool stage
        else:
            # the EXIF item itself is gone: every tag in it went with it
            handled |= {f.id for f in insp.fields if f.backend == "exiftool" and f.group in ("EXIF", "MakerNotes")
                        and any(o.field_id.startswith("item:") for o in ops)}

        res.notes += mp4.write(dst, progress=lambda d, t: ctx.report("Writing container", d / t if t else None),
                               cancel=ctx.cancel)
        delta = mp4.last_delta_for
        after = [(s + (delta(s) or 0), n) for s, n in before_ranges]
        after += [(mp4.last_newpos[id(b)] + b.hdr, len(b.raw or b"")) for _l, _i, b, _s in mp4.relocations]
        ctx.scratch["mp4_exclude"] = {"before": [(s, s + n) for s, n in before_ranges],
                                      "after": [(s, s + n) for s, n in after]}
        relocated = any("relocated" in n for n in res.notes)
        res.strategy = STRAT_REBUILD if relocated else STRAT_NATIVE
        if deferred_xmp:
            ok, text = exiftool.write_xmp_block(dst, deferred_xmp)
            res.notes.append("A new XMP item was created with ExifTool (the packet itself is written verbatim)")
            if not ok:
                res.problems.append("ExifTool could not add the XMP item: " + text[:300])
        rest = [op for op in remaining_ops(ops, handled) if not op.field_id.startswith(("xmp", "item:", "hbox:"))
                and not (op.action == ADD and op.backend == "xmp")]
        notes = len(res.notes)
        run_exiftool_stage(dst, insp, rest, res, ctx)
        if len(res.notes) > notes:
            # ExifTool rewrote the file: the metadata items are somewhere else now, locate them again so that the
            # coded-image hash leaves out exactly those bytes
            final = Mp4File(dst)
            ctx.scratch["mp4_exclude"]["after"] = [(s, s + n) for item in HeifItems(final).metadata_items()
                                                   for s, n in item.extents]
        self._wipe_boxes(dst, ops, res)
        return res

    @staticmethod
    def _wipe_boxes(dst: str, ops: list[Operation], res: ApplyResult) -> None:
        """Turn the selected stand-alone boxes into free space (last step: every other writer is done)."""
        wanted = {}
        for op in ops:
            if op.field_id.startswith("hbox:"):
                if op.action == REMOVE:
                    wanted[op.field_id[5:]] = op
                else:
                    res.problems.append(f"{op.field_id} can only be removed")
        if not wanted:
            return
        found = dict(extra_boxes(Mp4File(dst)))
        with open(dst, "r+b") as f:
            for key in wanted:
                b = found.get(key)
                if b is None or b.offset is None or b.to_end:
                    res.problems.append(f"Box not found: hbox:{key}")
                    continue
                start = 16 if b.ext else 8              # a 64-bit size field stays as it is
                f.seek(b.offset + 4)
                f.write(b"free")
                f.seek(b.offset + start)
                f.write(bytes(b.size - start))
        res.notes.append("Selected boxes turned into unused space of the same size (nothing in the file moved)")

    def bitstream_view(self, path: str):
        return None             # still images: no video bitstream to search

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        """Coded image data is excluded; metadata items stored inside mdat are searched."""
        mp4 = Mp4File(path)
        holes = sorted(e for i in HeifItems(mp4).metadata_items() for e in i.extents)
        out = []
        for b in mp4.top:
            if b.type != b"mdat":
                continue
            cur, end = b.offset + b.hdr, b.offset + b.size
            for off, ln in holes:
                if off >= end or off + ln <= cur:
                    continue
                if off > cur:
                    out.append((cur, off))
                cur = max(cur, off + ln)
            if cur < end:
                out.append((cur, end))
        return out

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        mp4 = Mp4File(path)
        ex = ctx.scratch.get("mp4_exclude", {}).get(role)
        if ex is None:          # nothing was planned: exclude this file's own metadata items
            ex = [(o, o + n) for i in HeifItems(mp4).metadata_items() for o, n in i.extents]
        h = mp4.mdat_sha256(cancel=ctx.cancel, exclude=ex)
        return {"coded_image_data": h} if h else {}

    def addable_fields(self):
        return list(XMP_ADDABLE) + list(EXIF_ADDABLE)
