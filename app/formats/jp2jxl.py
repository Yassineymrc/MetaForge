"""Native adapters for JPEG 2000 (JP2, JPX, raw codestreams) and JPEG XL.

Metadata lives in top-level boxes next to the codestream: XMP, EXIF (a TIFF block), IPTC, JUMBF / C2PA, free-form
XML. Boxes are removed, replaced or added; the codestream box is copied byte for byte. A JPEG XL file that is a
bare codestream is wrapped into the container format (codestream unchanged) when metadata is added to it.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from typing import Optional

from app.containers import boxfile as BF
from app.containers import iptc as IP
from app.containers.boxfile import BoxFile, TopBox
from app.containers.isobmff import printable_preview
from app.core.models import (ADD, REMOVE, STRAT_NATIVE, STRAT_REBUILD, ApplyResult, Cancelled, Context, Inspection,
                             MalformedFile, MetaField, Operation, StructNode, UnsupportedOperation)
from app.formats.base import (Adapter, EXIF_ADDABLE, XMP_ADDABLE, own_field_map, process_xmp, remaining_ops,
                              run_exiftool_stage, xmp_fields)
from app.formats.images import _block, _et_fields, _exif_in_place
from app.inspectors import exiftool

try:                                            # unpacks Brotli-compressed JPEG XL metadata boxes natively
    import brotli                               # (bundled with every release; a source checkout may lack it)
except ImportError:                             # pragma: no cover - depends on the installation
    brotli = None

STRUCTURE = {b"jP  ", b"ftyp", b"jp2h", b"jp2c", b"jpch", b"jplh", b"rreq", b"ftbl", b"cref", b"mdat", b"prfl",
             b"jxll", b"jxlc", b"jxlp", b"jxli", b"JXL ", b"jbrd", b"free", b"skip"}
LABELS = {b"xml ": "XML block", b"jp2i": "Intellectual property (jp2i)", b"uinf": "UUID info (URL)",
          b"asoc": "Association (labels / descriptions)", b"lbl ": "Label", b"jumb": "JUMBF / C2PA Content Credentials",
          b"uuid": "UUID box"}
UUID_NAMES = {BF.UUID_PHOTOSHOP: "Photoshop image resources", BF.UUID_IPTC: "IPTC block", BF.UUID_EXIF: "EXIF block",
              BF.UUID_XMP: "XMP packet"}
PROVENANCE = "JUMBF / C2PA Content Credentials detected. Editing invalidates the signature."


def _exif_base(payload: bytes, jxl: bool) -> int:
    """Offset of the TIFF header inside an EXIF box payload."""
    if jxl:
        return 4 + int.from_bytes(payload[:4], "big") if len(payload) >= 4 else 0
    return 6 if payload.startswith(b"Exif\x00\x00") else 0


class _BoxImage(Adapter):
    kind = "image"
    jxl = False
    codestream: tuple = (b"jp2c",)
    hashed = {b"jp2h", b"jp2c", b"jpch", b"jplh"}

    # -- which box carries what -----------------------------------------------------------------------------
    def _xmp(self, bf: BoxFile) -> Optional[TopBox]:
        return bf.find(b"uuid", BF.UUID_XMP)

    def _exif(self, bf: BoxFile) -> Optional[TopBox]:
        return bf.find(b"uuid", BF.UUID_EXIF)

    def _iptc(self, bf: BoxFile) -> Optional[TopBox]:
        return bf.find(b"uuid", BF.UUID_IPTC)

    def _open(self, path: str) -> Optional[BoxFile]:
        return BoxFile(path)

    def _decode(self, bf: BoxFile, box: TopBox) -> Optional[bytes]:
        """Payload of a metadata box; None when it is compressed and cannot be unpacked here."""
        if box.type != b"brob" or box.data is not None:
            return bf.payload(box)
        raw = bf.payload(box)
        if brotli is not None:
            try:
                return brotli.decompress(raw[4:])
            except brotli.error:
                return None
        if raw[:4] == b"xml " and exiftool.available():
            return exiftool.read_xmp_packet(bf.path)          # ExifTool ships its own Brotli decoder
        return None

    # -- inspect --------------------------------------------------------------------------------------------
    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        bf = self._open(path)
        if bf is None:
            insp.technical["engine"] = "native (bare codestream)"
            insp.structure = [StructNode("bare codestream", 0, insp.size, "no container around it")]
            if not self.jxl:
                self._codestream_fields(path, 0, insp)
            return
        insp.technical["engine"] = "native boxes + native EXIF / IPTC / XMP"
        has_et = _et_fields(path, insp, ctx, {"EXIF", "MakerNotes", "IPTC"})
        xmp, exif, iptc = self._xmp(bf), self._exif(bf), self._iptc(bf)
        first_stream = next((x for x in bf.boxes if x.type in self.codestream), None)
        for b in bf.boxes:
            name = b.type.decode("latin-1")
            inner = b.inner.decode("latin-1")
            insp.structure.append(StructNode(
                f"{name} box" + (f" ({UUID_NAMES.get(b.uuid, b.uuid.hex())})" if b.uuid else "")
                + (f" (compressed '{inner}')" if inner else ""), b.offset, b.size,
                "image data (never modified)" if b.type in self.codestream else ""))
            loc = f"'{name}' box at offset {b.offset}"
            packed = " It is stored Brotli-compressed." if inner else ""
            if b is xmp:
                packet = self._decode(bf, b)
                if packet is not None:
                    insp.fields += xmp_fields(packet, 0, loc + " (XMP)", b.offset, b.size, insp)
                    if inner:
                        insp.warnings.append("The XMP packet is stored compressed; when it is edited it is written "
                                             "back uncompressed (every reader accepts both forms).")
                    continue
            elif b is exif:
                if not has_et:
                    insp.fields.append(_block(f"jbox:{bf.key(b)}", "EXIF block" + (" (compressed)" if inner else ""),
                                              f"{b.payload_size} bytes", "device", loc, b.offset, b.size,
                                              removable=True))
                continue
            elif b is iptc:
                if not has_et:
                    insp.fields.append(_block(f"jbox:{bf.key(b)}", "IPTC block", f"{b.payload_size} bytes", "identity",
                                              loc, b.offset, b.size, removable=True))
                continue
            elif b.type in self.codestream:
                if not self.jxl and b is first_stream:
                    self._codestream_fields(path, b.payload_offset, insp)
                continue
            elif b.type in STRUCTURE:
                continue
            what = inner.encode("latin-1") if inner else b.type
            prov = what == b"jumb"
            label = UUID_NAMES.get(b.uuid) or LABELS.get(what, f"'{what.decode('latin-1')}' box")
            preview = "" if inner else ": " + printable_preview(bf.payload(b, 2048), 90)
            insp.fields.append(_block(
                f"jbox:{bf.key(b)}", label, f"{b.payload_size} bytes{preview}",
                "provenance" if prov else "rights" if what == b"jp2i" else "proprietary", loc, b.offset, b.size,
                removable=True, note=("Removing it invalidates the Content Credentials signature." if prov else
                                      "Removable as a whole.") + packed))
            if prov:
                insp.provenance.append(PROVENANCE)
        if bf.find(b"ftbl") is not None:
            insp.warnings.append("This JPX file stores its image data in fragments addressed by file offsets; "
                                 "changes that alter the size of a box are refused for it.")

    def _codestream_fields(self, path: str, base: int, insp: Inspection) -> None:
        with open(path, "rb") as f:
            f.seek(base)
            head = f.read(1 << 20)
        for n, (off, length, text, value) in enumerate(BF.codestream_comments(head, base), 1):
            insp.fields.append(MetaField(
                id=f"j2k:/com[{n}]", name="Codestream comment (COM)", value=value, group="Bitstream",
                category="software", sensitivity="low", removable=True, editable=text, stream_level=True,
                backend="j2k", location="main header of the JPEG 2000 codestream", offset=off, size=length,
                datatype="text" if text else "binary",
                note="Stored inside the codestream header (usually the encoder's name). Overwritten in place with "
                     "spaces or text of at most the same length; the decoded picture stays identical. Only done on "
                     "explicit request."))

    # -- apply ----------------------------------------------------------------------------------------------
    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        res = ApplyResult(strategy=STRAT_NATIVE)
        bf = self._open(src)
        if bf is None:
            bf = self._wrap(src, ops, res)
            if bf is None:
                shutil.copyfile(src, dst)
                for op in ops:
                    if not op.field_id.startswith("j2k:"):
                        res.problems.append("A bare codestream has no container that could hold metadata"
                                            + (f" ({op.name})" if op.action == ADD else ""))
                self._comments(dst, ops, ctx, res)
                return res
        for op in ops:
            if not op.field_id.startswith("jbox:"):
                continue
            box = bf.by_key(op.field_id[5:])
            if box is None:
                res.problems.append(f"Box not found: {op.field_id}")
            elif op.action == REMOVE:
                box.removed = True
            else:
                res.problems.append(f"{op.field_id} can only be removed")
        handled: set[str] = set()
        # EXIF: tags are changed inside the block by the native engine; the block is replaced as a whole
        exif = self._exif(bf)
        payload = self._decode(bf, exif) if exif is not None else None
        if exif is None or payload is not None:
            base = _exif_base(payload, self.jxl) if payload is not None else 0
            new, done = _exif_in_place(payload, base, insp, ops, res, prefix=bytes(4) if self.jxl else b"")
            handled |= done
            if exif is not None and new is None:
                exif.removed = True
            elif exif is not None and new != payload:
                self._replace(exif, b"Exif", new)
            elif exif is None and new is not None:
                self._add_exif(bf, new)
        # IPTC (JPEG 2000 only)
        if not self.jxl:
            iptc = self._iptc(bf)
            old = bf.payload(iptc) if iptc is not None else None
            new_iptc, done, changed = IP.apply(old, ops, own_field_map(insp))
            handled |= done
            if changed and new_iptc is None:
                iptc.removed = True
            elif changed and iptc is not None:
                iptc.data = new_iptc
            elif changed:
                bf.add(b"uuid", new_iptc, BF.UUID_IPTC, before=self.codestream)
        # XMP
        xmp = self._xmp(bf)
        packet = self._decode(bf, xmp) if xmp is not None else None
        if xmp is None or packet is not None:
            new_packet, problems, changed = process_xmp(packet, ops, 0)
            res.problems += problems
            if changed and new_packet is None:
                if xmp is not None:
                    xmp.removed = True
            elif changed and xmp is not None:
                self._replace(xmp, b"xml ", new_packet)
            elif changed:
                self._add_xmp(bf, new_packet)
                res.notes.append("Created a new XMP box (no toolkit signature written)")
        if bf.changed() and bf.find(b"ftbl") is not None:
            raise UnsupportedOperation("This JPX file addresses its image fragments by file offsets; a change that "
                                       "alters box sizes would break them")
        bf.write(dst, cancel=ctx.cancel)
        if bf.changed():
            res.strategy = STRAT_REBUILD
            res.notes.append("Metadata boxes rewritten; the image codestream was copied byte for byte")
        run_exiftool_stage(dst, insp, [op for op in remaining_ops(ops, handled)
                                       if not op.field_id.startswith(("jbox:", "j2k:", "xmp"))
                                       and not (op.action == ADD and op.backend == "xmp")], res, ctx)
        self._comments(dst, ops, ctx, res)          # last: the undo records refer to positions in the final file
        return res

    def _replace(self, box: TopBox, typ: bytes, data: bytes) -> None:
        if box.type == b"brob":
            box.type, box.inner = typ, b""               # written back uncompressed
        box.data = data

    def _add_exif(self, bf: BoxFile, data: bytes) -> None:
        bf.add(b"uuid", data, BF.UUID_EXIF, before=self.codestream)

    def _add_xmp(self, bf: BoxFile, packet: bytes) -> None:
        bf.add(b"uuid", packet, BF.UUID_XMP, before=self.codestream)

    def _wrap(self, src: str, ops: list[Operation], res: ApplyResult) -> Optional[BoxFile]:
        return None

    def _codestream_start(self, path: str) -> Optional[int]:
        bf = self._open(path)
        if bf is None:
            return 0
        box = next((b for b in bf.boxes if b.type in self.codestream), None)
        return box.payload_offset if box is not None else None

    def _comments(self, dst: str, ops: list[Operation], ctx: Context, res: ApplyResult) -> None:
        wanted = [op for op in ops if op.field_id.startswith("j2k:/com[")]
        if not wanted:
            return
        base = self._codestream_start(dst)
        if base is None or self.jxl:
            res.problems.append("No JPEG 2000 codestream found for the comment operation")
            return
        with open(dst, "rb") as f:
            f.seek(base)
            found = BF.codestream_comments(f.read(1 << 20), base)
        undo = []
        with open(dst, "r+b") as f:
            for op in wanted:
                n = int(op.field_id[9:-1]) - 1
                if not 0 <= n < len(found):
                    res.problems.append(f"Field no longer present: {op.field_id}")
                    continue
                off, length, text, _value = found[n]
                if op.action == REMOVE:
                    data = b" " * length
                else:
                    data = str(op.value).encode("latin-1", errors="replace")
                    if not text or len(data) > length:
                        res.problems.append(f"{op.field_id}: only text of at most {length} characters fits (the "
                                            "codestream cannot change size)")
                        continue
                    data = data.ljust(length, b" ")
                f.seek(off)
                undo.append((off, f.read(length)))
                f.seek(off)
                f.write(data)
        if undo:
            ctx.scratch["bs_undo"] = ctx.scratch.get("bs_undo", []) + undo
            res.extra["stream_altered"] = True
            res.notes.append("Comment in the codestream header overwritten in place (same length; the decoded "
                             "picture is verified to be identical)")

    # -- verification support -------------------------------------------------------------------------------
    def _ranges(self, path: str) -> list[tuple[int, int]]:
        bf = self._open(path)
        if bf is None:
            return [(0, os.path.getsize(path))]
        return [(b.payload_offset, b.offset + b.size) for b in bf.boxes if b.type in self.hashed]

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for s, e in self._ranges(path):
                f.seek(s)
                left = e - s
                while left > 0:
                    if ctx.cancel and ctx.cancel():
                        raise Cancelled("Operation cancelled")
                    chunk = f.read(min(BF.CHUNK, left))
                    if not chunk:
                        raise MalformedFile("Unexpected end of file")
                    h.update(chunk)
                    left -= len(chunk)
        return {"image_codestream": h.hexdigest()}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        bf = self._open(path)
        if bf is None:
            return [(0, os.path.getsize(path))]
        return [(b.payload_offset, b.offset + b.size) for b in bf.boxes if b.type in self.codestream]

    def addable_fields(self):
        return list(XMP_ADDABLE) + [a for a in EXIF_ADDABLE if not (self.jxl and a[1].startswith("IPTC:"))]


class Jp2Adapter(_BoxImage):
    name = "JPEG 2000: JP2 / JPX / J2K (native boxes, native EXIF, IPTC and XMP)"
    extensions = (".jp2", ".jpf", ".jpx", ".jpm", ".j2k", ".j2c", ".jpc")
    capabilities = {"inspect": "full", "remove": "full", "edit": "XMP, EXIF, IPTC native; codestream comment",
                    "native": "yes", "lossless": "yes", "verify": "codestream hash + decoded pixels"}

    def _open(self, path: str) -> Optional[BoxFile]:
        with open(path, "rb") as f:
            if f.read(4) == BF.J2K_CODESTREAM:
                return None
        return BoxFile(path)


class JxlAdapter(_BoxImage):
    name = "JPEG XL (native boxes, native EXIF and XMP)"
    extensions = (".jxl",)
    jxl = True
    codestream = (b"jxlc", b"jxlp")
    hashed = {b"jxlc", b"jxlp"}
    capabilities = {"inspect": "full", "remove": "full", "edit": "XMP and EXIF native", "native": "yes",
                    "lossless": "yes", "verify": "codestream hash + decoded pixels"}

    def _carrier(self, bf: BoxFile, typ: bytes) -> Optional[TopBox]:
        return bf.find(typ) or next((b for b in bf.live() if b.inner == typ and b.data is None), None)

    def _xmp(self, bf: BoxFile) -> Optional[TopBox]:
        return self._carrier(bf, b"xml ")

    def _exif(self, bf: BoxFile) -> Optional[TopBox]:
        return self._carrier(bf, b"Exif")

    def _iptc(self, bf: BoxFile) -> Optional[TopBox]:
        return None

    def _open(self, path: str) -> Optional[BoxFile]:
        with open(path, "rb") as f:
            if f.read(2) == BF.JXL_CODESTREAM:
                return None
        return BoxFile(path)

    def _add_exif(self, bf: BoxFile, data: bytes) -> None:
        bf.add(b"Exif", data)

    def _add_xmp(self, bf: BoxFile, packet: bytes) -> None:
        bf.add(b"xml ", packet)

    def _wrap(self, src: str, ops: list[Operation], res: ApplyResult) -> Optional[BoxFile]:
        """A bare codestream has no place for metadata: put it into the container format (codestream unchanged)."""
        if not any(op.action == ADD and op.backend in ("xmp", "exiftool") for op in ops):
            return None
        bf = BoxFile.wrap(src, [(b"JXL ", b"\r\n\x87\n"), (b"ftyp", b"jxl \x00\x00\x00\x00jxl ")], b"jxlc")
        res.notes.append("The bare JPEG XL codestream was placed in the standard container so that it can carry "
                         "metadata; the codestream itself is unchanged")
        return bf

    def _ranges(self, path: str) -> list[tuple[int, int]]:
        # the same bytes are hashed for a bare codestream and for one inside a container
        bf = self._open(path)
        if bf is None:
            return [(0, os.path.getsize(path))]
        return [(b.payload_offset + (4 if b.type == b"jxlp" else 0), b.offset + b.size) for b in bf.boxes
                if b.type in self.codestream]
