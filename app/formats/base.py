"""Adapter interface and helpers shared by all format adapters."""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field
from typing import Optional

from app.core import classify
from app.core.models import (ADD, EDIT, REMOVE, ApplyResult, Context, Inspection, MalformedFile, MetaField,
                             Operation, UnsupportedOperation)
from app.inspectors import exiftool
from app.xmp.packet import XmpPacket

# ExifTool family-0 groups that never become actionable fields.
ET_INFO_GROUPS = {"File", "Composite", "ExifTool", "SourceFile"}
# TIFF/EXIF tags that describe where and how the image data is stored - never touched.
STRUCTURAL_TAGS = {
    "ImageWidth", "ImageHeight", "ImageLength", "BitsPerSample", "Compression", "PhotometricInterpretation",
    "StripOffsets", "SamplesPerPixel", "RowsPerStrip", "StripByteCounts", "PlanarConfiguration", "TileWidth",
    "TileLength", "TileOffsets", "TileByteCounts", "SubIFD", "ExtraSamples", "SampleFormat", "Predictor",
    "FillOrder", "JPEGTables", "YCbCrSubSampling", "YCbCrCoefficients", "ReferenceBlackWhite", "ColorMap",
    "SubfileType", "OldSubfileType", "ThumbnailOffset", "ThumbnailLength", "PreviewImageStart",
    "PreviewImageLength", "JpgFromRawStart", "JpgFromRawLength", "OtherImageStart", "OtherImageLength",
    "CFAPattern", "CFARepeatPatternDim", "CFAPattern2", "BlackLevel", "WhiteLevel", "DNGVersion",
    "DNGBackwardVersion", "ActiveArea", "DefaultCropOrigin", "DefaultCropSize", "LinearizationTable",
}
# Tags ExifTool creates automatically with an IFD and drops again when the IFD becomes empty.
MANDATORY_TAGS = {"ExifVersion", "ComponentsConfiguration", "FlashpixVersion", "ColorSpace", "YCbCrPositioning",
                  "XResolution", "YResolution", "ResolutionUnit", "GPSVersionID", "InteropIndex", "InteropVersion",
                  "ExifImageWidth", "ExifImageHeight"}
NO_BLOCK_GROUPS = {"File", "GIF", "PNG", "RIFF", "QuickTime"}
BINARY_MARK = "(Binary data"


class Adapter:
    """One adapter per container family."""
    name = "base"
    kind = "image"
    extensions: tuple[str, ...] = ()
    # capability matrix entries: inspect / remove / edit / native / lossless / verify
    capabilities: dict[str, str] = {}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        raise NotImplementedError

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        raise NotImplementedError

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        """Hashes of the encoded media payload, independent of metadata. May be empty."""
        return {}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        """Byte ranges holding compressed media, which are never text-searched."""
        return []

    def addable_fields(self) -> list[tuple[str, str, str]]:
        """(backend, name, label) of fields that can be added to this format."""
        return list(XMP_ADDABLE)

    def after_bitstream(self, path: str, undo: list) -> list:
        """Called after bytes inside the media data were overwritten in place (`undo` = [(offset, old bytes)]).
        Containers that checksum their media blocks correct those checksums here and return undo records for
        the bytes they changed."""
        return []

    def bitstream_view(self, path: str):
        """How the encoded video of a file can be searched for metadata stored inside the bitstream
        (a BitstreamView), or None when this format has no such support."""
        return None


@dataclass
class BitstreamView:
    ranges: list                                   # (start, end) byte ranges that hold encoded media
    make_segmenter: Optional[object] = None        # callable(mmap) -> segmenter; None = contiguous media bytes
    mpeg2: bool = False                            # the video is MPEG-1 / MPEG-2 (user-data start codes are valid)
    only: Optional[set] = None                     # restrict to these kinds (x264, x265, mdpm, userdata)


BITSTREAM_NOTE = ("Stored inside the encoded video, not in the container. It is overwritten in place: no size "
                  "changes and the decoded picture is identical, but the stream bytes change, so this is only done on "
                  "explicit request and verified by comparing decoded frames.")


def bitstream_fields(path: str, view, cancel=None) -> list[MetaField]:
    """Fields for metadata found inside the encoded video (encoder settings, camera records, MPEG user data)."""
    from app.containers import bitstream as BS
    out = []
    for fnd in BS.scan(path, view.ranges, view.make_segmenter, cancel, view.mpeg2, view.only):
        n = len(fnd.anchors)
        out.append(MetaField(
            id=f"bs:/{fnd.key}", name=fnd.label, value=fnd.value, group="Bitstream", category=fnd.category,
            sensitivity="none" if fnd.protected else classify.sensitivity_for(fnd.category),
            removable=not fnd.protected, editable=fnd.printable and len(fnd.lengths) == 1 and not fnd.protected,
            protected=fnd.protected, stream_level=not fnd.protected, backend="bitstream",
            location=f"encoded video, {n} occurrence(s)", offset=fnd.anchors[0], size=max(fnd.lengths),
            datatype="text" if fnd.printable else "binary",
            note="Part of the programme (captions, picture format signalling); never modified" if fnd.protected
            else BITSTREAM_NOTE))
    return out


def apply_bitstream(path: str, view, ops: list[Operation], result: ApplyResult, ctx: Context,
                    adapter: Optional["Adapter"] = None) -> None:
    """Carry out the operations on bitstream fields in the finished output file `path`, in place."""
    from app.containers import bitstream as BS
    wanted = [op for op in ops if op.field_id.startswith("bs:/")]
    if not wanted:
        return
    ranges, make_segmenter = view.ranges, view.make_segmenter
    found = {f"bs:/{f.key}": f for f in BS.scan(path, ranges, make_segmenter, ctx.cancel, view.mpeg2, view.only)}
    undo: list[tuple[int, bytes]] = []
    for op in wanted:
        fnd = found.get(op.field_id)
        if fnd is None:
            result.problems.append(f"Field no longer present: {op.field_id}")
            continue
        try:
            undo += BS.overwrite(path, fnd, ranges, make_segmenter, None if op.action == REMOVE else op.value, ctx.cancel)
        except UnsupportedOperation as exc:
            result.problems.append(f"{op.field_id}: {exc}")
    if undo and adapter is not None:
        fixed = adapter.after_bitstream(path, undo)
        if fixed:
            undo += fixed
            result.notes.append(f"{len(fixed)} block checksum(s) recalculated for the overwritten bytes")
    if undo:
        result.extra["stream_altered"] = True
        ctx.scratch["bs_undo"] = ctx.scratch.get("bs_undo", []) + undo
        result.notes.append(f"Metadata inside the encoded video was overwritten in place ({sum(len(d) for _o, d in undo)} "
                            f"bytes in {len(undo)} place(s)); stream bytes changed, decoded frames verified identical")


XMP_ADDABLE = [
    ("xmp", "dc:title", "Title (XMP dc:title)"),
    ("xmp", "dc:description", "Description (XMP dc:description)"),
    ("xmp", "dc:creator", "Author / creator (XMP dc:creator)"),
    ("xmp", "dc:rights", "Copyright notice (XMP dc:rights)"),
    ("xmp", "dc:subject", "Keyword (XMP dc:subject)"),
    ("xmp", "xmp:CreatorTool", "Creator tool (XMP xmp:CreatorTool)"),
    ("xmp", "xmp:CreateDate", "Create date (XMP xmp:CreateDate)"),
    ("xmp", "xmp:ModifyDate", "Modify date (XMP xmp:ModifyDate)"),
    ("xmp", "xmp:MetadataDate", "Metadata date (XMP xmp:MetadataDate)"),
    ("xmp", "xmp:Label", "Label (XMP xmp:Label)"),
    ("xmp", "xmpMM:DocumentID", "Document ID (XMP xmpMM:DocumentID)"),
    ("xmp", "xmpMM:InstanceID", "Instance ID (XMP xmpMM:InstanceID)"),
    ("xmp", "xmpMM:OriginalDocumentID", "Original document ID (XMP)"),
    ("xmp", "photoshop:City", "City (XMP photoshop:City)"),
    ("xmp", "photoshop:State", "Region / state (XMP photoshop:State)"),
    ("xmp", "photoshop:Country", "Country (XMP photoshop:Country)"),
    ("xmp", "Iptc4xmpCore:Location", "Location description (XMP Iptc4xmpCore:Location)"),
    ("xmp", "Iptc4xmpCore:CountryCode", "Country code (XMP Iptc4xmpCore:CountryCode)"),
    ("xmp", "exif:GPSLatitude", "GPS latitude (XMP exif:GPSLatitude, e.g. 52,31.2N)"),
    ("xmp", "exif:GPSLongitude", "GPS longitude (XMP exif:GPSLongitude, e.g. 13,24.3E)"),
    ("xmp", "exif:GPSAltitude", "GPS altitude (XMP exif:GPSAltitude, rational e.g. 340/10)"),
    ("xmp", "photoshop:DateCreated", "Date created (XMP photoshop:DateCreated)"),
    ("xmp", "xmpRights:WebStatement", "Rights URL (XMP xmpRights:WebStatement)"),
]

EXIF_ADDABLE = [
    ("exiftool", "IFD0:Artist", "Artist (EXIF)"),
    ("exiftool", "IFD0:Copyright", "Copyright (EXIF)"),
    ("exiftool", "IFD0:ImageDescription", "Image description (EXIF)"),
    ("exiftool", "IFD0:Software", "Software (EXIF)"),
    ("exiftool", "IFD0:Make", "Camera make (EXIF)"),
    ("exiftool", "IFD0:Model", "Camera model (EXIF)"),
    ("exiftool", "IFD0:ModifyDate", "Modify date (EXIF, YYYY:MM:DD HH:MM:SS)"),
    ("exiftool", "ExifIFD:DateTimeOriginal", "Date/time original (EXIF)"),
    ("exiftool", "ExifIFD:CreateDate", "Create date (EXIF DateTimeDigitized)"),
    ("exiftool", "ExifIFD:OffsetTime", "Timezone offset of ModifyDate (EXIF, e.g. +01:00)"),
    ("exiftool", "ExifIFD:OffsetTimeOriginal", "Timezone offset of DateTimeOriginal (EXIF)"),
    ("exiftool", "ExifIFD:OffsetTimeDigitized", "Timezone offset of CreateDate (EXIF)"),
    ("exiftool", "ExifIFD:UserComment", "User comment (EXIF)"),
    ("exiftool", "ExifIFD:OwnerName", "Camera owner (EXIF)"),
    ("exiftool", "ExifIFD:SerialNumber", "Camera serial number (EXIF)"),
    ("exiftool", "ExifIFD:LensMake", "Lens make (EXIF)"),
    ("exiftool", "ExifIFD:LensModel", "Lens model (EXIF)"),
    ("exiftool", "ExifIFD:ExposureTime", "Exposure time (EXIF, e.g. 1/250)"),
    ("exiftool", "ExifIFD:FNumber", "F-number (EXIF, e.g. 2.8)"),
    ("exiftool", "ExifIFD:ISO", "ISO speed (EXIF)"),
    ("exiftool", "ExifIFD:FocalLength", "Focal length in mm (EXIF)"),
    ("exiftool", "IFD0:Orientation", "Orientation (EXIF, number 1-8)"),
    ("exiftool", "IFD0:Rating", "Rating (EXIF, 0-5)"),
    ("exiftool", "IFD0:XPTitle", "Windows title (EXIF XPTitle)"),
    ("exiftool", "IFD0:XPComment", "Windows comment (EXIF XPComment)"),
    ("exiftool", "IFD0:XPAuthor", "Windows author (EXIF XPAuthor)"),
    ("exiftool", "IFD0:XPKeywords", "Windows keywords (EXIF XPKeywords)"),
    ("exiftool", "GPS:GPSLatitude", "GPS latitude (EXIF, signed decimal degrees)"),
    ("exiftool", "GPS:GPSLongitude", "GPS longitude (EXIF, signed decimal degrees)"),
    ("exiftool", "GPS:GPSAltitude", "GPS altitude (EXIF, metres)"),
    ("exiftool", "GPS:GPSDateStamp", "GPS date (EXIF, YYYY:MM:DD)"),
    ("exiftool", "GPS:GPSTimeStamp", "GPS time (EXIF, HH:MM:SS UTC)"),
    ("exiftool", "GPS:GPSImgDirection", "GPS image direction (EXIF, degrees)"),
    ("exiftool", "IPTC:By-line", "Author (IPTC By-line)"),
    ("exiftool", "IPTC:CopyrightNotice", "Copyright (IPTC)"),
    ("exiftool", "IPTC:Caption-Abstract", "Caption (IPTC)"),
    ("exiftool", "IPTC:City", "City (IPTC)"),
    ("exiftool", "IPTC:Province-State", "Region / state (IPTC)"),
    ("exiftool", "IPTC:Country-PrimaryLocationName", "Country (IPTC)"),
    ("exiftool", "IPTC:Sub-location", "Location description (IPTC Sub-location)"),
    ("exiftool", "IPTC:Keywords", "Keywords (IPTC, separated by ', ')"),
    ("exiftool", "IPTC:Headline", "Headline (IPTC)"),
    ("exiftool", "IPTC:ObjectName", "Title (IPTC ObjectName)"),
    ("exiftool", "IPTC:Credit", "Credit (IPTC)"),
    ("exiftool", "IPTC:Source", "Source (IPTC)"),
    ("exiftool", "IPTC:DateCreated", "Date created (IPTC, YYYY:MM:DD)"),
]


# =========================================================================== XMP helpers
RENDERING_XMP = ("hdrgm:", "Container:", "GContainer:", "Item:", "GDepth:", "GImage:", "GAudio:", "GFocus:",
                 "GCamera:MicroVideo", "GCamera:MotionPhoto", "HDRGainMap:", "apdi:", "Device:Container",
                 "Camera:MicroVideo", "Camera:MotionPhoto")


def carrier_key(index: int) -> str:
    return "xmp" if index == 0 else f"xmp#{index}"


def xmp_fields(packet: bytes, index: int, location: str, offset: Optional[int], size: Optional[int],
               insp: Inspection) -> list[MetaField]:
    """Turn one XMP packet into MetaFields (plus a field for the entire packet)."""
    key = carrier_key(index)
    out = [MetaField(id=f"{key}-packet", name="XMP packet (entire)" + ("" if index == 0 else f" #{index + 1}"),
                     value=f"{len(packet)} bytes", group="XMP", category="proprietary", sensitivity="medium",
                     removable=True, editable=True, backend="xmp", location=location, offset=offset, size=size,
                     datatype="xml", note="Removing this deletes every XMP property at once")]
    try:
        pk = XmpPacket.parse(packet)
    except MalformedFile as exc:
        insp.warnings.append(f"XMP packet at {location} could not be parsed: {exc}")
        out[0].editable = False
        return out
    insp.xmp_packets.append((location, pk.to_text()))
    for p in pk.props():
        cat = "software" if p.kind == "toolkit" else classify.classify_name(p.path)
        if (p.path.startswith("xmpDM:") and cat in ("timestamp", "other", "rendering")
                and "date" not in p.path.lower()) or p.path == "dc:format":
            cat = "technical"       # frame rate, timecode, sample rate ... (export settings)
        # properties that tell a viewer how to find and apply secondary pictures (HDR gain map, depth map,
        # motion-photo video): removing them changes how the file is displayed
        rendering = p.path.startswith(RENDERING_XMP)
        if rendering:
            cat = "rendering"
        out.append(MetaField(
            id=f"{key}:{p.path}", name=p.path, value=p.value, group="XMP", namespace=p.namespace,
            category=cat, sensitivity=classify.sensitivity_for(cat), removable=True, rendering_critical=rendering,
            editable=not p.is_container, backend="xmp", location=location, offset=offset, size=size,
            datatype="container" if p.is_container else classify.guess_datatype(p.path, p.value),
            note="Describes a secondary picture or video stored in this file (gain map, depth, motion photo); "
                 "viewers need it to display the file as intended" if rendering else ""))
    return out


def process_xmp(packet: Optional[bytes], ops: list[Operation], index: int = 0
                ) -> tuple[Optional[bytes], list[str], bool]:
    """Apply the XMP operations of one carrier. Returns (new_packet | None, problems, changed)."""
    key = carrier_key(index)
    removals, edits, additions = [], {}, {}
    drop = False
    raw_xml: Optional[str] = None
    for op in ops:
        if op.action == ADD and op.backend == "xmp" and index == 0:
            additions[op.name] = op.value
        elif op.field_id == f"{key}-packet":
            if op.action == REMOVE:
                drop = True
            elif op.action == EDIT:
                raw_xml = op.value
        elif op.field_id.startswith(key + ":"):
            path = op.field_id[len(key) + 1:]
            if op.action == REMOVE:
                removals.append(path)
            elif op.action == EDIT:
                edits[path] = op.value
    if not (removals or edits or additions or drop or raw_xml is not None):
        return packet, [], False
    problems: list[str] = []
    if raw_xml is not None:
        err = XmpPacket.validate(raw_xml)
        if err:
            return packet, [f"Raw XMP rejected: {err}"], False
        if not (removals or edits or additions):
            return raw_xml.encode("utf-8"), [], True
        pk = XmpPacket.parse(raw_xml.encode("utf-8"))        # the other operations apply to the new packet
        problems = pk.apply(removals, edits, additions)
        return pk.serialize(), problems, True
    if drop and not additions:
        return None, [], packet is not None
    if packet is None or drop:
        if not additions:
            return packet, ["File has no XMP packet to edit"], False
        pk = XmpPacket.new()
        removals, edits = [], {}
    else:
        pk = XmpPacket.parse(packet)
    problems = pk.apply(removals, edits, additions)
    return pk.serialize(), problems, True


# ====================================================================== ExifTool helpers
def exiftool_fields(tags: dict[str, str], hide_g0: set[str], protect_g0: set[str],
                    location: str = "", only_g0: Optional[set[str]] = None,
                    protect_all: bool = False, ids: Optional[dict[str, int]] = None,
                    ifd1_is_image: bool = False) -> list[MetaField]:
    """`ifd1_is_image`: the second directory is a picture of its own (a page of a multi-page TIFF, an image
    directory of a RAW file), not the small EXIF thumbnail of a JPEG: its structure is then protected."""
    out: list[MetaField] = []
    seen: set[str] = set()
    for key, value in tags.items():
        parts = key.split(":")
        if len(parts) == 2:              # ExifTool collapses identical family-0/1 names (e.g. IPTC:City)
            g0 = g1 = parts[0]
            tag = parts[1]
        elif len(parts) >= 3:
            g0, g1, tag = parts[0], parts[1], ":".join(parts[2:])
        else:
            continue
        if g0 in hide_g0 or g0 == "XMP":
            continue
        if only_g0 is not None and g0 not in only_g0 and g0 not in ET_INFO_GROUPS:
            continue
        fid = f"et:{g1}:{tag}"
        if fid in seen:
            continue
        seen.add(fid)
        structural = g0 == "EXIF" and (g1 != "IFD1" or ifd1_is_image) and tag in STRUCTURAL_TAGS
        info = protect_all or g0 in ET_INFO_GROUPS or g0 in protect_g0 or structural
        binary = value.startswith(BINARY_MARK)
        cat = classify.classify_name(tag)
        rendering = classify.is_rendering_name(tag) and ((g0 == "EXIF" and g1 != "IFD1") or g0 == "QuickTime")
        if g1 == "IFD1" and not ifd1_is_image:
            cat = "thumbnail"
        if info:
            cat = "structure" if structural else ("technical" if cat != "rendering" else cat)
        if rendering:
            cat = "rendering"
        writable = (not info) and exiftool.is_writable(tag)
        out.append(MetaField(
            id=fid, name=f"{g1}:{tag}", value=value, group=g0, namespace=g1, category=cat,
            sensitivity="none" if info else classify.sensitivity_for(cat),
            removable=not info, editable=writable and not binary, protected=info,
            rendering_critical=rendering and not info, backend="exiftool", location=location or g0,
            datatype="binary" if binary else classify.guess_datatype(tag, value), writable=writable,
            tag_id=(ids or {}).get(key),
            note="Image structure (never modified)" if structural else
                 "" if (info or writable) else "Not individually writable: removable only together with its block"))
    return out


_GPS_REF = {"GPSLatitude": "GPSLatitudeRef", "GPSLongitude": "GPSLongitudeRef", "GPSAltitude": "GPSAltitudeRef",
            "GPSDestLatitude": "GPSDestLatitudeRef", "GPSDestLongitude": "GPSDestLongitudeRef"}


def _assign(g1: str, tag: str, value: str) -> list[str]:
    out = [f"-{g1}:{tag}={value}"]
    ref = _GPS_REF.get(tag)
    if ref and g1 == "GPS" and value.strip():
        try:
            float(value)
            out.append(f"-{g1}:{ref}={value}")
        except ValueError:
            pass
    return out


def exiftool_assignments(insp: Inspection, ops: list[Operation]) -> list[str]:
    """Translate operations on ExifTool-backed fields into explicit ExifTool arguments.

    Never uses a blanket ``-all=``: only the groups the user selected are touched.
    """
    # fields of embedded files ("emb:...") belong to those files and are handled by their own adapters
    fields = [f for f in insp.fields if f.backend == "exiftool" and not f.protected and not f.id.startswith("emb:")]
    by_id = {f.id: f for f in fields}
    remove_ids = {op.field_id for op in ops if op.action == REMOVE and op.field_id in by_id}
    args: list[str] = []
    by_g1: dict[tuple[str, str], list[MetaField]] = {}
    for f in fields:
        by_g1.setdefault((f.group, f.namespace), []).append(f)
    block_g0: set[str] = set()
    # directories that also hold the image structure (TIFF IFD0 ...) cannot be deleted as a unit
    structural_g1 = {f.namespace for f in insp.fields if f.backend == "exiftool" and f.category == "structure"
                     and not f.id.startswith("emb:")}
    maker = [f for f in fields if f.group == "MakerNotes"]
    maker_all = bool(maker) and all(f.id in remove_ids for f in maker)
    if maker_all:
        args.append("-MakerNotes:all=")
    for (g0, g1), members in by_g1.items():
        if g0 == "MakerNotes":
            if not maker_all:
                args += [f"-{g1}:{f.name.split(':', 1)[1]}=" for f in members if f.id in remove_ids and f.writable]
            continue
        rem = [f for f in members if f.id in remove_ids]
        keep = [f for f in members if f.id not in remove_ids]
        if not rem:
            continue
        if not keep and g0 not in NO_BLOCK_GROUPS and g1 not in structural_g1:
            args.append(f"-{g1}:all=")           # whole sub-group selected: delete it as a unit
            continue
        for f in rem:
            if f.writable:
                args.append(f"-{g1}:{f.name.split(':', 1)[1]}=")
            elif g0 not in NO_BLOCK_GROUPS and g1 not in structural_g1:
                block_g0.add(g0)
    if block_g0:
        # a selected tag cannot be deleted on its own: delete the block and copy the kept tags back
        copy_back: list[str] = []
        for g0 in sorted(block_g0):
            args.append(f"-{g0}:all=")
            copy_back += [f"-{f.namespace}:{f.name.split(':', 1)[1]}" for f in fields
                          if f.group == g0 and f.id not in remove_ids and f.writable]
            if g0 == "EXIF" and any(f.group == "MakerNotes" and f.id not in remove_ids for f in fields):
                copy_back.append("-MakerNotes")
        if copy_back:
            args += ["-tagsfromfile", "@"] + copy_back
    for op in ops:
        if op.action == EDIT and op.field_id in by_id:
            f = by_id[op.field_id]
            args += _assign(f.namespace, f.name.split(":", 1)[1], op.value)
        elif op.action == ADD and op.backend == "exiftool":
            g1, _, tag = op.name.partition(":")
            if not tag or not all(c.isalnum() or c in "-_" for c in g1 + tag):
                raise UnsupportedOperation(f"'{op.name}' is not a valid Group:Tag name")
            args += _assign(g1, tag, op.value)
    return args


def run_exiftool_stage(path: str, insp: Inspection, ops: list[Operation], result: ApplyResult, ctx: Context) -> None:
    """Apply ExifTool-backed operations to `path` in place."""
    args = exiftool_assignments(insp, ops)
    if not args:
        return
    ok, text = exiftool.write_tags(path, args, cancel=ctx.cancel)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Warning") or line.startswith("Error"):
            result.problems.append("ExifTool: " + line)
    if not ok:
        result.problems.append("ExifTool did not update the file: " + text[:500])
    result.notes.append("EXIF/IPTC tag operations applied with ExifTool (image data untouched)")


def own_field_map(insp: Inspection) -> dict:
    """Fields of the file itself, without those of files embedded in it."""
    return {f.id: f for f in insp.fields if not f.id.startswith("emb:")}


@dataclass
class ExifStage:
    patches: list = dc_field(default_factory=list)      # (position in the block's buffer, bytes)
    handled: set = dc_field(default_factory=set)        # field ids, and "add:<name>" for added tags
    empty: bool = False                                 # no tag is left: the block can be dropped
    tail: bytes = b""                                   # bytes to append directly behind the block


def native_exif_addable(name: str) -> bool:
    """True when the native engine knows how to create the tag 'Group:Tag'."""
    from app.containers import tiffexif as T
    g1, _, tag = name.partition(":")
    return tag in T.TAGS.get(g1, {})


def exif_stage(data, base: int, insp: Inspection, ops: list[Operation], limit: Optional[int] = None,
               grow: bool = True, max_size: Optional[int] = None, tiff_iptc: bool = False,
               root: str = "IFD0", pin: bool = False) -> ExifStage:
    """Apply the EXIF operations with the native engine.

    Existing data never moves: tags are removed or overwritten where they are; with `grow`, values that no longer
    fit, new tags and new EXIF / GPS directories are appended behind the block (`tail`). Whatever the engine does not
    understand (enumerations given as words, unknown tags ...) stays in the list for the ExifTool stage.
    """
    from app.containers import tiffexif as T
    fmap = own_field_map(insp)
    maker = [f for f in fmap.values() if f.backend == "exiftool" and f.group == "MakerNotes"]
    maker_rm = {op.field_id for op in ops if op.action == REMOVE and op.field_id in fmap
                and fmap[op.field_id].group == "MakerNotes"}
    drop_maker = bool(maker) and len(maker_rm) == len(maker)
    removals, edits, adds = [], [], []
    for op in ops:
        if op.action == ADD:
            g1, _, tag = op.name.partition(":")
            if op.backend == "exiftool" and tag in T.TAGS.get(g1, {}):
                adds.append((op, g1, T.TAGS[g1][tag]))
            continue
        f = fmap.get(op.field_id)
        if f is None or f.backend != "exiftool" or f.group != "EXIF" or f.protected:
            continue
        if op.action == REMOVE:
            removals.append((f.id, f.namespace, f.tag_id))
        elif op.action == EDIT:
            edits.append((f, op.value))
    from app.containers import iptc as IP
    iptc_ops = tiff_iptc and any(IP.plan(ops, fmap))
    if not removals and not edits and not adds and not drop_maker and not iptc_ops:
        return ExifStage()

    def attempt(level: int) -> ExifStage:
        """level 2: everything; 1: only changes that fit where the old value is; 0: removals only."""
        blob = T.TiffBlob(data, base, limit, root)
        blob.pin = pin
        blob.max_size = max_size if level == 2 else blob.end - blob.base
        had_maker = blob.has("ExifIFD", T.T_MAKERNOTE)
        handled = T.plan_removals(blob, removals, drop_maker)
        if drop_maker and had_maker and not blob.has("ExifIFD", T.T_MAKERNOTE):
            handled |= maker_rm
        for f, value in edits if level else []:
            ifd, tag = f.namespace, f.tag_id
            e = blob.entry(ifd, tag) if ifd in T.IFD_NAMES and tag is not None else None
            if e is None:
                continue
            if level == 1:
                enc = T.encode_value(ifd, tag, e.type, T.fixed_count(ifd, tag, e), value, blob.bo)
                if enc is None or (len(enc[1]) > 4 and (e.inline or len(enc[1]) > e.value_size)) \
                        or (ifd == "GPS" and tag in (2, 4, 6, 20, 22)):
                    continue
            if T.write_tag(blob, ifd, tag, value):
                handled.add(f.id)
        for op, g1, (tag, typ, count) in adds if level == 2 else []:
            if T.write_tag(blob, g1, tag, op.value, typ, count):
                handled.add("add:" + op.name)
        if iptc_ops and level == 2:
            e = blob.entry("IFD0", IP.TIFF_TAG)
            old = bytes(data[e.value_pos:e.value_pos + e.value_size]) if e is not None else None
            if old is None or old[:1] == b"\x1c":           # (some writers store it byte-swapped: left alone)
                new, done, changed = IP.apply(old, ops, fmap)
                if changed and new is None:
                    blob.remove("IFD0", IP.TIFF_TAG)
                    handled |= done
                elif changed:
                    typ = e.type if e is not None and e.type in (1, 7) else 4
                    new += bytes(-len(new) % 4) if typ == 4 else b""
                    if blob.set_value("IFD0", IP.TIFF_TAG, typ, len(new) // (4 if typ == 4 else 1), new):
                        handled |= done
                else:
                    handled |= done
        return ExifStage(blob.patches(), handled, blob.is_empty(), blob.tail())

    for level in ((2, 1, 0) if grow else (1, 0)):
        try:
            return attempt(level)
        except UnsupportedOperation:
            continue                      # no room to grow in this container: retry without growth
        except MalformedFile:
            break
    return ExifStage()


def native_exif_stage(data, base: int, insp: Inspection, ops: list[Operation], limit: Optional[int] = None
                      ) -> tuple[list[tuple[int, bytes]], set[str], bool]:
    """In-place subset of `exif_stage` (nothing grows): (patches, handled field ids, block is now empty)."""
    st = exif_stage(data, base, insp, ops, limit, grow=False)
    return st.patches, st.handled, st.empty


def remaining_ops(ops: list[Operation], handled: set[str]) -> list[Operation]:
    return [op for op in ops if op.field_id not in handled
            and not (op.action == ADD and "add:" + op.name in handled)]
