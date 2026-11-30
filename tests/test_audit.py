"""Regression tests for the defects found by the 1.3.0 code audit (silent failures, unsafe assumptions, limits)."""
from __future__ import annotations

import shutil
import struct
import threading
from pathlib import Path

import pytest

from app.containers import flvogg as FO
from app.containers import isobmff as iso
from app.containers import riffasf as R
from app.containers import tiffexif as T
from app.core import engine
from app.core import models as M
from app.core import output as O
from app.core.models import ADD, EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.inspectors import exiftool, ffprobe
from app.presets.manager import BUILTINS, plan
from app.verification import hashing, verify
from app.xmp.packet import XmpPacket
from tests import fixture_factory as F
from tests import fixture_factory2 as F2
from tests.conftest import sha

PRESET = {p.name: p for p in BUILTINS}


def run(path, ops, **kw) -> M.ProcessReport:
    return engine.process_file(str(path), ops, OutputOptions(**kw))


def ok(r: M.ProcessReport) -> M.ProcessReport:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED)])
    return r


def fields(path) -> dict[str, M.MetaField]:
    return engine.inspect_file(str(path), use_cache=False).field_map()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("audit")
    return {ext: F2.make_container(d / f"clip{ext}") for ext in (".mkv", ".ts", ".avi", ".flv")}


@pytest.fixture()
def clip(clips, tmp_path):
    def _copy(ext: str) -> Path:
        dst = tmp_path / clips[ext].name
        shutil.copyfile(clips[ext], dst)
        return dst
    return _copy


# 1 ---------------------------------------------------------------------------------------------------------
def test_an_addition_the_format_cannot_hold_is_reported(clip, work):
    src = clip(".mkv")                                       # Matroska has no XMP or EXIF
    r = run(src, [Operation(ADD, value="(c) Me", name="dc:rights", backend="xmp"),
                  Operation(ADD, value="Somebody", name="IFD0:Artist", backend="exiftool"),
                  Operation(ADD, value="kept", name="Tag:COMMENT2", backend="mkv")])
    assert r.status != M.S_SUCCESS
    missing = {x.name for x in r.results if x.status == M.V_FAILED and "not added" in x.message}
    assert missing == {"dc:rights", "IFD0:Artist"}
    assert any(v.value == "kept" for v in fields(r.output).values()) if r.output else True
    good = ok(run(work("jpeg"), [Operation(ADD, value="(c) Me", name="dc:rights", backend="xmp"),
                                 Operation(ADD, value="note", name="Comment", backend="segment")]))
    assert not [x for x in good.results if x.status == M.V_FAILED]


# 2 ---------------------------------------------------------------------------------------------------------
def test_parallel_jobs_never_share_a_destination(lib, tmp_path):
    a, b = tmp_path / "100" / "IMG_0001.jpg", tmp_path / "101" / "IMG_0001.jpg"
    for p in (a, b):
        p.parent.mkdir()
        shutil.copyfile(lib["jpeg"], p)
    out = tmp_path / "out"
    first = O.claim(out / "x.jpg")
    second = O.claim(out / "x.jpg")
    assert first != second and O.unique_path(out / "x.jpg") not in (first, second)
    O.release(first, second)
    assert O.claim(out / "x.jpg") == first
    O.release(first)
    reports: list[M.ProcessReport] = []
    gate = threading.Barrier(2)

    def job(p: Path) -> None:
        gate.wait()
        insp = engine.inspect_file(str(p))
        reports.append(engine.process_file(str(p), plan(PRESET["Full Deep Clean"], insp),
                                           OutputOptions(mode="directory", directory=str(out), suffix="_clean")))
    threads = [threading.Thread(target=job, args=(p,)) for p in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [r.status for r in reports] == [M.S_SUCCESS] * 2
    outputs = {r.output for r in reports}
    assert len(outputs) == 2 and all(Path(o).is_file() for o in outputs)
    assert not list(out.glob(".*mftmp*"))


# 3 ---------------------------------------------------------------------------------------------------------
def test_second_directory_of_a_tiff_is_a_page_not_a_thumbnail(tmp_path):
    from PIL import Image
    src = tmp_path / "pages.tif"
    pages = [Image.new("RGB", (40, 30), c) for c in ((200, 0, 0), (0, 200, 0), (0, 0, 200))]
    pages[0].save(src, "TIFF", save_all=True, append_images=pages[1:])
    exiftool.write_tags(str(src), ["-IFD0:Artist=Jane Doe", "-IFD1:Artist=Jane Doe", "-IFD0:Software=Tool"])
    assert hashing.pixel_fingerprint(str(src))["frames"] == 3
    insp = engine.inspect_file(str(src))
    f = insp.field_map()
    assert f["et:IFD1:ImageWidth"].protected and f["et:IFD1:ImageWidth"].category == "structure"
    assert f["et:IFD1:Artist"].removable and not f["et:IFD1:Artist"].protected
    r = ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
    assert hashing.pixel_fingerprint(r.output)["frames"] == 3 and b"Jane Doe" not in Path(r.output).read_bytes()
    # the engine itself: unlinking the second directory keeps what follows it reachable
    blob = T.TiffBlob(bytearray(src.read_bytes()), 0)
    third = blob.ifds["IFD1"].next_ifd
    assert third and blob.remove_ifd("IFD1") and blob.ifds["IFD0"].next_ifd == third


# 6, 7 ------------------------------------------------------------------------------------------------------
def test_missing_results_for_the_output_fail_verification(clip, monkeypatch):
    src = clip(".mkv")
    ops = [Operation(EDIT, "mkv:/Info/Title", "x")]
    real = ffprobe.stream_hashes
    monkeypatch.setattr(ffprobe, "stream_hashes", lambda p, c=None: real(p, c) if Path(p) == src else None)
    r = run(src, ops)
    assert r.status == M.S_FAILED and any("could not hash those of the output" in c["detail"] for c in r.checks)
    monkeypatch.setattr(ffprobe, "stream_hashes", real)
    # the output does not decode cleanly, the original reports something else: that is a failure ...
    monkeypatch.setattr(ffprobe, "decode_check",
                        lambda p, c=None: (False, "harmless warning") if Path(p) == src else (False, "output is broken"))
    r = run(src, ops, suffix="_a")
    assert r.status == M.S_FAILED and any(c["ok"] is False and "decodes" in c["name"] for c in r.checks)
    # ... identical decoder messages are not
    monkeypatch.setattr(ffprobe, "decode_check", lambda p, c=None: (False, f"[matroska @ 0x1f3] {Path(p).name}: odd"))
    r = run(src, ops, suffix="_b")
    assert r.status == M.S_SUCCESS and any(c["ok"] is None and "same messages" in c["detail"] for c in r.checks)


def test_payload_hash_failure_is_not_a_note(clip, monkeypatch):
    src = clip(".mkv")
    from app.formats.matroska import MatroskaAdapter

    def boom(self, path, ctx, role="before"):
        raise RuntimeError("cannot hash")
    monkeypatch.setattr(MatroskaAdapter, "payload_hashes", boom)
    r = run(src, [Operation(EDIT, "mkv:/Info/Title", "x")])
    assert r.status == M.S_FAILED and any(c["ok"] is False and "could be hashed" in c["name"] for c in r.checks)


# 9 ---------------------------------------------------------------------------------------------------------
def test_bytes_behind_the_last_transport_packet_are_kept(clip):
    src = clip(".ts")
    with open(src, "ab") as f:
        f.write(b"PARTIAL-PACKET-TAIL" * 3)                  # 57 bytes: not a whole packet
    h = sha(src)
    r = ok(run(src, [Operation(EDIT, "ts:/service[1]/name", "Renamed")]))
    out = Path(r.output).read_bytes()
    assert len(out) == src.stat().st_size and out.endswith(b"PARTIAL-PACKET-TAIL" * 3) and sha(src) == h


# 11, 12 ----------------------------------------------------------------------------------------------------
def test_constant_sample_sizes_are_not_expanded(tmp_path):
    sizes = iso.SampleSizes(4, 500_000_000)                  # half a billion PCM frames
    assert len(sizes) == 500_000_000 and sizes.total(10, 1000) == 4000 and sizes.size(7) == 4
    assert sizes.total(499_999_999, 50) == 4
    scaled = iso.SampleSizes(1, 1000, None, iso.Fraction(34, 64))        # IMA4: 34 bytes per 64 samples
    assert scaled.total(0, 64) == 34 and scaled.total(0, 1000) == 532
    table = iso.SampleSizes(table=[3, 5, 7, 11])
    assert table.total(1, 2) == 12 and table.total(2, 99) == 18 and len(table) == 4
    src = tmp_path / "pcm.mov"
    F2.ff([*F2.SRC, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "pcm_s16le", str(src)])
    mp4 = iso.Mp4File(str(src))
    assert iso.unreferenced_ranges(mp4) in ([], None) or sum(e - s for s, e in iso.unreferenced_ranges(mp4)) < 64
    assert "box:/mdat#unreferenced" not in fields(src)
    ok(run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src)))))


# 13 --------------------------------------------------------------------------------------------------------
def test_encoder_string_of_every_spliced_encode_is_found(tmp_path):
    parts = []
    for n in (1, 2):
        p = tmp_path / f"part{n}.mp4"
        F2.ff(["-f", "lavfi", "-i", f"testsrc=size=160x120:rate=25:duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
               "-preset", "ultrafast", "-g", "25", "-crf", str(20 + n), "-bsf:v", "h264_mp4toannexb", "-f", "h264",
               str(p.with_suffix(".h264"))])
        parts.append(p.with_suffix(".h264").read_bytes())
    joined = tmp_path / "joined.h264"
    joined.write_bytes(parts[0] + parts[1])
    src = tmp_path / "spliced.mp4"
    F2.ff(["-fflags", "+genpts", "-r", "25", "-i", str(joined), "-c", "copy", str(src)])
    assert src.read_bytes().count(b"x264 - core") == 2
    f = fields(src)["bs:/x264"]
    assert "2 occurrence" in f.location
    r = ok(run(src, [Operation(REMOVE, f.id, explicit=True)]))
    assert b"x264 - core" not in Path(r.output).read_bytes() and r.media_verdict == M.M_DECODED_IDENTICAL


# 14 --------------------------------------------------------------------------------------------------------
def test_exiftool_failure_is_visible(work, monkeypatch):
    src = work("jpeg")

    class Dead:
        returncode, stdout, stderr = 1, b"", b"Error: File is locked"
    monkeypatch.setattr(exiftool, "_run", lambda *a, **k: Dead())
    insp = engine.inspect_file(str(src), use_cache=False)
    assert any("ExifTool could not read this file" in w and "locked" in w for w in insp.warnings)
    assert insp.technical["exiftool_error"]


# 16 --------------------------------------------------------------------------------------------------------
def test_property_operations_apply_on_top_of_a_raw_xmp_edit(work):
    src = work("ae")                                         # its XMP has a document id
    packet = F.AE_XMP.replace(F.AE_TOOL, "Raw Tool 1.0")
    r = ok(run(src, [Operation(EDIT, "xmp-packet", packet), Operation(REMOVE, "xmp:xmpMM:DocumentID"),
                     Operation(ADD, value="(c) Me", name="dc:rights", backend="xmp")]))
    g = fields(r.output)
    assert g["xmp:xmp:CreatorTool"].value == "Raw Tool 1.0" and "xmp:xmpMM:DocumentID" not in g
    assert any(k.startswith("xmp:dc:rights") and v.value == "(c) Me" for k, v in g.items())


# 18, 19 ----------------------------------------------------------------------------------------------------
def test_truncated_avi_and_patches_across_read_boundaries(clip, tmp_path, monkeypatch):
    src = clip(".avi")
    data = src.read_bytes()
    cut = tmp_path / "cut.avi"
    cut.write_bytes(data[:len(data) - 4097])                 # recording interrupted in the middle of the index
    avi = R.AviFile(str(cut))
    avi.write(str(tmp_path / "copy.avi"))                    # used to read past the end of the file
    assert avi.media_sha256()
    # a patch that straddles two reads is applied in both
    blob = tmp_path / "blob.bin"
    blob.write_bytes(bytes(range(256)) * 40)
    monkeypatch.setattr(R, "CHUNK", 1000)
    out = bytearray()
    with open(blob, "rb") as f:
        R._copy(f, None, 0, 10240, sink=out.extend, patches=[(995, b"ABCDEFGHIJ"), (2999, b"xy")])
    assert out[995:1005] == b"ABCDEFGHIJ" and out[2999:3001] == b"xy" and len(out) == 10240


# 22 --------------------------------------------------------------------------------------------------------
def test_flv_script_tag_that_cannot_be_decoded_is_listed(clip):
    src = clip(".flv")
    data = bytearray(src.read_bytes())
    body = b"\x02\x00\x06onAMF3\x11\x09\x01PRIVATE-AMF3-PAYLOAD"            # second value uses an AMF3 type marker
    tag = bytes([18]) + len(body).to_bytes(3, "big") + bytes(7) + body
    data += tag + struct.pack(">I", len(tag))
    src.write_bytes(bytes(data))
    insp = engine.inspect_file(str(src), use_cache=False)
    opaque = [f for f in insp.fields if "could not be decoded" in f.value]
    assert len(opaque) == 1 and opaque[0].removable and any("could not be decoded" in w for w in insp.warnings)
    r = ok(run(src, [Operation(REMOVE, opaque[0].id)]))
    assert b"PRIVATE-AMF3-PAYLOAD" not in Path(r.output).read_bytes()
    assert FO.FlvFile(r.output).media_sha256() == FO.FlvFile(str(src)).media_sha256()


# 27 --------------------------------------------------------------------------------------------------------
def test_padding_behind_the_last_box_does_not_block_editing(work):
    src = work("ae")
    with open(src, "ab") as f:
        f.write(bytes(4096))                                 # zero padding, as some recorders leave it
    mp4 = iso.Mp4File(str(src))
    assert not mp4.damaged and mp4.trailing[1] - mp4.trailing[0] == 4096
    r = ok(run(src, plan(PRESET["After Effects Privacy"], engine.inspect_file(str(src)))))
    assert Path(r.output).read_bytes().endswith(bytes(4096))
    # a recording cut off inside its media data is different: its tables point into the missing part
    cut = src.with_name("cut.mp4")
    whole = work("mp4").read_bytes() if False else src.read_bytes()[:-4096]
    mdat = next(b for b in iso.Mp4File(str(work("ae", "probe.mp4"))).top if b.type == b"mdat")
    cut.write_bytes(whole[:mdat.offset + mdat.size - 2000] if mdat.offset + mdat.size == len(whole) else whole)
    if mdat.offset + mdat.size == len(whole):
        damaged = iso.Mp4File(str(cut))
        assert damaged.damaged
        assert run(cut, [Operation(EDIT, "box:/moov/mvhd#creation_time", "2024-02-29T12:00:00Z")]).status == M.S_FAILED


# 34 --------------------------------------------------------------------------------------------------------
def test_adding_a_keyword_keeps_the_existing_ones():
    xml = ('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
           ' <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
           '  <dc:subject>\n   <rdf:Bag>\n    <rdf:li>alpha</rdf:li>\n    <rdf:li>beta</rdf:li>\n   </rdf:Bag>\n  </dc:subject>\n'
           '  <dc:title>\n   <rdf:Alt>\n    <rdf:li xml:lang="x-default">Old</rdf:li>\n   </rdf:Alt>\n  </dc:title>\n'
           ' </rdf:Description>\n</rdf:RDF></x:xmpmeta>')
    pk = XmpPacket.parse(xml.encode())
    assert not pk.apply([], {}, {"dc:subject": "gamma", "dc:title": "New"})
    got = {k: v.value for k, v in pk.prop_map().items() if not v.is_container}
    assert [got[f"dc:subject[{i}]"] for i in (1, 2, 3)] == ["alpha", "beta", "gamma"] and got["dc:title[1]"] == "New"
    assert "    <rdf:li>gamma</rdf:li>\n   </rdf:Bag>" in pk.serialize().decode()
    assert not pk.apply([], {}, {"dc:subject": "beta"}) and len([k for k in pk.prop_map() if k.startswith("dc:subject[")]) == 3
    assert XmpPacket.validate(pk.serialize().decode()) is None


# 37, 43 ----------------------------------------------------------------------------------------------------
def test_dates_after_2040_and_oversized_text(work):
    src = work("ae")
    r = ok(run(src, [Operation(EDIT, "box:/moov/mvhd#creation_time", "2100-01-02T03:04:05Z")]))
    assert fields(r.output)["box:/moov/mvhd#creation_time"].value == "2100-01-02T03:04:05Z"
    mvhd = iso.Mp4File(r.output).moov.find(b"mvhd")
    assert mvhd.raw[0] == 1 and len(mvhd.raw) == len(iso.Mp4File(str(src)).moov.find(b"mvhd").raw) + 12
    assert exiftool.read_tags(r.output)["QuickTime:CreateDate"].startswith("2100:01:02")
    good, err = ffprobe.decode_check(r.output)
    assert good, err
    assert ffprobe.probe(r.output)["format"]["duration"] == ffprobe.probe(str(src))["format"]["duration"]
    long = run(src, [Operation(ADD, value="x" * 70000, name="UserData:Comment", backend="box")], suffix="_long")
    assert long.status != M.S_SUCCESS and not any("Unexpected error" in e for e in long.errors)
    assert any("65535" in e for e in long.errors)


# ---- audit 20: HEIF / AVIF boxes outside the item structure (vendor uuid boxes, C2PA manifests)
def _avif_with_boxes(tmp_path, lib) -> Path:
    from PIL import features
    if not features.check("avif"):
        pytest.skip("Pillow was built without AVIF support")
    import struct
    from tests import fixture_factory2 as F2
    from app.containers.isobmff import C2PA_UUID
    p = tmp_path / "boxes.avif"
    F2.make_avif(p, lib["jpeg"])

    def uuid_box(uuid: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 24 + len(payload), b"uuid") + uuid + payload
    vendor = bytes(range(16))
    with open(p, "ab") as f:
        f.write(uuid_box(vendor, b"vendor-secret-one " * 4))
        f.write(uuid_box(C2PA_UUID, b"\x00\x00\x00\x00manifest\x00" + b"claim-generator: SomeApp 1.0 " * 3))
        f.write(uuid_box(vendor, b"vendor-secret-two " * 4))
    return p


def test_heif_standalone_boxes_are_listed_and_removed_in_place(tmp_path, lib):
    from PIL import Image
    p = _avif_with_boxes(tmp_path, lib)
    insp = engine.inspect_file(str(p))
    extra = [f for f in insp.fields if f.id.startswith("hbox:")]
    vendor = bytes(range(16)).hex()
    assert [f.id for f in extra] == [f"hbox:uuid-{vendor}#0", "hbox:uuid-d8fec3d61b0e483c92975828877ec481#0",
                                     f"hbox:uuid-{vendor}#1"]
    assert extra[1].category == "provenance" and insp.provenance
    r = engine.process_file(str(p), [Operation(REMOVE, f.id) for f in extra], OutputOptions())
    assert r.status == M.S_SUCCESS, (r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results if x.status == M.V_FAILED])
    out = Path(r.output).read_bytes()
    assert len(out) == p.stat().st_size and b"vendor-secret" not in out and b"claim-generator" not in out
    assert not [f for f in engine.inspect_file(r.output).fields if f.id.startswith("hbox:")]
    assert Image.open(r.output).tobytes() == Image.open(p).tobytes()


def test_heif_removing_one_of_two_equal_boxes_keeps_the_other(tmp_path, lib):
    p = _avif_with_boxes(tmp_path, lib)
    vendor = bytes(range(16)).hex()
    r = engine.process_file(str(p), [Operation(REMOVE, f"hbox:uuid-{vendor}#0")], OutputOptions())
    assert r.status == M.S_SUCCESS, (r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED)])
    out = Path(r.output).read_bytes()
    assert b"vendor-secret-one" not in out and b"vendor-secret-two" in out and b"claim-generator" in out
    left = [f.id for f in engine.inspect_file(r.output).fields if f.id.startswith("hbox:")]
    assert left == ["hbox:uuid-d8fec3d61b0e483c92975828877ec481#0", f"hbox:uuid-{vendor}#0"]


# ---- audit 26: QuickTime international text with one record per language
def test_udta_text_with_several_languages(tmp_path):
    src = F.make_video(tmp_path / "lang.mov", audio=False, bitexact=True)
    mp4 = iso.Mp4File(str(src))
    udta = mp4.moov.find(b"udta")
    rec = lambda lang, text: struct.pack(">HH", len(text.encode()), lang) + text.encode()   # noqa: E731
    box = iso.make_qt_text(b"\xa9nam", "x")
    box.raw = rec(0x15C7, "Private title") + rec(0x1564, "Privater Titel")
    if udta is None:
        udta = iso.Box(b"udta", None, 0, 8)
        udta.children, udta.parent = [], mp4.moov
        mp4.moov.children.append(udta)
    box.parent = udta
    udta.children.append(box)
    mp4.snapshot()
    two = tmp_path / "two.mov"
    mp4.write(str(two))
    insp = engine.inspect_file(str(two))
    f = next(x for x in insp.fields if x.id.endswith("nam") and x.group == "UserData")
    assert f.value == "Private title / Privater Titel" and "2 language versions" in f.note
    r = ok(run(two, [Operation(EDIT, f.id, "Public")]))
    raw = Path(r.output).read_bytes()
    assert b"Privater Titel" not in raw and b"Private title" not in raw and b"Public" in raw
    r = ok(run(two, [Operation(REMOVE, f.id)]))
    assert b"Privater" not in Path(r.output).read_bytes()


# ---- audit 36: the 'keys' table is compacted without rewriting the surviving entries
def test_keys_table_entries_survive_verbatim():
    keys = iso.Box(b"keys", None, 0, 8)
    e1 = struct.pack(">I4s", 8 + 5, b"mdta") + b"alpha"
    e2 = struct.pack(">I4s", 8 + 6, b"udta") + b"b\xe9ta!!"[:6]                   # other namespace, not UTF-8
    e3 = struct.pack(">I4s", 8 + 5, b"mdta") + b"gamma"
    keys.raw = bytes(4) + struct.pack(">I", 3) + e1 + e2 + e3
    ilst = iso.Box(b"ilst", None, 0, 8)
    ilst.children = [iso.make_ilst_text_item(struct.pack(">I", 2), "two"),
                     iso.make_ilst_text_item(struct.pack(">I", 3), "three")]
    meta = iso.Box(b"meta", None, 0, 8)
    meta.children = [keys, ilst]
    assert iso.key_entries(keys) == [e1, e2, e3]
    iso.compact_keys(meta)
    assert keys.raw == bytes(4) + struct.pack(">I", 2) + e2 + e3
    assert [int.from_bytes(i.type, "big") for i in ilst.children] == [1, 2]


# ---- audit 33: chunks inside the AVI header lists are listed and removable
def test_avi_header_chunks_are_listed(tmp_path, lib2_avi):
    avi = R.AviFile(str(lib2_avi))
    strl = avi.hdrl.find(b"LIST", b"strl")
    strl.children.append(R.RChunk(b"strd", data=b"AVIF" + b"CameraMaker SerialNo 12345 " * 3 + b"\x00"))
    avi.hdrl.children.append(R.RChunk(b"vndr", data=b"vendor private block: owner Jane Doe\x00\x00"))
    p = tmp_path / "hdr.avi"
    avi.write(str(p))
    insp = engine.inspect_file(str(p))
    ids = {f.id: f for f in insp.fields}
    assert "avi:/hdrl/strl[1]/strd" in ids and "avi:/hdrl/vndr" in ids
    assert ids["avi:/hdrl/strl[1]/strd"].stream_level and "Jane Doe" in ids["avi:/hdrl/vndr"].value
    r = ok(run(p, [Operation(REMOVE, "avi:/hdrl/vndr"), Operation(REMOVE, "avi:/hdrl/strl[1]/strd", explicit=True)]))
    raw = Path(r.output).read_bytes()
    assert b"Jane Doe" not in raw and b"SerialNo" not in raw
    assert R.AviFile(r.output).media_sha256() == R.AviFile(str(p)).media_sha256()


@pytest.fixture()
def lib2_avi(tmp_path):
    p = tmp_path / "clip.avi"
    F2.ff(F2.SRC + ["-c:v", "mpeg4", "-c:a", "mp3", "-metadata", "title=Private title", str(p)])
    return p


# ---- audit 25: service description tables spread over several packets / sections / tables
def _sdt(table: int, tsid: int, number: int, last: int, services, version: int = 3) -> bytes:
    from app.containers import tsmxf as X
    body = b""
    for sid, provider, name in services:
        inner = bytes([1, len(provider)]) + provider + bytes([len(name)]) + name
        desc = bytes([0x48, len(inner)]) + inner + b"\x5f\x04\x00\x00\x00\x28"          # + a private descriptor
        body += struct.pack(">H", sid) + b"\xfc" + struct.pack(">H", 0x8000 | len(desc)) + desc
    prefix = struct.pack(">H", tsid) + bytes([0xC1 | (version << 1), number, last]) + struct.pack(">H", 1) + b"\xff"
    sec = bytes([table]) + struct.pack(">H", 0xF000 | (len(prefix) + len(body) + 4)) + prefix + body
    return sec + struct.pack(">I", X.crc32_mpeg(sec))


def _psi_packets(sections: list[bytes], cc: int) -> list[bytes]:
    """Reference packetiser (independent of the code under test)."""
    stream, starts, at = b"".join(sections), [], 0
    for s in sections:
        starts.append(at)
        at += len(s)
    out, pos = [], 0
    while pos < len(stream):
        nxt = next((x for x in starts if x >= pos), None)
        if nxt is not None and nxt - pos <= 182:
            data, pusi = bytes([nxt - pos]) + stream[pos:pos + 183], 0x40
            pos += 183
        else:
            assert nxt is None or nxt - pos != 183, "fixture hits the boundary case"
            data, pusi = stream[pos:pos + 184], 0
            pos += 184
        out.append(bytes([0x47, pusi, 0x11, 0x10 | (cc & 15)]) + data.ljust(184, b"\xff"))
        cc += 1
    return out


def _psi_sections(data: bytes) -> list[bytes]:
    """Reference demultiplexer for PID 0x0011: every complete section in the file, in order."""
    out, buf = [], None
    for i in range(0, len(data) - 187, 188):
        pkt = data[i:i + 188]
        if pkt[0] != 0x47 or ((pkt[1] & 0x1F) << 8 | pkt[2]) != 0x11:
            continue
        p = 4 + (1 + pkt[4] if pkt[3] & 0x20 else 0)
        payload = pkt[p:]
        if pkt[1] & 0x40:
            ptr = payload[0]
            if buf is not None:
                buf += payload[1:1 + ptr]
            payload = payload[1 + ptr:]
            if buf:
                out.append(buf)
            buf = b""
        if buf is None:
            continue
        buf += payload
        while len(buf) >= 3 and buf[0] != 0xFF:
            n = 3 + (((buf[1] & 0x0F) << 8) | buf[2])
            if len(buf) < n:
                break
            out.append(buf[:n])
            buf = buf[n:]
        if buf[:1] == b"\xff":
            buf = None
    return [s for s in out if s]


@pytest.fixture()
def big_sdt(clip, tmp_path):
    """A real FFmpeg stream whose service table is replaced by two long sections, a bouquet table and a table
    describing another transport stream."""
    data = clip(".ts").read_bytes()
    packets = [data[i:i + 188] for i in range(0, len(data), 188)]
    packets = [p for p in packets if ((p[1] & 0x1F) << 8 | p[2]) != 0x11]
    many = [(100 + n, b"Provider %d Jane Doe" % n, b"Private Channel Number %d of Jane" % n) for n in range(7)]
    sec0 = _sdt(0x42, 1, 0, 1, many[:4])
    sec1 = _sdt(0x42, 1, 1, 1, many[4:])
    bat = bytes([0x4A]) + struct.pack(">H", 0xF000 | 13) + b"\x00\x07\xc1\x00\x00\xf0\x00\xf0\x00"
    bat += struct.pack(">I", __import__("app.containers.tsmxf", fromlist=["x"]).crc32_mpeg(bat))
    other = _sdt(0x46, 9, 0, 0, [(900, b"Elsewhere", b"Other Network Channel")])
    assert len(sec0) > 184 and len(sec1) > 100
    cycle_a = _psi_packets([sec0, sec1, bat], 0)
    cycle_b = _psi_packets([other], len(cycle_a))
    assert len(cycle_a) >= 3
    third = len(packets) // 3
    out = cycle_a + cycle_b + packets[:third] + _psi_packets([sec0, sec1, bat], 5) + packets[third:2 * third] \
        + _psi_packets([other], 9) + _psi_packets([sec0, sec1, bat], 10) + packets[2 * third:]
    p = tmp_path / "broadcast.ts"
    p.write_bytes(b"".join(out))
    return p, sec0, sec1, bat, other


def test_ts_service_tables_over_several_packets_and_sections(big_sdt, tmp_path):
    from app.containers import tsmxf as X
    p, sec0, sec1, bat, other = big_sdt
    ts = X.TsFile(str(p))
    assert [s.service_id for s in ts.services] == [100, 101, 102, 103, 104, 105, 106, 900]
    assert ts.spanning and ts.sections_seen == 3
    ts.services[1].name = b"Short"                                   # in the first section (shrinks)
    ts.services[5].name = b"A slightly longer public channel name"   # in the second section (grows)
    ts.services[5].provider = b""
    dst = tmp_path / "out.ts"
    count = ts.write(str(dst))
    src_data, out_data = p.read_bytes(), dst.read_bytes()
    assert len(out_data) == len(src_data) and count >= 9
    # every packet of another PID is byte-identical; the table packets keep their headers' continuity counters
    for i in range(0, len(src_data), 188):
        a, b = src_data[i:i + 188], out_data[i:i + 188]
        if ((a[1] & 0x1F) << 8 | a[2]) != 0x11:
            assert a == b
        else:
            assert a[0] == b[0] and a[2] == b[2] and a[3] & 0x0F == b[3] & 0x0F
    secs = _psi_sections(out_data)
    assert all(X.crc32_mpeg(s) == 0 for s in secs)
    assert secs.count(bat) == 3 and secs.count(other) == 2          # untouched tables survive bit for bit
    assert sec0 not in secs and sec1 not in secs
    again = X.TsFile(str(dst))
    assert again.services[1].name == b"Short" and again.services[5].provider == b""
    assert again.services[5].name == b"A slightly longer public channel name"
    assert [s.name for i, s in enumerate(again.services) if i not in (1, 5)] == \
        [s.name for i, s in enumerate(X.TsFile(str(p)).services) if i not in (1, 5)]
    assert b"Private Channel Number 1 of Jane" not in out_data and b"Provider 5 Jane Doe" not in out_data
    first0 = [s for s in secs if s[0] == 0x42 and s[6] == 0]
    assert len(first0) == 3 and len(set(first0)) == 1 and (first0[0][5] >> 1) & 0x1F == 4      # version 3 -> 4
    # an edit that cannot fit into the packets carrying the table is refused, nothing is written half-way
    ts = X.TsFile(str(p))
    ts.services[0].name = b"x" * 250
    with pytest.raises(M.UnsupportedOperation):
        ts.write(str(tmp_path / "never.ts"))


def test_ts_multi_section_edit_through_the_engine(big_sdt):
    p = big_sdt[0]
    insp = engine.inspect_file(str(p))
    names = [f for f in insp.fields if f.id.startswith("ts:/service[") and f.id.endswith("/name")]
    assert len(names) == 8 and names[6].value == "Private Channel Number 6 of Jane"
    r = ok(run(p, [Operation(EDIT, names[6].id, "Public"), Operation(REMOVE, "ts:/service[7]/provider"),
                   Operation(EDIT, "ts:/service[8]/name", "Elsewhere TV")]))
    out = Path(r.output).read_bytes()
    assert b"Private Channel Number 6 of Jane" not in out and b"Provider 6 Jane Doe" not in out
    assert b"Other Network Channel" not in out and b"Elsewhere TV" in out


# ---- audit 38: MXF header metadata repeated in further partitions
def test_mxf_metadata_copies_in_other_partitions_are_edited_too(tmp_path):
    from app.containers import tsmxf as X
    src = F2.make_container(tmp_path / "clip.mxf")
    data = src.read_bytes()
    first = X.MxfFile(str(src))
    assert len(first.regions) == 1 and first.partitions >= 2
    region = first.regions[0]
    meta = data[region.start:region.start + region.size]
    total = struct.unpack(">I", data[-4:])[0]
    rip = data[-total:]
    assert rip[:16] == X.RIP_KEY
    rlen, rn = X.read_ber(rip, 16)
    entries = rip[16 + rn:16 + rn + rlen - 4]
    plen, n = X.read_ber(data, 16)
    pack = bytearray(data[16 + n:16 + n + plen])
    footer = struct.unpack_from(">Q", pack, 24)[0]
    at = len(data) - total                                   # the extra partition replaces the old index pack
    key = bytearray(data[:16])
    key[13] = 0x03                                           # body partition
    struct.pack_into(">QQQQQ", pack, 8, at, footer, footer, len(meta), 0)
    struct.pack_into(">IQI", pack, 48, 0, 0, 0)
    part = bytes(key) + X.enc_ber(len(pack), 4) + bytes(pack) + meta
    entries += struct.pack(">IQ", 0, at)
    new_rip = X.RIP_KEY + X.enc_ber(len(entries) + 4, 4) + entries
    new_rip += struct.pack(">I", len(new_rip) + 4)
    p = tmp_path / "copies.mxf"
    p.write_bytes(data[:at] + part + new_rip)
    mxf = X.MxfFile(str(p))
    assert len(mxf.regions) == 2 and mxf.partitions == first.partitions + 1
    insp = engine.inspect_file(str(p))
    company = next(f for f in insp.fields if f.id == "mxf:/Identification[1]/CompanyName")
    old = company.value.encode("utf-16-be")
    assert data.count(old) >= 1 and p.read_bytes().count(old) == 2 * data.count(old)
    r = ok(run(p, [Operation(EDIT, company.id, "Nobody"), Operation(REMOVE, "mxf:/Identification[1]/ProductName")]))
    out = Path(r.output).read_bytes()
    assert old not in out and out.count("Nobody".encode("utf-16-be")) == 2
    assert len(out) == p.stat().st_size
    assert X.MxfFile(r.output).media_sha256() == mxf.media_sha256()
    # a copy that is not affected by the operations is written back bit for bit
    r = ok(run(src, [Operation(EDIT, company.id, "Nobody")]))
    assert len(Path(r.output).read_bytes()) == len(data)
