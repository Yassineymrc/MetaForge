"""Adapters for formats without a native MetaForge container module.

* ExifToolAdapter - TIFF, HEIC/HEIF, AVIF, GIF, DNG, PSD, camera RAW, BMP ...
  Metadata is rewritten by ExifTool (no re-encoding). XMP is still edited by MetaForge's
  own XMP engine and written back as a verbatim block.
* RemuxAdapter - MKV, WebM, AVI, WMV, MPEG, MTS, MXF: no in-place writer exists, so
  changes require an explicit FFmpeg stream-copy remux (Strategy 3).
"""
from __future__ import annotations

import os
import shutil

from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, STRAT_NATIVE, STRAT_REMUX, ApplyResult, Context, Inspection,
                             MalformedFile, MetaField, Operation, StructNode, UnsupportedOperation)
from app.formats.base import (Adapter, EXIF_ADDABLE, XMP_ADDABLE, exif_stage, exiftool_fields, process_xmp,
                              remaining_ops, run_exiftool_stage, xmp_fields)
from app.containers import rawfiles as RW
from app.inspectors import exiftool, ffprobe
from app.utilities import tools

STRUCTURAL_G0 = {"JFIF", "PNG", "RIFF", "ICC_Profile", "APP14", "Matroska", "MPEG", "M2TS", "ASF", "MXF",
                 "QuickTime", "BMP", "GIF", "H264", "AC3", "Meta", "JPEG", "MPF", "DNG", "Flash"}
READ_ONLY_EXT = {".bmp", ".dib"}
TIFF_BASED = {".tif", ".tiff", ".dng", ".cr2", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".pef", ".srw", ".erf",
              ".3fr", ".iiq", ".mef", ".mos", ".orf", ".rw2"}


class ExifToolAdapter(Adapter):
    name = "ExifTool-backed image formats"
    kind = "image"
    extensions = (".tif", ".tiff", ".bmp", ".dib", ".dng", ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".srf", ".sr2",
                  ".orf", ".rw2", ".raf", ".pef", ".srw", ".erf", ".3fr", ".iiq", ".mef", ".mos",
                  ".x3f", ".crw", ".mrw", ".dcr", ".kdc", ".rwl")
    capabilities = {"inspect": "full", "remove": "ExifTool", "edit": "ExifTool", "native": "no",
                    "lossless": "yes (metadata rewrite)", "verify": "image-data hash / pixels"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        if not exiftool.available():
            raise UnsupportedOperation("ExifTool is required for this format but was not found")
        ext = (insp.real_ext or insp.path).lower().rsplit(".", 1)[-1]
        insp.technical["engine"] = "native EXIF (in place, appended growth) + ExifTool" if "." + ext in TIFF_BASED \
            else "native EXIF / XMP in place + ExifTool" if ext in ("cr3", "raf") else "ExifTool"
        insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
        read_only = "." + ext in READ_ONLY_EXT
        # in a TIFF-family file the second directory is a thumbnail only when it holds a JPEG thumbnail;
        # otherwise it is a page or a RAW image directory and its structure is protected
        page = "." + ext in TIFF_BASED and any(k.startswith("EXIF:IFD1:") for k in insp.exiftool) \
            and "EXIF:IFD1:ThumbnailOffset" not in insp.exiftool
        fields = exiftool_fields(insp.exiftool, hide_g0=set(), protect_g0=STRUCTURAL_G0,
                                 protect_all=read_only, ids=exiftool.tag_ids(path), ifd1_is_image=page)
        if any(k.startswith("ICC_Profile:") for k in insp.exiftool):
            insp.fields.append(MetaField(
                id="et-block:ICC_Profile", name="ICC colour profile", value="embedded profile", group="ICC_Profile",
                category="rendering", rendering_critical=True, removable=not read_only, backend="exiftool-block",
                location="ICC_Profile", datatype="binary",
                note="Defines how colours are displayed; removal can change the image's appearance"))
            fields = [f for f in fields if f.group != "ICC_Profile"]
        insp.fields += fields
        if any(k.startswith("JUMBF:") for k in insp.exiftool):
            insp.provenance.append("JUMBF / C2PA Content Credentials detected. Editing invalidates the signature.")
        packet = exiftool.read_xmp_packet(path)
        if packet:
            xf = xmp_fields(packet, 0, "XMP (via ExifTool block transfer)", None, len(packet), insp)
            if read_only:
                for f in xf:
                    f.protected, f.removable, f.editable = True, False, False
            insp.fields += xf
        if read_only:
            insp.warnings.append("This format is inspect-only: no lossless metadata writer is available for it")
        insp.structure = [StructNode(g, None, None, f"{n} tag(s)") for g, n in
                          sorted(self._group_counts(insp.exiftool).items())]

    @staticmethod
    def _group_counts(tags: dict[str, str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for k in tags:
            g = ":".join(k.split(":")[:2])
            out[g] = out.get(g, 0) + 1
        return out

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult(strategy=STRAT_NATIVE)
        shutil.copyfile(src, dst)
        handled: set[str] = set()
        ext = (insp.real_ext or "").lower()
        # first engine: remove / overwrite EXIF entries where they are, so nothing in the file moves
        #   plain TIFF and DNG   may grow freely: longer values, new tags and new EXIF / GPS directories are appended
        #                        to the end of the file
        #   TIFF-based RAW       directories keep their place and size (proprietary readers may rely on the layout);
        #                        values that no longer fit are appended to the end of the file
        #   CR3, RAF             the EXIF blocks sit inside other structures and are only changed where they are
        plain = ext in (".tif", ".tiff", ".dng")
        try:
            blocks = [(0, None, "IFD0")] if ext in TIFF_BASED else RW.cr3_blocks(dst) if ext == ".cr3" else []
            if ext == ".raf":
                at = RW.raf_exif(dst)
                blocks = [(at[0], at[1], "IFD0")] if at else []
        except (OSError, MalformedFile):
            blocks = []
        try:
            import mmap
            grown = False
            for base, limit, root in blocks:
                with open(dst, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                    st = exif_stage(mm, base, insp, remaining_ops(ops, handled), limit=limit,
                                    grow=ext in TIFF_BASED, tiff_iptc=plain, root=root, pin=not plain)
                # appended data first, pointers to it second: an interrupted write never leaves a pointer to nothing
                if st.tail:
                    with open(dst, "ab") as f:
                        f.write(st.tail)
                if st.patches:
                    with open(dst, "r+b") as f:
                        for pos, blob in st.patches:
                            f.seek(pos)
                            f.write(blob)
                handled |= st.handled
                grown = grown or bool(st.tail)
            if grown:
                res.notes.append("EXIF edited natively: nothing in the file moved, new or longer values were "
                                 "appended to its end")
            elif handled:
                res.notes.append("EXIF tags removed / overwritten in place (no data moved, offsets untouched)")
        except (OSError, ValueError):
            shutil.copyfile(src, dst)       # start again from the untouched source for the next engine
            handled = set()
        ops = remaining_ops(ops, handled)
        packet = exiftool.read_xmp_packet(src)
        new_packet, problems, changed = process_xmp(packet, ops, 0)
        res.problems += problems
        if changed and not (ext == ".cr3" and self._cr3_xmp(dst, new_packet, res)):
            ok, text = exiftool.write_xmp_block(dst, new_packet)
            if not ok:
                res.problems.append("ExifTool could not write the XMP block: " + text[:300])
            res.notes.append("XMP edited by MetaForge and stored verbatim through ExifTool")
        if any(op.field_id == "et-block:ICC_Profile" and op.action == REMOVE for op in ops):
            ok, text = exiftool.write_tags(dst, ["-ICC_Profile:all="], cancel=ctx.cancel)
            if not ok:
                res.problems.append("ExifTool could not remove the ICC profile: " + text[:300])
        notes = len(res.notes)
        run_exiftool_stage(dst, insp, ops, res, ctx)
        if len(res.notes) > notes or changed:
            res.notes.append("Remaining changes were written by ExifTool; image data is not re-encoded")
        return res

    @staticmethod
    def _cr3_xmp(dst: str, packet, res: ApplyResult) -> bool:
        """Replace or remove the XMP packet of a CR3 file inside its box (Canon reserves room in it)."""
        try:
            at = RW.cr3_xmp(dst)
        except (OSError, MalformedFile):
            return False
        if at is None:
            return False
        box, start, room = at
        with open(dst, "r+b") as f:
            if packet is None:
                f.seek(box + 4)
                f.write(b"free")            # the box becomes unused space of the same size: nothing moves
                f.seek(box + 8)
                f.write(bytes(start - box - 8 + room))
                res.notes.append("XMP box turned into free space of the same size (nothing in the file moved)")
                return True
            fitted = RW.fit_packet(packet, room)
            if fitted is None:
                return False
            f.seek(start)
            f.write(fitted)
        res.notes.append("XMP packet rewritten inside its box (nothing in the file moved)")
        return True

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        out = {}
        h = exiftool.image_data_hash(path, cancel=ctx.cancel)
        if h:
            out["exiftool_image_data"] = h
        # the raw sensor data of CR3 and RAF files is also hashed without ExifTool
        with open(path, "rb") as f:
            head = f.read(16)
        try:
            own = RW.cr3_media_hash(path, ctx.cancel) if head[4:12] == b"ftypcrx " else \
                RW.raf_media_hash(path, ctx.cancel) if head.startswith(RW.RAF_MAGIC) else None
        except MalformedFile:
            own = None
        if own:
            out["raw_image_data"] = own
        return out

    def addable_fields(self):
        return list(XMP_ADDABLE) + list(EXIF_ADDABLE)


MUXERS = {"matroska": "matroska", "webm": "webm", "avi": "avi", "asf": "asf", "mpegts": "mpegts",
          "mpeg": "vob", "mxf": "mxf"}
EXT_MUXERS = {".mkv": "matroska", ".mka": "matroska", ".webm": "webm", ".avi": "avi", ".wmv": "asf",
              ".asf": "asf", ".wma": "asf", ".mts": "mpegts", ".m2ts": "mpegts", ".ts": "mpegts",
              ".mpg": "vob", ".mpeg": "vob", ".vob": "vob", ".mxf": "mxf", ".flv": "flv", ".ogv": "ogg",
              ".ogg": "ogg"}


class RemuxAdapter(Adapter):
    name = "FFmpeg stream-copy remux (optional engine, not used by any built-in format)"
    kind = "video"
    extensions = ()
    capabilities = {"inspect": "full (ExifTool + FFprobe)", "remove": "remux only", "edit": "container tags, remux only",
                    "native": "no", "lossless": "stream copy", "verify": "stream hash"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
            info = exiftool_fields(insp.exiftool, hide_g0=set(), protect_g0=set(), protect_all=True)
            for f in info:
                f.note = "Reported by ExifTool (inspect only for this container)"
            insp.fields += info
        if not ffprobe.available():
            raise UnsupportedOperation("FFmpeg/FFprobe are required for this format but were not found")
        p = ffprobe.probe(path, cancel=ctx.cancel)
        insp.technical["_probe_tags"] = True

        def add(scope: str, label: str, tags: dict) -> None:
            for k, v in (tags or {}).items():
                cat = classify.classify_name(k)
                insp.fields.append(MetaField(
                    id=f"ffmeta:{scope}:{k}", name=f"{label}:{k}", value=str(v), group="Container tags",
                    namespace=label, category=cat, sensitivity=classify.sensitivity_for(cat), removable=True,
                    editable=True, backend="ffmeta", location=label,
                    datatype=classify.guess_datatype(k, str(v)),
                    note="Changing this requires an FFmpeg stream-copy remux (Strategy 3)"))
        add("format", "Format", p.get("format", {}).get("tags"))
        for s in p.get("streams", []):
            add(f"stream:{s.get('index')}", f"Stream{s.get('index')}", s.get("tags"))
        insp.structure = [StructNode(f"stream {s.get('index')}: {s.get('codec_type')} / {s.get('codec_name')}")
                          for s in p.get("streams", [])]
        insp.warnings.append("No native in-place writer exists for this container. Changes need an explicit, "
                             "lossless FFmpeg stream-copy remux, which rebuilds the container layout.")

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        if not ctx.allow_remux:
            raise UnsupportedOperation(
                "This container can only be modified by an FFmpeg stream-copy remux, which rebuilds the container "
                "(streams are copied, not re-encoded). Enable 'Allow lossless FFmpeg remux' to proceed.")
        exe = tools.require_tool("ffmpeg")
        ext = insp.real_ext or ("." + src.lower().rsplit(".", 1)[-1])
        probe = ffprobe.probe(src)
        fmt_names = (probe.get("format", {}).get("format_name") or "").split(",")
        muxer = EXT_MUXERS.get(ext) or next((MUXERS[n] for n in fmt_names if n in MUXERS), None)
        if not muxer:
            raise UnsupportedOperation("No suitable muxer for this container")
        args = [exe, "-v", "error", "-nostdin", "-y", "-i", "file:" + tools.safe_path(src), "-map", "0",
                "-c", "copy", "-map_metadata", "0", "-map_chapters", "0",
                "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact"]
        for op in ops:
            if op.action == ADD and op.backend == "ffmeta":
                key = op.name.split(":")[-1]
                if not key or "=" in key:
                    raise UnsupportedOperation(f"Invalid tag name '{op.name}'")
                args += ["-metadata", f"{key}={op.value}"]
                continue
            if not op.field_id.startswith("ffmeta:"):
                continue
            parts = op.field_id.split(":")
            value = "" if op.action == REMOVE else op.value
            if parts[1] == "format":
                args += ["-metadata", f"{':'.join(parts[2:])}={value}"]
            else:
                args += [f"-metadata:s:{int(parts[2])}", f"{':'.join(parts[3:])}={value}"]
        args += ["-f", muxer, "file:" + tools.safe_path(dst)]
        ctx.report("FFmpeg stream-copy remux")
        res = tools.run(args, timeout=tools.LONG_TIMEOUT, cancel=ctx.cancel)
        err = res.stderr.decode("utf-8", "replace").strip()
        out = ApplyResult(strategy=STRAT_REMUX)
        if res.returncode != 0:
            raise UnsupportedOperation("FFmpeg remux failed: " + err[:600])
        if err:
            out.notes.append("FFmpeg: " + err[:400])
        out.notes.append("Container was rebuilt by FFmpeg with stream copy: layout, muxer identification and "
                         "timestamp representation may differ from the original; streams were not re-encoded")
        return out

    def addable_fields(self):
        return [("ffmeta", f"Format:{k}", f"{k} (container tag)") for k in
                ("title", "comment", "artist", "copyright", "description", "date", "creation_time")]


class ElementaryAdapter(Adapter):
    """Raw H.264 / HEVC elementary streams: there is no container; the only metadata is inside the bitstream."""
    name = "Raw elementary video stream (bitstream encoder information)"
    kind = "video"
    extensions = (".h264", ".264", ".h265", ".265", ".hevc", ".m2v", ".m1v", ".mpv")
    capabilities = {"inspect": "FFprobe + ExifTool + SEI / user data", "remove": "encoder info (in place)",
                    "edit": "encoder info (same length)", "native": "yes", "lossless": "yes",
                    "verify": "decoded frames"}
    HEAD = 8 * 1024 * 1024          # the first access unit is searched within this many bytes

    def _sei(self, path: str, real_ext: str = "") -> list[tuple[int, int, bytes, bytes]]:
        ext = (real_ext or path[path.rfind("."):]).lower()
        codec = "hevc" if ext in (".h265", ".265", ".hevc") else "h264"
        with open(path, "rb") as f:
            head = f.read(self.HEAD)
        if ext in (".m2v", ".m1v", ".mpv"):
            return []
        from app.containers.bitstream import KNOWN_UUIDS
        from app.containers.isobmff import find_annexb_sei
        # the encoder strings and camera records of known writers are handled for the whole stream by the shared
        # bitstream scanner; what is listed here is any other user data in front of the first picture
        return [(off, length, uuid, head[off:off + length]) for off, length, uuid in find_annexb_sei(head, codec)
                if uuid not in KNOWN_UUIDS]

    def bitstream_view(self, path: str):
        from app.containers import bitstream as BS
        from app.formats.base import BitstreamView
        ranges = [(0, os.path.getsize(path))]
        return BitstreamView(ranges, None, BS.has_mpeg_video(path, ranges))

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        import hashlib
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        return {"elementary_stream": h.hexdigest()}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        return [(0, os.path.getsize(path))]

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)
            insp.fields += exiftool_fields(insp.exiftool, hide_g0=set(), protect_g0=set(), protect_all=True)
        insp.warnings.append("This file is a raw video elementary stream without a container. It has no container "
                             "metadata; the only editable item is encoder information stored inside the bitstream.")
        insp.structure = [StructNode("elementary stream", 0, insp.size, "no container")]
        for n, (off, length, uuid, payload) in enumerate(self._sei(path, insp.real_ext), 1):
            text = payload.rstrip(b"\x00")
            printable = bool(text) and all(32 <= c < 127 or c in (9, 10, 13) for c in text)
            insp.fields.append(MetaField(
                id=f"es:/sei[{n}]", name="EncoderInfo (bitstream SEI)",
                value=text.decode("latin-1") if printable else f"(binary user data, {length} bytes, UUID {uuid.hex()})",
                group="Bitstream", category="software", sensitivity="low", removable=True, editable=printable,
                stream_level=True, backend="es", location="first access unit", offset=off, size=length,
                datatype="text" if printable else "binary",
                note="Stored inside the encoded video (user-data SEI message). Overwritten in place with spaces: no "
                     "size changes and the decoded picture is identical, but the stream bytes change, so this is "
                     "only done on explicit request and verified by comparing decoded frames."))

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        from app.containers.isobmff import SEI_BLANK
        found = self._sei(src, insp.real_ext)
        res = ApplyResult(strategy=STRAT_NATIVE)
        patches: list[tuple[int, bytes]] = []
        for op in ops:
            if not op.field_id.startswith("es:/sei["):
                continue
            n = int(op.field_id[8:-1]) - 1
            if not 0 <= n < len(found):
                res.problems.append(f"Field no longer present: {op.field_id}")
                continue
            off, length, _uuid, payload = found[n]
            keep = len(payload.rstrip(b"\x00"))
            if op.action == REMOVE:
                patches.append((off, bytes([SEI_BLANK]) * keep))
            else:
                new = op.value.encode("latin-1", errors="replace")
                if len(new) > keep or any(c < 32 or c > 126 for c in new):
                    raise UnsupportedOperation(f"Bitstream text can only be replaced by printable ASCII of at most "
                                               f"{keep} characters (the encoded stream cannot change size)")
                patches.append((off, new.ljust(keep, bytes([SEI_BLANK]))))
        if not patches and not any(op.field_id.startswith("bs:/") for op in ops):
            raise UnsupportedOperation("A raw elementary stream has no container metadata to modify")
        shutil.copyfile(src, dst)
        if not patches:
            return res                      # the engine's bitstream stage does the work on this copy
        undo = []
        with open(dst, "r+b") as f:
            for off, data in patches:
                f.seek(off)
                undo.append((off, f.read(len(data))))
                f.seek(off)
                f.write(data)
        ctx.scratch["bs_undo"] = ctx.scratch.get("bs_undo", []) + undo
        res.extra["stream_altered"] = True
        res.notes.append("User data inside the video bitstream was overwritten in place (stream bytes changed, "
                         "decoded frames verified identical)")
        return res

    def addable_fields(self):
        return []
