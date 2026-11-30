"""Unit tests that need no external tools: XMP engine, timezones, presets, containers, security."""
from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from app.containers import isobmff as iso
from app.containers import png as P
from app.core import classify, timeutil
from app.core.models import (ADD, EDIT, REMOVE, Inspection, MalformedFile, MetaField, MetaForgeError, Operation,
                             UnsupportedOperation)
from app.core.output import OutputOptions, cleanup_stale_temp, resolve_output, temp_path_for
from app.presets.manager import BUILTINS, Preset, PresetManager, plan
from app.security.audit import audit
from app.xmp.packet import XmpPacket
from tests.fixture_factory import AE_TOOL, AE_TOOLKIT, AE_XMP, DOC_ID, PRIVATE_PATH


# ------------------------------------------------------------------------- XMP engine
def test_xmp_lists_required_properties():
    props = XmpPacket.parse(AE_XMP).prop_map()
    for name in ("xmp:CreatorTool", "xmp:CreateDate", "xmp:ModifyDate", "xmp:MetadataDate", "xmpMM:DocumentID",
                 "xmpMM:InstanceID", "xmpMM:OriginalDocumentID", "xmpMM:History",
                 "xmpMM:History[1]/stEvt:softwareAgent", "xmpMM:History[1]/stEvt:when",
                 "xmpMM:History[1]/stEvt:action", "creatorAtom:aeProjectLink/creatorAtom:fullPath",
                 "creatorAtom:aeProjectLink/creatorAtom:compositionID",
                 "creatorAtom:aeProjectLink/creatorAtom:renderQueueItemID",
                 "creatorAtom:aeProjectLink/creatorAtom:renderOutputModuleIndex", "x:xmptk", "dc:title[1]"):
        assert name in props, name
    assert props["creatorAtom:aeProjectLink/creatorAtom:fullPath"].value == PRIVATE_PATH
    assert props["dc:title[1]"].value == "Promo & Teaser"


def test_xmp_remove_single_property_keeps_everything_else():
    pk = XmpPacket.parse(AE_XMP)
    before = pk.prop_map()
    assert pk.apply(["creatorAtom:aeProjectLink/creatorAtom:fullPath"], {}, {}) == []
    text = pk.to_text()
    after = XmpPacket.parse(text).prop_map()
    assert "creatorAtom:aeProjectLink/creatorAtom:fullPath" not in after
    assert PRIVATE_PATH not in text and "JaneDoe" not in text
    for path, prop in before.items():
        if path == "creatorAtom:aeProjectLink/creatorAtom:fullPath":
            continue
        assert after[path].value == prop.value, path
    # wrapper, toolkit, namespaces and padding are untouched
    assert text.startswith('<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>')
    assert text.rstrip().endswith('<?xpacket end="w"?>')
    assert AE_TOOLKIT in text and 'xmlns:creatorAtom="http://ns.adobe.com/creatorAtom/1.0/"' in text
    assert text.count(" " * 100) == 20
    assert "ExifTool" not in text and "MetaForge" not in text


def test_xmp_array_item_removal_renumbers_and_prunes():
    pk = XmpPacket.parse(AE_XMP)
    pk.apply(["xmpMM:History[1]"], {}, {})
    props = pk.prop_map()
    assert props["xmpMM:History"].value == "(Seq, 2 items)"
    assert props["xmpMM:History[1]/stEvt:changed"].value == "/"
    pk.apply(["xmpMM:History[1]", "xmpMM:History[2]"], {}, {})
    assert "xmpMM:History" not in pk.prop_map()       # empty array is pruned


def test_xmp_struct_pruned_when_all_members_removed():
    pk = XmpPacket.parse(AE_XMP)
    pk.apply(["xmpMM:DerivedFrom/stRef:instanceID", "xmpMM:DerivedFrom/stRef:documentID",
              "xmpMM:DerivedFrom/stRef:originalDocumentID"], {}, {})
    assert "xmpMM:DerivedFrom" not in pk.prop_map()


def test_xmp_edit_and_add():
    pk = XmpPacket.parse(AE_XMP)
    problems = pk.apply([], {"xmp:CreatorTool": "My Tool <1> & more", "dc:title[1]": "Neu"},
                        {"photoshop:City": "Berlin", "dc:creator": "A. Author", "dc:rights": "© Me"})
    assert problems == []
    props = XmpPacket.parse(pk.serialize()).prop_map()
    assert props["xmp:CreatorTool"].value == "My Tool <1> & more"
    assert props["dc:title[1]"].value == "Neu"
    assert props["photoshop:City"].value == "Berlin"
    assert props["dc:creator[1]"].value == "A. Author"
    assert props["dc:rights[1]"].value == "© Me"
    assert props["xmpMM:DocumentID"].value == DOC_ID


def test_xmp_new_packet_has_no_toolkit_signature():
    pk = XmpPacket.new()
    pk.add("dc:title", "Hello")
    text = pk.to_text()
    assert "xmptk" not in text and "ExifTool" not in text
    assert XmpPacket.parse(text).prop_map()["dc:title[1]"].value == "Hello"


def test_xmp_unknown_prefix_rejected():
    with pytest.raises(UnsupportedOperation):
        XmpPacket.parse(AE_XMP).add("nosuchprefix:Thing", "x")


@pytest.mark.parametrize("evil", [
    '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///c:/windows/win.ini">]>'
    '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:a>&xxe;</dc:a>'
    '</rdf:Description></rdf:RDF></x:xmpmeta>',
    '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]><x:xmpmeta xmlns:x="adobe:ns:meta/">'
    '&lol2;</x:xmpmeta>',
])
def test_xmp_rejects_dtd_and_entities(evil):
    with pytest.raises(MalformedFile):
        XmpPacket.parse(evil)


def test_xmp_corrupt_xml_rejected():
    with pytest.raises(MalformedFile):
        XmpPacket.parse('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF></x:xmpmeta>')
    assert XmpPacket.validate(AE_XMP) is None
    assert XmpPacket.validate("not xml at all") is not None


# -------------------------------------------------------------------------- timezones
def test_timezone_conversion_keeps_the_instant():
    assert timeutil.convert_display("2026-01-15T10:22:31+01:00", "America/New_York") == "2026-01-15T04:22:31-05:00"
    assert timeutil.convert_display("2026-07-15T10:00:00Z", "Europe/Berlin") == "2026-07-15T12:00:00+02:00"
    assert timeutil.convert_display("2026:07:15 10:00:00+00:00", "Africa/Casablanca").startswith("2026:07:15 11:00:00")
    assert timeutil.to_utc("2026-01-15T10:22:31+01:00") == "2026-01-15T09:22:31Z"


def test_timezone_dst_offsets():
    assert timeutil.offset_for("2026-01-15 12:00:00", "Europe/Paris") == "+01:00"
    assert timeutil.offset_for("2026-07-15 12:00:00", "Europe/Paris") == "+02:00"
    assert timeutil.offset_for("2026:07:15 12:00:00", "America/New_York") == "-04:00"
    assert timeutil.offset_for("2026:12:15 12:00:00", "America/New_York") == "-05:00"


def test_reinterpret_changes_the_instant_but_not_the_digits():
    out = timeutil.reinterpret("2026-03-01T12:00:00+01:00", "America/New_York")
    assert out == "2026-03-01T12:00:00-05:00"
    assert timeutil.to_utc(out) != timeutil.to_utc("2026-03-01T12:00:00+01:00")


def test_shift_and_bad_input():
    assert timeutil.shift("2025:07:04 14:30:00", 3600) == "2025:07:04 15:30:00"
    assert timeutil.shift("2025-12-31T23:30:00Z", 3600) == "2026-01-01T00:30:00Z"
    with pytest.raises(UnsupportedOperation):
        timeutil.parse("yesterday")
    with pytest.raises(UnsupportedOperation):
        timeutil.zone("Mars/Olympus")
    assert "Europe/Berlin" in timeutil.list_timezones()


def test_quicktime_epoch_roundtrip():
    v = iso.iso_to_qt_time("2026-01-15T09:22:31Z")
    assert iso.qt_time_to_iso(v) == "2026-01-15T09:22:31Z"
    assert iso.iso_to_qt_time("2026-01-15T10:22:31+01:00") == v
    assert iso.iso_to_qt_time("0 (not set)") == 0
    with pytest.raises(UnsupportedOperation):
        iso.iso_to_qt_time("not a date")


# ---------------------------------------------------------------------------- presets
def _insp() -> Inspection:
    i = Inspection(path="x.mp4")
    i.fields = [
        MetaField("a", "xmp:CreatorTool", AE_TOOL, group="XMP", category="software", backend="xmp", editable=True),
        MetaField("b", "creatorAtom:aeProjectLink/creatorAtom:fullPath", PRIVATE_PATH, group="XMP", category="path",
                  backend="xmp"),
        MetaField("c", "xmpMM:DocumentID", DOC_ID, group="XMP", category="identifier", backend="xmp"),
        MetaField("d", "GPS:GPSLatitude", "52.5", group="EXIF", category="location", backend="exiftool"),
        MetaField("e", "ICC colour profile", "x", group="Container", category="rendering", rendering_critical=True),
        MetaField("f", "ftyp:Brands", "isom", group="Container", category="structure", protected=True, removable=False),
        MetaField("g", "moov/trak/mdia/hdlr:HandlerName", "Mainconcept Video Media Handler", group="QuickTime",
                  category="software", editable=True),
    ]
    return i


def test_builtin_presets_exist():
    names = [p.name for p in BUILTINS]
    assert names == ["Full Deep Clean", "Original Preservation", "After Effects Privacy", "Premiere Pro Privacy",
                     "Anonymous Image", "Location Cleanup", "Custom"]


def test_preset_planning_is_explicit():
    by = {p.name: p for p in BUILTINS}
    assert plan(by["Original Preservation"], _insp()) == []
    assert plan(by["Custom"], _insp()) == []
    ae = {op.field_id for op in plan(by["After Effects Privacy"], _insp())}
    assert ae == {"b", "c"}                       # path + document id; CreatorTool and handler are kept
    assert {op.field_id for op in plan(by["Location Cleanup"], _insp())} == {"d"}
    deep = {op.field_id for op in plan(by["Full Deep Clean"], _insp())}
    assert deep == {"a", "b", "c", "d", "g"}      # never the ICC profile or structural fields


def test_preset_force_and_edit_rules():
    p = Preset("t", rules=[{"match": {"name": "ICC*"}, "action": REMOVE, "force": True},
                           {"match": {"name": "xmp:CreatorTool"}, "action": EDIT, "value": "Tool X"}])
    ops = plan(p, _insp())
    assert Operation(REMOVE, "e", explicit=True) in ops
    assert Operation(EDIT, "a", "Tool X") in ops


def test_preset_manager_crud_and_sharing(tmp_path):
    pm = PresetManager(tmp_path / "presets")
    assert len(pm.list()) == 7
    custom = pm.duplicate("Location Cleanup", "My locations")
    assert custom.name == "My locations" and not custom.builtin
    pm.rename("My locations", "Geo only")
    assert pm.get("Geo only") is not None and pm.get("My locations") is None
    pm.export("Geo only", str(tmp_path / "share.json"))
    data = json.loads((tmp_path / "share.json").read_text(encoding="utf-8"))
    assert data["metaforge_preset"] == 1
    imported = pm.import_file(str(tmp_path / "share.json"))
    assert imported.name == "Geo only (2)"
    pm.delete("Geo only")
    assert pm.get("Geo only") is None
    with pytest.raises(MetaForgeError):
        pm.delete("Full Deep Clean")
    with pytest.raises(MetaForgeError):
        pm.save(Preset("Full Deep Clean"))
    (tmp_path / "bad.json").write_text('{"metaforge_preset":1,"rules":[{"action":"format-disk"}]}')
    with pytest.raises(MetaForgeError):
        pm.import_file(str(tmp_path / "bad.json"))


# --------------------------------------------------------------------- privacy audit
def test_audit_finds_username_path_and_ids():
    kinds = {(f.kind, f.confidence) for f in audit(_insp())}
    assert ("username", "confirmed") in kinds
    assert ("filesystem path", "confirmed") in kinds
    assert ("project reference", "confirmed") in kinds
    assert ("document identifier", "confirmed") in kinds
    assert ("GPS coordinates", "confirmed") in kinds
    user = next(f for f in audit(_insp()) if f.kind == "username")
    assert user.excerpt == "JaneDoe" and user.field_id == "b"


def test_classification():
    assert classify.classify_name("xmp:CreatorTool") == "software"
    assert classify.classify_name("GPS:GPSLatitude") == "location"
    assert classify.classify_name("ExifIFD:SerialNumber") == "device"
    assert classify.classify_name("xmpMM:DocumentID") == "identifier"
    assert classify.classify_name("IFD0:Artist") == "identity"
    assert classify.classify_name("ExifIFD:DateTimeOriginal") == "timestamp"
    assert classify.is_rendering_name("IFD0:Orientation")


# ---------------------------------------------------------------------- output rules
def test_output_paths_never_point_at_the_source(tmp_path):
    src = tmp_path / "clip.mp4"
    src.write_bytes(b"x")
    assert resolve_output(str(src), OutputOptions()).name == "clip_clean.mp4"
    assert resolve_output(str(src), OutputOptions(suffix="", prefix="")) != src
    (tmp_path / "clip_clean.mp4").write_bytes(b"y")
    assert resolve_output(str(src), OutputOptions()).name == "clip_clean (2).mp4"
    out = resolve_output(str(src), OutputOptions(mode="directory", directory=str(tmp_path / "out"), suffix="",
                                                 prefix="p_"))
    assert out == tmp_path / "out" / "p_clip.mp4"
    evil = resolve_output(str(src), OutputOptions(suffix='..\\..\\evil<>:"|?*'))
    assert evil.parent == tmp_path and "\\" not in evil.name
    assert resolve_output(str(src), OutputOptions(overwrite_original=True)) == src.resolve()


def test_structure_preserved_in_other_directory(tmp_path):
    src = tmp_path / "in" / "a" / "b" / "c.jpg"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"x")
    out = resolve_output(str(src), OutputOptions(mode="directory", directory=str(tmp_path / "out"),
                                                 structure_root=str(tmp_path / "in"), suffix=""))
    assert out == tmp_path / "out" / "a" / "b" / "c.jpg"


def test_stale_temp_cleanup(tmp_path):
    dst = tmp_path / "movie_clean.mp4"
    tmp = temp_path_for(dst)
    assert tmp.suffix == ".mp4" and tmp.name.startswith(".")
    tmp.write_bytes(b"partial")
    assert cleanup_stale_temp(tmp_path) == 1 and not tmp.exists()


# ---------------------------------------------------------------- hostile containers
def _box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def test_mp4_parser_survives_hostile_sizes(tmp_path):
    good = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    cases = {
        "huge.mp4": good + struct.pack(">I4s", 0x7FFFFFFF, b"moov") + b"\x00" * 32,
        "tiny.mp4": good + struct.pack(">I4s", 4, b"moov"),
        "ext.mp4": good + struct.pack(">I4sQ", 1, b"mdat", 2 ** 62),
        "nested.mp4": good + _box(b"moov", struct.pack(">I4s", 0xFFFFFFF0, b"trak") + b"\x00" * 8),
        "garbage.mp4": bytes(range(256)) * 8,
    }
    for name, data in cases.items():
        p = tmp_path / name
        p.write_bytes(data)
        f = iso.Mp4File(str(p))
        if name != "nested.mp4":
            assert f.damaged, name
            with pytest.raises(UnsupportedOperation):
                f.write(str(tmp_path / "out.mp4"))


def test_mp4_deep_nesting_is_bounded(tmp_path):
    inner = b""
    for _ in range(200):
        inner = _box(b"udta", inner)
    p = tmp_path / "deep.mp4"
    p.write_bytes(_box(b"ftyp", b"isom\x00\x00\x00\x00") + _box(b"moov", inner))
    assert iso.Mp4File(str(p)).moov is not None


def test_png_decompression_bomb_is_refused(tmp_path):
    bomb = zlib.compress(b"\x00" * (P.MAX_TEXT + 1024))
    chunk = P.Chunk(b"zTXt", b"Comment\x00\x00" + bomb, 0)
    assert chunk.text() is None or len(chunk.text()["text"]) <= P.MAX_TEXT
    with pytest.raises(MalformedFile):
        P._inflate(bomb)


def test_no_network_or_shell_usage_in_source():
    """Offline guarantee: the application package imports no networking module and never uses a shell."""
    banned = ("import socket", "import urllib", "import requests", "import http.", "from http", "import ftplib",
              "urlopen", "shell=True", "os.system(", "import smtplib", "webbrowser")
    root = Path(__file__).resolve().parents[1] / "app"
    for py in root.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        for b in banned:
            assert b not in text, f"{b!r} found in {py.name}"


# ------------------------------------------------------- byte-exact XMP preservation
def test_xmp_edits_are_byte_exact_span_edits():
    """Removing or editing one property must leave every other byte of the packet untouched."""
    original = AE_XMP
    pk = XmpPacket.parse(original.encode("utf-8"))
    assert pk.serialize() == original.encode("utf-8")                 # parse/serialise round-trip is lossless
    pk.apply(["xmpMM:DocumentID"], {}, {})
    cut = f'\n   xmpMM:DocumentID="{DOC_ID}"'
    assert cut in original and pk.to_text() == original.replace(cut, "")
    pk = XmpPacket.parse(original)
    pk.apply(["creatorAtom:aeProjectLink/creatorAtom:fullPath"], {}, {})
    cut = f"\n    <creatorAtom:fullPath>{PRIVATE_PATH}</creatorAtom:fullPath>"
    assert pk.to_text() == original.replace(cut, "")
    pk = XmpPacket.parse(original)
    pk.apply([], {"xmp:CreatorTool": "X"}, {})
    assert pk.to_text() == original.replace(f'xmp:CreatorTool="{AE_TOOL}"', 'xmp:CreatorTool="X"', 1)


def test_xmp_odd_serialisations_survive_untouched():
    odd = ("<?xpacket begin='' id='W5M0MpCehiHzreSzNTczkc9d'?>\r\n<x:xmpmeta xmlns:x='adobe:ns:meta/'>\r\n"
           "<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>\r\n"
           "<rdf:Description rdf:about='' xmlns:my='http://example.com/ns/1.0/'  my:a = 'x &amp; y'\tmy:b=\"it's\">\r\n"
           "\t<my:c><![CDATA[1 < 2]]></my:c><!-- a comment -->\r\n\t<my:d   />\r\n\t<my:e rdf:resource='urn:x'/>\r\n"
           "</rdf:Description>\r\n</rdf:RDF>\r\n</x:xmpmeta>\r\n   \r\n<?xpacket end='w'?>\x00\x00")
    pk = XmpPacket.parse(odd.encode("utf-8"))
    props = pk.prop_map()
    assert props["my:a"].value == "x & y" and props["my:b"].value == "it's" and props["my:c"].value == "1 < 2"
    assert props["my:e"].value == "urn:x" and props["my:d"].value == ""
    assert pk.serialize() == odd.encode("utf-8")
    pk.apply(["my:b"], {"my:d": "new <v>"}, {})
    expected = odd.replace("\tmy:b=\"it's\"", "").replace("<my:d   />", "<my:d>new &lt;v&gt;</my:d>")
    assert pk.serialize() == expected.encode("utf-8")
    # UTF-16 packets keep their encoding and byte-order mark
    u16 = b"\xff\xfe" + AE_XMP.encode("utf-16-le")
    pk = XmpPacket.parse(u16)
    assert pk.serialize() == u16
    pk.apply(["xmpMM:InstanceID"], {}, {})
    assert pk.serialize().startswith(b"\xff\xfe") and "xmpMM:InstanceID" not in pk.prop_map()


def test_streamhash_output_of_old_and_new_ffmpeg_is_understood():
    from app.inspectors.ffprobe import parse_streamhash
    old = "0,v,SHA256=aaa111\n1,a,SHA256=bbb222\n"
    new = ("#format: stream checksums\n#version: 2\n#hash: SHA256\n#extradata 0,   47, 5902\n#software: Lavf63.16.100\n"
           "#tb 0: 1/10240\n#media_type 0: video\n#codec_id 0: h264\n#media_type 1: audio\n#stream#, size, hash\n"
           "0,        4234, aaa111\n1,        8991, bbb222\n")
    assert parse_streamhash(old) == parse_streamhash(new) == {"0:v": "aaa111", "1:a": "bbb222"}
