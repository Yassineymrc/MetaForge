"""Native adapters for JPEG, PNG, WebP, GIF and Photoshop files.

Container-level work (segments / chunks / blocks / resources, XMP packets, comments, text)
is done natively without touching the compressed image data. EXIF tags are removed or
overwritten in place by the native TIFF engine; ExifTool is the second engine for tag
operations the in-place engine cannot express (new tags, non-text edits, IPTC).
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
from datetime import datetime
from typing import Optional

from app.containers import jpeg as J
from app.containers import png as P
from app.containers import psdgif as G
from app.containers import webp as W
from app.containers.isobmff import printable_preview
from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, ApplyResult, Context, Inspection, MalformedFile, MetaField,
                             Operation, StructNode, UnsupportedOperation)
from app.containers import iptc as IP
from app.formats import embedded as EM
from app.formats.base import (Adapter, EXIF_ADDABLE, XMP_ADDABLE, exif_stage, exiftool_fields, native_exif_addable,
                              process_xmp, remaining_ops, run_exiftool_stage, xmp_fields)
from app.inspectors import exiftool
from app.xmp.packet import XmpPacket

TAG_GROUPS = {"EXIF", "MakerNotes", "IPTC", "Photoshop", "PrintIM"}
AUX_NOTE = ("Secondary images stored with the picture (previews, depth maps, HDR gain maps, motion-photo video). "
            "Viewers that understand them render the picture differently, so they are kept unless explicitly selected.")
EXT_TEMPLATE = ('<x:xmpmeta xmlns:x="adobe:ns:meta/">\n <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
                '  <rdf:Description rdf:about="">\n  </rdf:Description>\n </rdf:RDF>\n</x:xmpmeta>')


def _et_fields(path: str, insp: Inspection, ctx: Context, groups: set[str] = TAG_GROUPS) -> bool:
    if not exiftool.available():
        insp.warnings.append("ExifTool not found: EXIF/IPTC tags are shown as whole blocks only")
        return False
    insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
    insp.fields += exiftool_fields(insp.exiftool, hide_g0=set(), protect_g0=set(), only_g0=groups,
                                   ids=exiftool.tag_ids(path))
    return True


def _block(fid: str, name: str, value: str, category: str, location: str, offset, size, **kw) -> MetaField:
    kw.setdefault("sensitivity", classify.sensitivity_for(category))
    return MetaField(id=fid, name=name, value=value, group=kw.pop("group", "Container"), category=category,
                     backend=kw.pop("backend", "segment"), location=location, offset=offset, size=size,
                     datatype=kw.pop("datatype", "binary"), **kw)


def _exif_in_place(data: Optional[bytes], base: int, insp: Inspection, ops: list[Operation], res: ApplyResult,
                   max_size: Optional[int] = None, prefix: bytes = b"") -> tuple[Optional[bytes], set[str]]:
    """Run the native EXIF stage on a block (`data` is None when the file has no EXIF block yet).

    Returns (new block bytes, or None when there is / remains no block; handled field ids and "add:" markers).
    """
    created = data is None
    if created:
        if not any(op.action == ADD and op.backend == "exiftool" and native_exif_addable(op.name) for op in ops):
            return None, set()
        from app.containers.tiffexif import TiffBlob
        data, base = bytes(TiffBlob.new(prefix).data), len(prefix)
    st = exif_stage(data, base, insp, ops, grow=True, max_size=None if max_size is None else max_size - base)
    if not st.handled:
        return (None if created else data), set()
    if st.empty:
        if not created:
            res.notes.append("EXIF block became empty and was removed")
        return None, st.handled
    buf = bytearray(data)
    for pos, blob in st.patches:
        buf[pos:pos + len(blob)] = blob
    if created:
        res.notes.append("EXIF block created by the native engine (only the requested tags and the mandatory "
                         "version markers)")
    elif st.tail:
        res.notes.append("EXIF edited natively: existing data stayed in place, new or longer values were appended "
                         "behind it")
    else:
        res.notes.append("EXIF tags removed / overwritten in place (no data moved)")
    return bytes(buf) + st.tail, st.handled


def _jpeg_trailer(jf: "J.JpegFile") -> tuple[bytes, list[tuple[str, int, int]], list[EM.EmbeddedItem]]:
    """Bytes behind the main image, their layout and the embedded files among them (pictures, videos)."""
    if not jf.trailer_size:
        return b"", [], []
    data = jf._read(*jf.trailer_range)
    layout = J.split_trailer(data)
    items: list[EM.EmbeddedItem] = []
    count = {"jpeg": 0, "mp4": 0}
    for kind, s, e in layout:
        if kind in count:
            count[kind] += 1
            n = count[kind]
            items.append(EM.EmbeddedItem(f"picture[{n}]", f"Secondary picture {n}", data[s:e], ".jpg") if kind == "jpeg"
                         else EM.EmbeddedItem(f"video[{n}]", f"Embedded video {n}", data[s:e], ".mp4"))
    return data, layout, items


def _embedded_in_jpeg(jf: "J.JpegFile", ops: list[Operation], ctx: Context, res: ApplyResult) -> None:
    """Apply operations on the metadata of pictures / videos stored behind the main image."""
    if not jf.keep_trailer or not any(op.field_id.startswith("emb:") for op in ops):
        return
    data, layout, items = _jpeg_trailer(jf)
    changed = EM.apply_items(items, ops, ctx, res)
    if not changed:
        return
    out = bytearray()
    it = iter(items)
    grew: list[tuple[int, int, int]] = []
    for kind, s, e in layout:
        if kind not in ("jpeg", "mp4"):
            out += data[s:e]
            continue
        new = changed.get(next(it).key)
        if new is None:
            out += data[s:e]
        elif len(new) <= e - s:
            # the item keeps its slot: positions and sizes recorded elsewhere (MPF index, XMP directory) stay valid
            # (zero bytes: the layout reader treats them as padding between items, not as part of the item)
            out += new + bytes(e - s - len(new))
        else:
            out += new
            grew.append((s, e - s, len(new)))
    if grew:
        xmp = next((s for s in jf.segments if s.label == "XMP"), None)
        text = xmp.payload if xmp is not None else b""
        if b"MicroVideoOffset" in text or b"MotionPhoto" in text:
            raise UnsupportedOperation("An embedded item would grow, which would move the motion-photo video that "
                                       "the file's XMP locates by its distance from the end of the file")
        for _s, old, new_size in grew:
            pat = re.compile(rb'(Item:Length\s*=\s*["\']|<Item:Length>)' + str(old).encode() + rb'(["\']|</Item:Length>)')
            if b"Item:Length" in text:
                if len(pat.findall(text)) != 1:
                    raise UnsupportedOperation("An embedded item would grow, but its length could not be located "
                                               "unambiguously in the XMP directory of the main picture")
                text = pat.sub(lambda m: m.group(1) + str(new_size).encode() + m.group(2), text)
        if xmp is not None and text != xmp.payload:
            xmp.payload = text
            res.notes.append("Item length in the XMP directory of the main picture updated")
        jf.trailer_moves = grew
        res.notes.append("An embedded item grew: the multi-picture index was updated")
    jf.new_trailer = bytes(out)


def _iptc_in_jpeg(jf: "J.JpegFile", insp: Inspection, ops: list[Operation], res: ApplyResult) -> set[str]:
    """IPTC datasets inside the Photoshop APP13 segment, edited natively. Returns the handled markers."""
    segs = [s for s in jf.segments if s.label == "Photoshop"]
    if len(segs) > 1:
        return set()                              # resources split over several segments: left to ExifTool
    seg = segs[0] if segs else None
    try:
        resources = IP.parse_resources(seg.payload[len(IP.PS_SIG):]) if seg else []
    except MalformedFile:
        return set()
    block = next((r for r in resources if r.id == IP.RES_IPTC), None)
    new, handled, changed = IP.apply(block.data if block else None, ops, insp.field_map())
    if not changed:
        return handled
    if new is None:
        resources = [r for r in resources if r is not block]
    elif block is not None:
        block.data = new
    else:
        resources.insert(0, IP.PsResource(b"8BIM", IP.RES_IPTC, b"\x00\x00", new))
    payload = IP.PS_SIG + IP.build_resources(resources)
    if len(payload) > J.MAX_SEGMENT:
        return set()                              # would not fit one segment: left to ExifTool
    if not resources:
        jf.segments = [s for s in jf.segments if s is not seg]
        res.notes.append("IPTC block became empty; the Photoshop segment that only held it was removed")
    elif seg is not None:
        seg.payload = payload
        res.notes.append("IPTC datasets edited natively (other Photoshop resources untouched)")
    else:
        at = next((i + 1 for i, s in reversed(list(enumerate(jf.segments))) if s.label in ("JFIF", "JFXX", "EXIF", "XMP",
                                                                                         "ExtendedXMP")), 0)
        jf.segments.insert(at, J.Segment(0xED, payload, -1, "Photoshop"))
        res.notes.append("IPTC block created natively in a new Photoshop (APP13) segment")
    return handled


# ============================================================================== JPEG
class JpegAdapter(Adapter):
    name = "JPEG (native segments, in-place EXIF)"
    kind = "image"
    extensions = (".jpg", ".jpeg", ".jpe", ".jfif")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "compressed payload hash + pixels"}
    GROUPED = ("ICC", "JUMBF", "FlashPix")   # multi-segment blocks handled as one field

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        jf = J.JpegFile(path)
        has_et = _et_fields(path, insp, ctx)
        insp.structure = [StructNode("SOI", 0, 2, "start of image")]
        grouped: dict[str, list[J.Segment]] = {}
        xmp_done = False
        for s in jf.segments:
            marker = "COM" if s.marker == 0xFE else f"APP{s.marker - 0xE0}" if s.is_meta else s.label
            insp.structure.append(StructNode(f"{marker} [{s.label}]", s.offset, s.size,
                                             printable_preview(s.payload[:256], 80) if s.is_meta else "image coding table"))
            if not s.is_meta or s.label == "ExtendedXMP":
                continue
            loc = f"APP segment {s.label} @ {s.offset}"
            key = jf.key(s)
            if s.label in self.GROUPED:
                grouped.setdefault(s.label, []).append(s)
            elif s.label == "XMP":
                if not xmp_done:
                    insp.fields += xmp_fields(s.payload[len(J.SIG_XMP):], 0, "APP1 XMP segment", s.offset, s.size, insp)
                    xmp_done = True
                else:
                    insp.fields.append(_block(f"seg:{key}", "Additional XMP segment", f"{s.size} bytes", "proprietary",
                                              loc, s.offset, s.size))
            elif s.label == "JFIF":
                insp.fields.append(_block(f"seg:{key}", "JFIF header", "density / version", "structure", loc, s.offset,
                                          s.size, protected=True, removable=False))
            elif s.label == "Adobe":
                insp.fields.append(_block(f"seg:{key}", "APP14 Adobe colour transform", f"{s.size} bytes", "rendering",
                                          loc, s.offset, s.size, rendering_critical=True,
                                          note="Tells decoders how colours are encoded; removing it can change colours"))
            elif s.label == "COM":
                insp.fields.append(_block(f"seg:{key}", "JPEG comment", s.payload.decode("utf-8", "replace"),
                                          "description", loc, s.offset, s.size, editable=True, datatype="text",
                                          group="JPEG"))
            elif s.label == "JFXX":
                insp.fields.append(_block(f"seg:{key}", "JFXX thumbnail", f"{s.size} bytes", "thumbnail", loc,
                                          s.offset, s.size))
            elif s.label == "MPF":
                insp.fields.append(_block(f"seg:{key}", "MPF multi-picture index", f"{s.size} bytes", "rendering", loc,
                                          s.offset, s.size, rendering_critical=True, note=AUX_NOTE))
            elif s.label in ("EXIF", "Photoshop") and has_et:
                continue      # covered tag by tag
            else:
                cat = {"EXIF": "device", "Photoshop": "identity"}.get(s.label, "proprietary")
                insp.fields.append(_block(f"seg:{key}", f"{s.label} block", f"{s.size} bytes: "
                                          f"{printable_preview(s.payload, 100)}", cat, loc, s.offset, s.size))
        ext = jf.extended_xmp()
        if ext is not None:
            insp.fields += xmp_fields(ext[1], 1, "APP1 extended XMP segments", None, len(ext[1]), insp)
        for label, segs in grouped.items():
            total = sum(s.size for s in segs)
            first = segs[0]
            if label == "ICC":
                insp.fields.append(_block("seg:ICC", "ICC colour profile", f"{total} bytes: "
                                          f"{printable_preview(first.payload[14:400], 80)}", "rendering",
                                          "APP2 ICC_PROFILE", first.offset, total, rendering_critical=True,
                                          note="Defines how colours are displayed; removing it can change the image's appearance"))
            elif label == "JUMBF":
                insp.fields.append(_block("seg:JUMBF", "JUMBF / C2PA Content Credentials", f"{total} bytes", "provenance",
                                          "APP11", first.offset, total,
                                          note="Removing or modifying invalidates the provenance signature"))
                insp.provenance.append("JUMBF / C2PA Content Credentials (APP11). Any metadata change invalidates the "
                                       "signature; removal deletes the credentials.")
            else:
                insp.fields.append(_block(f"seg:{label}", f"{label} block", f"{total} bytes", "proprietary", label,
                                          first.offset, total))
        insp.structure.append(StructNode("SOS + scan data", jf.image_offset, jf.image_size,
                                         "compressed image data (never modified)"))
        if jf.trailer_size:
            s0 = jf.trailer_range[0]
            insp.structure.append(StructNode("Trailer", s0, jf.trailer_size, "data after end of image"))
            _data, layout, items = _jpeg_trailer(jf)
            if items:
                insp.warnings.append(f"{len(items)} file(s) are stored after the main image (secondary pictures such as "
                                     "previews, depth or HDR gain maps, or a motion-photo video). Their own metadata "
                                     "is listed per item and can be removed or edited like any other field.")
                EM.inspect_items(items, insp, ctx)
            if any(kind == "other" for kind, _s, _e in layout):
                insp.warnings.append("Part of the data after the main image is in a format MetaForge does not know; "
                                     "it is kept or removed as a whole.")
            _d, parts, found = _jpeg_trailer(jf)
            # described by what it holds (not by its size, which may change when an embedded file is edited)
            what = f"{len(found)} embedded file(s)" if found else \
                f"{jf.trailer_size} bytes: {printable_preview(jf.trailer_head(), 80)}"
            if found and any(kind == "other" for kind, _a, _b in parts):
                what += " and other data"
            insp.fields.append(_block("seg:trailer", "Data after end of image", what, "rendering", "after EOI",
                                      s0, jf.trailer_size, rendering_critical=True, note=AUX_NOTE))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        jf = J.JpegFile(src)
        for op in ops:
            if op.action == ADD and op.backend == "segment":
                at = next((i for i, s in enumerate(jf.segments) if not s.is_meta), len(jf.segments))
                jf.segments.insert(at, J.Segment(0xFE, op.value.encode("utf-8"), -1, "COM"))
                continue
            if not op.field_id.startswith("seg:"):
                continue
            key = op.field_id[4:]
            if key == "trailer":
                if op.action == REMOVE:
                    jf.keep_trailer = False
                    res.extra["aux_images_removed"] = True
                    ctx.scratch["jpeg_trailer_removed"] = True      # its items are gone on request: not compared
                continue
            if "#" not in key:      # grouped block
                if op.action == REMOVE:
                    jf.segments = [s for s in jf.segments if s.label != key]
                else:
                    res.problems.append(f"{key} can only be removed")
                continue
            seg = jf.by_key(key)
            if seg is None:
                res.problems.append(f"Segment not found: {key}")
            elif seg.label == "JFIF":
                res.problems.append("The JFIF header is structural and is not modified")
            elif op.action == REMOVE:
                if seg.label == "MPF":
                    res.extra["aux_images_removed"] = True
                seg.marker = -1
            elif op.action == EDIT and seg.label == "COM":
                seg.payload = op.value.encode("utf-8")
            else:
                res.problems.append(f"{key} can only be removed")
        jf.segments = [s for s in jf.segments if s.marker != -1]
        handled: set[str] = set()
        exif = next((s for s in jf.segments if s.label == "EXIF"), None)
        new, handled = _exif_in_place(exif.payload if exif else None, len(J.SIG_EXIF), insp, ops, res,
                                      max_size=J.MAX_SEGMENT, prefix=J.SIG_EXIF)
        if exif is not None and new is None:
            jf.segments = [s for s in jf.segments if s is not exif]
        elif exif is not None:
            exif.payload = new
        elif new is not None:
            at = next((i + 1 for i, s in enumerate(jf.segments) if s.label in ("JFIF", "JFXX")), 0)
            jf.segments.insert(at, J.Segment(0xE1, new, -1, "EXIF"))
        handled |= _iptc_in_jpeg(jf, insp, ops, res)
        try:
            _embedded_in_jpeg(jf, ops, ctx, res)
        except UnsupportedOperation as exc:
            jf.new_trailer, jf.trailer_moves = None, []
            ctx.scratch.pop("emb_verified", None)
            res.problems.append(f"Embedded items were left unchanged: {exc}")
        self._xmp(jf, ops, res)
        jf.write(dst)
        run_exiftool_stage(dst, insp, remaining_ops(ops, handled), res, ctx)
        return res

    def _xmp(self, jf: J.JpegFile, ops: list[Operation], res: ApplyResult) -> None:
        """Main packet (carrier 0) and extended XMP (carrier 1), including automatic overflow handling."""
        limit = J.MAX_SEGMENT - len(J.SIG_XMP)
        seg = next((s for s in jf.segments if s.label == "XMP"), None)
        packet = seg.payload[len(J.SIG_XMP):] if seg else None
        ext = jf.extended_xmp()
        new_main, problems, changed = process_xmp(packet, ops, 0)
        res.problems += problems
        new_ext, problems, ext_changed = process_xmp(ext[1] if ext else None, [o for o in ops if o.action != ADD], 1) \
            if ext else (None, [], False)
        res.problems += problems
        if not changed and not ext_changed:
            return
        if new_main is None:                      # the whole packet goes, and its overflow with it
            jf.segments = [s for s in jf.segments if s is not seg and s.label != "ExtendedXMP"]
            return
        main = XmpPacket.parse(new_main)
        ext_pk = XmpPacket.parse(new_ext) if (ext and new_ext) else None
        if ext and (new_ext is None or (ext_pk is not None and not [p for p in ext_pk.props() if p.kind != "toolkit"])):
            ext_pk = None                         # extended part became empty
        if len(main.serialize()) > limit:
            main.trim_padding(limit)
        guard = 0
        while len(main.serialize()) > limit:
            movable = [x for x in main.element_props() if x[1] != "xmpNote:HasExtendedXMP"]
            guard += 1
            if not movable or guard > 10000:
                raise UnsupportedOperation("The XMP packet exceeds 64 KB and cannot be split further")
            if ext_pk is None:
                ext_pk = XmpPacket(EXT_TEMPLATE)
                main.add("xmpNote:HasExtendedXMP", "0" * 32)
            ext_pk.insert_raw(main.extract_property(movable[0][1]))
            res.notes.append(f"XMP property {movable[0][1]} moved to extended XMP to respect the 64 KB segment limit")
        if ext_pk is not None:
            guid = jf.set_extended_xmp(ext_pk.serialize())
            main.add("xmpNote:HasExtendedXMP", guid)
        else:
            jf.set_extended_xmp(None)
            if "xmpNote:HasExtendedXMP" in main.prop_map():
                main.apply(["xmpNote:HasExtendedXMP"], {}, {})
        data = main.serialize()
        if len(data) > limit:
            raise UnsupportedOperation("The XMP packet exceeds 64 KB and cannot be split further")
        if seg is not None:
            seg.payload = J.SIG_XMP + data
        else:
            jf.segments.insert(jf.meta_insert_index(), J.Segment(0xE1, J.SIG_XMP + data, -1, "XMP"))

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        jf = J.JpegFile(path)
        out = {"jpeg_compressed_data": jf.payload_sha256()}
        if ctx.scratch.get("jpeg_trailer_removed"):
            return out
        data, layout, items = _jpeg_trailer(jf)
        out.update(EM.item_hashes(items, ctx))
        other = b"".join(data[s:e] for kind, s, e in layout if kind == "other")
        if other:
            out["data_after_image_other"] = hashlib.sha256(other).hexdigest()
        return out

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        jf = J.JpegFile(path)
        data, layout, items = _jpeg_trailer(jf)
        base = jf.trailer_range[0]
        it = iter(items)
        placed = [(next(it), base + s) for kind, s, _e in layout if kind in ("jpeg", "mp4")]
        # the coded data of the main image and of every embedded picture / video; their metadata is searched
        return [jf.image_range] + EM.item_exclusions(placed) + \
            [(base + s, base + e) for kind, s, e in layout if kind == "other"]

    def addable_fields(self):
        return list(XMP_ADDABLE) + [("segment", "JPEG:Comment", "Comment (JPEG COM segment)")] + list(EXIF_ADDABLE)


# =============================================================================== PNG
def _png_time(data: bytes) -> str:
    if len(data) != 7:
        return data.hex()
    y, mo, d, h, mi, s = struct.unpack(">HBBBBB", data)
    return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}Z"


class PngAdapter(Adapter):
    name = "PNG / APNG (native chunks, in-place EXIF)"
    kind = "image"
    extensions = (".png", ".apng")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "compressed payload hash + pixels"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        pf = P.PngFile(path)
        insp.warnings += pf.warnings
        has_et = _et_fields(path, insp, ctx)
        xmp_done = False
        idat_run = None
        for c in pf.chunks:
            if c.type in P.LAZY_CHUNKS:
                if idat_run is None or c.type != b"IDAT":
                    idat_run = StructNode(f"{c.name} (image data)", c.offset, 0, "compressed image data (never modified)")
                    insp.structure.append(idat_run)
                idat_run.size += c.size
                continue
            txt = c.text()
            insp.structure.append(StructNode(c.name, c.offset, c.size, txt["keyword"] if txt else ""))
            loc = f"{c.name} chunk @ {c.offset}"
            key = pf.key(c)
            if c.type in P.PAYLOAD_CHUNKS:
                continue
            if txt is not None:
                kw = txt["keyword"]
                if kw == P.XMP_KEYWORD and not xmp_done:
                    insp.fields += xmp_fields(txt["text"].encode("utf-8", "surrogateescape"), 0,
                                              "iTXt XML:com.adobe.xmp", c.offset, c.size, insp)
                    xmp_done = True
                    continue
                if kw.startswith("Raw profile type"):
                    kind = kw[len("Raw profile type"):].strip().lower()
                    if has_et and kind in ("exif", "app1", "iptc", "8bim"):
                        continue
                    icc = kind in ("icc", "icm")
                    cat = "rendering" if icc else "proprietary"
                    insp.fields.append(MetaField(
                        id=f"chunk:{key}", name=f"PNG:{kw}", value=f"{len(txt['text'])} characters of hex-encoded "
                        f"{kind or 'profile'} data", group="PNG", namespace=c.name, category=cat,
                        sensitivity=classify.sensitivity_for(cat), removable=True, rendering_critical=icc,
                        backend="chunk", location=loc, offset=c.offset, size=c.size, datatype="binary",
                        note="A metadata profile stored as text by ImageMagick-based tools; removable as a whole"))
                    continue
                cat = classify.classify_name(kw)
                insp.fields.append(MetaField(
                    id=f"chunk:{key}", name=f"PNG:{kw}", value=txt["text"], group="PNG", namespace=c.name,
                    category=cat, sensitivity=classify.sensitivity_for(cat), removable=True, editable=True,
                    backend="chunk", location=loc, offset=c.offset, size=c.size,
                    datatype=classify.guess_datatype(kw, txt["text"])))
            elif c.type == b"tIME":
                insp.fields.append(MetaField(
                    id=f"chunk:{key}", name="PNG:ModifyDate (tIME)", value=_png_time(c.data), group="PNG",
                    category="timestamp", sensitivity="medium", removable=True, editable=True, backend="chunk",
                    location=loc, offset=c.offset, size=c.size, datatype="date"))
            elif c.type == b"eXIf":
                if not has_et:
                    insp.fields.append(_block(f"chunk:{key}", "EXIF block (eXIf)", f"{c.size} bytes", "device", loc,
                                              c.offset, c.size, backend="chunk"))
            elif c.type in P.RENDERING_CHUNKS:
                label = {b"iCCP": "ICC colour profile", b"gAMA": "Gamma", b"cHRM": "Chromaticities",
                         b"sRGB": "sRGB rendering intent", b"pHYs": "Pixel density"}.get(c.type, c.name)
                insp.fields.append(_block(f"chunk:{key}", f"PNG:{label} ({c.name})", f"{len(c.data)} bytes",
                                          "rendering", loc, c.offset, c.size, backend="chunk",
                                          rendering_critical=True,
                                          note="Affects how the image is displayed; removal can change its appearance"))
            elif c.type[0] & 0x20:    # ancillary, unknown to us
                prov = c.type == b"caBX"
                if prov:
                    insp.provenance.append("C2PA Content Credentials (caBX chunk). Editing invalidates the signature.")
                insp.fields.append(_block(f"chunk:{key}", f"PNG:{c.name} chunk",
                                          f"{len(c.data)} bytes: {printable_preview(c.data, 80)}",
                                          "provenance" if prov else "proprietary", loc, c.offset, c.size,
                                          backend="chunk"))
        if pf.trailer_size:
            insp.fields.append(_block("chunk:trailer", "Data after IEND", f"{pf.trailer_size} bytes: "
                                      f"{printable_preview(pf.trailer_head(), 80)}", "proprietary", "after IEND",
                                      pf.trailer_offset, pf.trailer_size, backend="chunk"))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        pf = P.PngFile(src)
        doomed = []
        resolved = [(op, pf.by_key(op.field_id[6:])) for op in ops
                    if op.field_id.startswith("chunk:") and op.field_id != "chunk:trailer"]
        for op in ops:
            if op.field_id == "chunk:trailer" and op.action == REMOVE:
                pf.keep_trailer = False
            elif op.action == ADD and op.backend == "chunk":
                kw = op.name.split(":", 1)[-1].strip()
                if not kw or len(kw) > 79:
                    res.problems.append("PNG text keyword must be 1-79 characters")
                else:
                    pf.insert_before_idat(P.make_text_chunk(kw, op.value))
        for op, chunk in resolved:
            if chunk is None:
                res.problems.append(f"Chunk not found: {op.field_id}")
            elif chunk.type in P.PAYLOAD_CHUNKS:
                res.problems.append(f"{chunk.name} is image data and is never modified")
            elif op.action == REMOVE:
                doomed.append(chunk)
            elif op.action == EDIT:
                try:
                    if chunk.type == b"tIME":
                        dt = datetime.fromisoformat(op.value.strip().replace("Z", "+00:00"))
                        chunk.data = struct.pack(">HBBBBB", dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
                    else:
                        chunk.set_text(op.value)
                except (UnsupportedOperation, ValueError) as exc:
                    res.problems.append(f"{op.field_id}: {exc}")
        pf.chunks = [c for c in pf.chunks if not any(c is d for d in doomed)]
        handled: set[str] = set()
        exif = next((c for c in pf.chunks if c.type == b"eXIf"), None)
        new, handled = _exif_in_place(exif.data if exif else None, 0, insp, ops, res)
        if exif is not None and new is None:
            pf.chunks = [c for c in pf.chunks if c is not exif]
        elif exif is not None:
            exif.data, exif.length = new, len(new)
        elif new is not None:
            pf.insert_before_idat(P.Chunk(b"eXIf", new, -1))
        xmp_chunk = next((c for c in pf.chunks if (c.text() or {}).get("keyword") == P.XMP_KEYWORD), None)
        packet = xmp_chunk.text()["text"].encode("utf-8", "surrogateescape") if xmp_chunk else None
        new_packet, problems, changed = process_xmp(packet, ops, 0)
        res.problems += problems
        if changed:
            if new_packet is None:
                pf.chunks = [c for c in pf.chunks if c is not xmp_chunk]
            elif xmp_chunk is not None:
                xmp_chunk.data = P.make_xmp_chunk(new_packet).data
            else:
                pf.insert_before_idat(P.make_xmp_chunk(new_packet))
        pf.write(dst)
        run_exiftool_stage(dst, insp, remaining_ops(ops, handled), res, ctx)
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"png_image_chunks": P.PngFile(path).payload_sha256()}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return [(c.offset, c.offset + c.size) for c in P.PngFile(path).chunks if c.data is None]

    def addable_fields(self):
        text = [("chunk", f"PNG:{k}", f"{k} (PNG text chunk)") for k in
                ("Title", "Author", "Description", "Copyright", "Creation Time", "Software", "Comment", "Source")]
        return list(XMP_ADDABLE) + text + list(EXIF_ADDABLE)


# ============================================================================== WebP
class WebpAdapter(Adapter):
    name = "WebP (native RIFF chunks, in-place EXIF)"
    kind = "image"
    extensions = (".webp",)
    capabilities = {"inspect": "full", "remove": "full", "edit": "full", "native": "yes",
                    "lossless": "yes", "verify": "bitstream hash + pixels"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        wf = W.WebpFile(path)
        has_et = _et_fields(path, insp, ctx)
        for c in wf.chunks:
            payload = c.type in W.PAYLOAD_CHUNKS
            insp.structure.append(StructNode(c.name, c.offset, c.size,
                                             "image bitstream (never modified)" if payload else ""))
            loc = f"{c.name.strip()} chunk @ {c.offset}"
            key = wf.key(c)
            if payload or c.type == b"VP8X":
                continue
            if c.type == b"XMP ":
                insp.fields += xmp_fields(c.data, 0, "RIFF 'XMP ' chunk", c.offset, c.size, insp)
            elif c.type == b"EXIF":
                if not has_et:
                    insp.fields.append(_block(f"chunk:{key}", "EXIF block", f"{c.size} bytes", "device", loc,
                                              c.offset, c.size, backend="chunk"))
            elif c.type == b"ICCP":
                insp.fields.append(_block(f"chunk:{key}", "ICC colour profile (ICCP)", f"{len(c.data)} bytes",
                                          "rendering", loc, c.offset, c.size, backend="chunk", rendering_critical=True,
                                          note="Defines how colours are displayed; removal can change appearance"))
            else:
                insp.fields.append(_block(f"chunk:{key}", f"RIFF:{c.name.strip()} chunk",
                                          f"{len(c.data)} bytes: {printable_preview(c.data, 80)}", "proprietary",
                                          loc, c.offset, c.size, backend="chunk"))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        wf = W.WebpFile(src)
        doomed = []
        for op in ops:
            if not op.field_id.startswith("chunk:"):
                continue
            chunk = wf.by_key(op.field_id[6:])
            if chunk is None:
                res.problems.append(f"Chunk not found: {op.field_id}")
            elif chunk.type in W.PAYLOAD_CHUNKS or chunk.type == b"VP8X":
                res.problems.append(f"{chunk.name} is image data and is never modified")
            elif op.action == REMOVE:
                doomed.append(chunk)
            else:
                res.problems.append(f"{op.field_id} can only be removed")
        wf.chunks = [c for c in wf.chunks if not any(c is d for d in doomed)]
        handled: set[str] = set()
        exif = wf.find(b"EXIF")
        base = len(J.SIG_EXIF) if exif is not None and exif.data.startswith(J.SIG_EXIF) else 0
        new, handled = _exif_in_place(exif.data if exif else None, base, insp, ops, res)
        if exif is not None and new is None:
            wf.chunks = [c for c in wf.chunks if c is not exif]
        elif exif is not None:
            exif.data = new
        elif new is not None:
            if wf.vp8x is None:
                res.notes.append("Simple WebP upgraded to the extended (VP8X) layout to hold metadata; "
                                 "the image bitstream is unchanged")
            wf.set_chunk(b"EXIF", new)
        xmp_chunk = wf.find(b"XMP ")
        new_packet, problems, changed = process_xmp(xmp_chunk.data if xmp_chunk else None, ops, 0)
        res.problems += problems
        if changed:
            if new_packet is None:
                wf.chunks = [c for c in wf.chunks if c is not xmp_chunk]
            else:
                if wf.vp8x is None:
                    res.notes.append("Simple WebP upgraded to the extended (VP8X) layout to hold metadata; "
                                     "the image bitstream is unchanged")
                wf.set_chunk(b"XMP ", new_packet)
        wf.write(dst)
        run_exiftool_stage(dst, insp, remaining_ops(ops, handled), res, ctx)
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"webp_bitstream": W.WebpFile(path).payload_sha256()}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return [(c.offset, c.offset + c.size) for c in W.WebpFile(path).chunks if c.data is None]

    def addable_fields(self):
        return list(XMP_ADDABLE) + list(EXIF_ADDABLE)


# =============================================================================== GIF
class GifAdapter(Adapter):
    name = "GIF (native blocks)"
    kind = "image"
    extensions = (".gif",)
    capabilities = {"inspect": "full", "remove": "full", "edit": "comments, XMP", "native": "yes",
                    "lossless": "yes", "verify": "image block hash + decoded frames"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        gf = G.GifFile(path)
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        xmp_done = False
        images = 0
        for b in gf.blocks:
            key = gf.key(b)
            loc = f"{b.kind} block @ {b.offset}"
            if b.kind == "image":
                images += 1
                continue
            insp.structure.append(StructNode(b.kind + (f" {b.app.decode('latin-1')}" if b.app else ""), b.offset, b.size))
            if b.kind == "comment":
                insp.fields.append(_block(f"gif:{key}", "GIF comment", b.text.decode("utf-8", "replace"), "description",
                                          loc, b.offset, b.size, backend="gif", editable=True, datatype="text",
                                          group="GIF"))
            elif b.kind == "xmp":
                if not xmp_done:
                    insp.fields += xmp_fields(b.text, 0, "application extension 'XMP DataXMP'", b.offset, b.size, insp)
                    xmp_done = True
                else:
                    insp.fields.append(_block(f"gif:{key}", "Additional XMP block", f"{b.size} bytes", "proprietary",
                                              loc, b.offset, b.size, backend="gif"))
            elif b.kind == "app" and b.app not in G.ANIM_APPS:
                icc = b.app.startswith(b"ICCRGBG1")
                insp.fields.append(_block(f"gif:{key}", f"Application extension {b.app.decode('latin-1')}",
                                          f"{b.size} bytes", "rendering" if icc else "proprietary", loc, b.offset,
                                          b.size, backend="gif", rendering_critical=icc))
            elif b.kind == "other":
                insp.fields.append(_block(f"gif:{key}", "Unknown extension block", f"{b.size} bytes", "proprietary",
                                          loc, b.offset, b.size, backend="gif"))
        insp.structure.append(StructNode(f"{images} image block(s)", None, None, "compressed frames (never modified)"))
        if gf.trailer_size:
            insp.fields.append(_block("gif:trailer", "Data after the GIF trailer", f"{gf.trailer_size} bytes",
                                      "proprietary", "after trailer", gf.trailer_range[0], gf.trailer_size,
                                      backend="gif"))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        gf = G.GifFile(src)
        resolved = [(op, gf.by_key(op.field_id[4:])) for op in ops
                    if op.field_id.startswith("gif:") and op.field_id != "gif:trailer"]
        doomed = []
        for op in ops:
            if op.field_id == "gif:trailer" and op.action == REMOVE:
                gf.keep_trailer = False
            elif op.action == ADD and op.backend == "gif":
                gf.insert_metadata(G.make_comment(op.value.encode("utf-8")))
        for op, block in resolved:
            if block is None:
                res.problems.append(f"Block not found: {op.field_id}")
            elif gf.is_payload(block):
                res.problems.append("Image and animation blocks are never modified")
            elif op.action == REMOVE:
                doomed.append(block)
            elif op.action == EDIT and block.kind == "comment":
                block.data = G.make_comment(op.value.encode("utf-8")).data
            else:
                res.problems.append(f"{op.field_id} can only be removed")
        gf.blocks = [b for b in gf.blocks if not any(b is d for d in doomed)]
        xmp = next((b for b in gf.blocks if b.kind == "xmp"), None)
        new_packet, problems, changed = process_xmp(xmp.text if xmp else None, ops, 0)
        res.problems += problems
        if changed:
            if new_packet is None:
                gf.blocks = [b for b in gf.blocks if b is not xmp]
            elif xmp is not None:
                xmp.data = G.make_xmp(new_packet).data
            else:
                gf.insert_metadata(G.make_xmp(new_packet))
        gf.write(dst)
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        return {"gif_image_blocks": G.GifFile(path).payload_sha256()}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return [(b.offset, b.offset + b.size) for b in G.GifFile(path).blocks if b.kind == "image"]

    def addable_fields(self):
        return list(XMP_ADDABLE) + [("gif", "GIF:Comment", "Comment (GIF comment extension)")]


# =============================================================================== PSD
class PsdAdapter(Adapter):
    name = "Photoshop PSD / PSB (native image resources, in-place EXIF)"
    kind = "image"
    extensions = (".psd", ".psb")
    capabilities = {"inspect": "full", "remove": "full", "edit": "full (XMP, EXIF and IPTC native)",
                    "native": "yes", "lossless": "yes", "verify": "layer + image data hash, decoded pixels"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        pf = G.PsdFile(path)
        has_et = _et_fields(path, insp, ctx, {"EXIF", "MakerNotes", "IPTC"})
        insp.structure = [StructNode("header + colour mode data", 0, pf.res_start,
                                     f"{pf.width}x{pf.height}, {pf.channels} channels, {pf.depth} bit"),
                          StructNode("image resources", pf.res_start, pf.res_end - pf.res_start,
                                     f"{len(pf.resources)} resources")]
        for r in pf.resources:
            label = G.RES_NAMES.get(r.id, "Resource")
            insp.structure[1].children.append(StructNode(f"0x{r.id:04X} {label}", r.offset, r.size))
            key = pf.key(r)
            loc = f"image resource 0x{r.id:04X} @ {r.offset}"
            if r.id == G.RES_XMP:
                insp.fields += xmp_fields(r.data, 0, "image resource 0x0424 (XMP)", r.offset, r.size, insp)
                continue
            if r.id in (G.RES_EXIF, G.RES_IPTC) and has_et:
                continue
            rendering = r.id in G.RES_RENDERING
            cat = "rendering" if rendering else G.RES_CATEGORY.get(r.id, "proprietary" if r.id >= 0x0FA0 else "technical")
            text = printable_preview(r.data[:2048], 90)
            insp.fields.append(_block(f"res:{key}", f"Photoshop:{label} (0x{r.id:04X})",
                                      f"{len(r.data)} bytes" + (f": {text}" if text else ""), cat, loc, r.offset,
                                      r.size, backend="resource", group="Photoshop", rendering_critical=rendering,
                                      note="Document state used by Photoshop (kept by default)" if cat == "technical" else ""))
        insp.structure.append(StructNode("layers, masks and composite image", pf.res_end, pf.size - pf.res_end,
                                         "never modified"))
        if pf.layer_error:
            insp.warnings.append("The layer section of this file has an unexpected layout (" + pf.layer_error + "); "
                                 "smart objects in it could not be listed and are kept as they are.")
        items = self._smart_objects(pf)
        for n, rec in enumerate(pf.linked, 1):
            where = f"smart object {n} ({rec.kind.decode('latin-1')} record in the layer section)"
            if rec.name:
                insp.fields.append(MetaField(
                    id=f"psd:/smartobject-{n}/name", name=f"SmartObject{n}:OriginalFileName", value=rec.name,
                    group="Photoshop", category="path", sensitivity=classify.sensitivity_for("path"), removable=True,
                    editable=True, backend="psd", location=where,
                    note="Name of the file that was placed as a smart object"))
            seen: dict[str, int] = {}
            for key, _off, _size, text in rec.texts or []:
                k = seen.get(key, 0) + 1
                seen[key] = k
                if not text.strip():
                    continue
                insp.fields.append(MetaField(
                    id=f"psd:/smartobject-{n}/text:{key}" + (f"#{k}" if k > 1 else ""),
                    name=f"SmartObject{n}:{key}", value=text, group="Photoshop",
                    category="path" if ("ath" in key or "\\" in text or "/" in text) else classify.classify_name(key),
                    sensitivity="high", removable=True, backend="psd", location=where,
                    note="Text stored with the smart object (for a linked file: where it is on the author's "
                         "computer). Removing overwrites it with spaces; a linked file then has to be relinked."))
        if items:
            insp.warnings.append(f"{len(items)} file(s) are embedded in smart objects. Their own metadata is listed "
                                 "per item and can be removed or edited like any other field.")
            EM.inspect_items([i for i, _rec in items], insp, ctx)

    @staticmethod
    def _smart_objects(pf: "G.PsdFile") -> list[tuple[EM.EmbeddedItem, "G.LinkedFile"]]:
        types = {b"8BPB": ".psb", b"8BPS": ".psd", b"JPEG": ".jpg", b"png ": ".png", b"PNGf": ".png", b"TIFF": ".tif",
                 b"GIFf": ".gif"}
        out = []
        for n, rec in enumerate(pf.linked, 1):
            if not rec.data_len:
                continue
            ext = os.path.splitext(rec.name)[1].lower() or types.get(rec.file_type, "")
            out.append((EM.EmbeddedItem(f"smartobject[{n}]", f"Smart object {n}", pf.linked_data(rec), ext), rec))
        return out

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult()
        pf = G.PsdFile(src)
        doomed = []
        for op in ops:
            if not op.field_id.startswith("res:"):
                continue
            r = pf.by_key(op.field_id[4:])
            if r is None:
                res.problems.append(f"Resource not found: {op.field_id}")
            elif op.action == REMOVE:
                doomed.append(r)
            else:
                res.problems.append(f"{op.field_id} can only be removed")
        pf.resources = [r for r in pf.resources if not any(r is d for d in doomed)]
        handled: set[str] = set()
        exif = pf.find(G.RES_EXIF)
        new, handled = _exif_in_place(exif.data if exif else None, 0, insp, ops, res)
        if exif is not None and new is None:
            pf.resources = [r for r in pf.resources if r is not exif]
        elif exif is not None:
            exif.data = new
        elif new is not None:
            pf.resources.append(G.Resource(G.RES_EXIF, b"", new))
        for op in ops:
            m = re.match(r"psd:/smartobject-(\d+)/(name|text:(.+?))(?:#(\d+))?$", op.field_id)
            if not m:
                continue
            n = int(m.group(1)) - 1
            if n >= len(pf.linked):
                res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            rec = pf.linked[n]
            if m.group(2) == "name":
                rec.new_name = "" if op.action == REMOVE else op.value
            elif op.action != REMOVE:
                res.problems.append(f"{op.field_id} can only be removed")
            else:
                same = [t for t in rec.texts or [] if t[0] == m.group(3)]
                k = int(m.group(4) or 1) - 1
                if k < len(same):
                    _key, off, size, _text = same[k]
                    rec.patches.append((off, " ".encode("utf-16-be") * (size // 2)))
        items = self._smart_objects(pf)
        changed_items = EM.apply_items([i for i, _rec in items], ops, ctx, res)
        for item, rec in items:
            if item.key in changed_items:
                rec.new_data = changed_items[item.key]
        if any(r.changed for r in pf.linked):
            res.notes.append("Smart-object records rewritten; layer pixels and every other layer block copied unchanged")
        iptc = pf.find(G.RES_IPTC)
        new_iptc, done, changed = IP.apply(iptc.data if iptc else None, ops, insp.field_map())
        handled |= done
        if changed:
            if new_iptc is None:
                pf.resources = [r for r in pf.resources if r is not iptc]
            elif iptc is not None:
                iptc.data = new_iptc
            else:
                pf.resources.append(G.Resource(G.RES_IPTC, b"", new_iptc))
            res.notes.append("IPTC datasets edited natively")
        xmp = pf.find(G.RES_XMP)
        new_packet, problems, changed = process_xmp(xmp.data if xmp else None, ops, 0)
        res.problems += problems
        if changed:
            if new_packet is None:
                pf.resources = [r for r in pf.resources if r is not xmp]
            elif xmp is not None:
                xmp.data = new_packet
            else:
                pf.resources.append(G.Resource(G.RES_XMP, b"", new_packet))
        pf.write(dst)
        run_exiftool_stage(dst, insp, remaining_ops(ops, handled), res, ctx)
        return res

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        pf = G.PsdFile(path)
        out = {"psd_layers_and_image": pf.payload_sha256()}
        if pf.linked:
            out["smart_object_records"] = pf.links_digest()
            out.update(EM.item_hashes([i for i, _rec in self._smart_objects(pf)], ctx))
        return out

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        pf = G.PsdFile(path)
        if not pf.linked:
            return [(pf.res_end, pf.size)]
        # layer pixels are skipped; smart-object records are searched, except the coded data of embedded files
        blocks = sorted({id(r.block): r.block for r in pf.linked}.values(), key=lambda b: b.offset)
        out, cur = [], pf.res_end
        for b in blocks:
            out.append((cur, b.offset))
            cur = b.next
        out.append((cur, pf.size))
        placed = [(item, rec.data_off) for item, rec in self._smart_objects(pf)]
        return [r for r in out if r[1] > r[0]] + EM.item_exclusions(placed)

    def addable_fields(self):
        return list(XMP_ADDABLE) + list(EXIF_ADDABLE)
