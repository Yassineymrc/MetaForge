"""End-to-end tests on real (synthetic) media files. Numbers refer to the QA checklist in docs/TESTING.md."""
from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from app.containers import isobmff as iso
from app.containers import jpeg as J
from app.containers import png as P
from app.containers import webp as W
from app.core import engine
from app.core import models as M
from app.core.models import ADD, EDIT, REMOVE, Context, Operation
from app.core.output import OutputOptions
from app.inspectors import exiftool, ffprobe
from app.presets.manager import BUILTINS, plan
from app.utilities import tools
from app.verification import hashing, report as report_mod
from app.xmp.packet import XmpPacket
from tests import fixture_factory as F
from tests.conftest import sha

PRESET = {p.name: p for p in BUILTINS}
FULLPATH = "xmp:creatorAtom:aeProjectLink/creatorAtom:fullPath"


def run(path, ops, **kw) -> M.ProcessReport:
    ctx = kw.pop("ctx", None)
    return engine.process_file(str(path), ops, OutputOptions(**kw), ctx)


def fields(path) -> dict[str, M.MetaField]:
    return engine.inspect_file(str(path), use_cache=False).field_map()


def assert_ok(r: M.ProcessReport) -> None:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED)])
    assert Path(r.output).is_file()


def raw_contains(path, text: str) -> bool:
    data = Path(path).read_bytes()
    return any(text.encode(enc) in data for enc in ("utf-8", "utf-16-le", "utf-16-be"))


# ---- 1. full metadata cleaning ---------------------------------------------------------------
@pytest.mark.parametrize("key", ["ae", "ae_fast", "premiere", "ffmpeg_mp4", "mov", "jpeg", "png", "webp", "gif", "tiff"])
def test_01_full_deep_clean(work, key):
    src = work(key)
    before_hash = sha(src)
    insp = engine.inspect_file(str(src))
    ops = plan(PRESET["Full Deep Clean"], insp)
    assert ops
    r = run(src, ops)
    assert_ok(r)
    assert sha(src) == before_hash
    after = engine.inspect_file(r.output)
    assert not [f for f in after.findings if f.severity == "high"], [f.to_dict() for f in after.findings]
    for needle in ("JaneDoe", "Jane Doe", "TestCam", "SN-0012345678", F.DOC_ID):
        assert not raw_contains(r.output, needle), needle
    # GIF has no separate payload hash: identical decoded frames is the strongest available proof
    assert r.media_verdict in ((M.M_BYTE_IDENTICAL, M.M_DECODED_IDENTICAL) if key == "gif" else (M.M_BYTE_IDENTICAL,))


# ---- 2/3/4. selective removal, Adobe preservation, private path ----------------------------------
def test_02_remove_one_field_preserve_everything_else(work):
    src = work("ae_fast")
    before = fields(src)
    r = run(src, [Operation(REMOVE, "xmp:xmpMM:DocumentID")])
    assert_ok(r)
    after = fields(r.output)
    assert "xmp:xmpMM:DocumentID" not in after
    for fid, f in before.items():
        if fid in ("xmp:xmpMM:DocumentID", "xmp-packet") or f.backend == "exiftool":
            continue
        assert after[fid].value == f.value, fid
    statuses = {x.status for x in r.results}
    assert statuses <= {M.V_PRESERVED, M.V_PROTECTED, M.V_REMOVED}
    assert sum(1 for x in r.results if x.status == M.V_REMOVED) == 1


@pytest.mark.parametrize("key,preset", [("ae", "After Effects Privacy"), ("ae_fast", "After Effects Privacy"),
                                        ("premiere", "Premiere Pro Privacy")])
def test_03_04_adobe_signatures_kept_private_path_removed(work, key, preset):
    src = work(key)
    insp = engine.inspect_file(str(src))
    tool = insp.field_map()["xmp:xmp:CreatorTool"].value
    r = run(src, plan(PRESET[preset], insp), suffix="_private")
    assert_ok(r)
    after = fields(r.output)
    assert after["xmp:xmp:CreatorTool"].value == tool
    assert after["xmp:x:xmptk"].value == F.AE_TOOLKIT
    assert after["box:/moov/trak[1]/mdia/hdlr#name"].value == "Mainconcept Video Media Handler"
    assert after["box:/moov/trak[2]/mdia/hdlr#name"].value == "Mainconcept MP4 Sound Media Handler"
    assert after["xmp:xmpMM:History"].value == "(Seq, 3 items)"
    assert after["xmp:xmpMM:History[1]/stEvt:softwareAgent"].value == tool
    assert after["xmp:xmpDM:videoFrameRate"].value == "30.000000"
    assert after["xmp:creatorAtom:aeProjectLink/creatorAtom:compositionID"].value == "1"
    assert FULLPATH not in after and "xmp:xmpMM:DocumentID" not in after
    for needle in ("JaneDoe", "ClientWork", "Secret Project", "promo_final_v3", F.DOC_ID):
        assert not raw_contains(r.output, needle), needle
    # independent confirmation with ExifTool
    tags = exiftool.read_tags(r.output)
    assert tags["XMP:XMP-xmp:CreatorTool"] == tool
    assert not any("JaneDoe" in v for v in tags.values())
    assert not any("ffmpeg" in v.lower() or "lavf" in v.lower() for k, v in tags.items()
                   if "CompressorName" not in k and "Encoder" not in k.split(":")[-1])
    # namespace structure retained
    xml = engine.inspect_file(r.output).xmp_packets[0][1]
    for ns in ("xmlns:xmpDM", "xmlns:stEvt", "xmlns:creatorAtom", "xmlns:xmpMM"):
        assert ns in xml


def test_02b_remove_history_item_keeps_the_others(work):
    src = work("ae")
    r = run(src, [Operation(REMOVE, "xmp:xmpMM:History[1]")])
    assert_ok(r)
    after = fields(r.output)
    assert after["xmp:xmpMM:History"].value == "(Seq, 2 items)"
    assert after["xmp:xmpMM:History[2]/stEvt:changed"].value == "/metadata"
    assert not any(x.status == M.V_UNEXPECTED for x in r.results)


# ---- 5. edit one XMP property ------------------------------------------------------------------------
def test_05_edit_single_xmp_property(work):
    src = work("ae_fast")
    r = run(src, [Operation(EDIT, "xmp:xmp:CreatorTool", "Adobe After Effects 2025 (Windows)")], suffix="_edited")
    assert_ok(r)
    after = fields(r.output)
    assert after["xmp:xmp:CreatorTool"].value == "Adobe After Effects 2025 (Windows)"
    assert after[FULLPATH].value == F.PRIVATE_PATH
    assert [x.status for x in r.results if x.name == "xmp:CreatorTool"] == [M.V_EDITED]
    assert exiftool.read_tags(r.output)["XMP:XMP-xmp:CreatorTool"] == "Adobe After Effects 2025 (Windows)"


def test_05b_raw_xmp_edit_and_validation(work):
    src = work("ae")
    xml = engine.inspect_file(str(src)).xmp_packets[0][1].replace("Promo &amp; Teaser", "Raw edited title")
    r = run(src, [Operation(EDIT, "xmp-packet", xml)])
    assert r.status == M.S_SUCCESS, r.errors
    assert fields(r.output)["xmp:dc:title[1]"].value == "Raw edited title"
    bad = run(src, [Operation(EDIT, "xmp-packet", "<x:xmpmeta><broken")], suffix="_bad")
    assert bad.status != M.S_SUCCESS and any("Raw XMP rejected" in e for e in bad.errors)


def test_05c_add_fields_to_video(work):
    src = work("plain_mp4")
    r = run(src, [Operation(ADD, value="My title", name="dc:title", backend="xmp"),
                  Operation(ADD, value="Me", name="dc:creator", backend="xmp"),
                  Operation(ADD, value="Item title", name="ItemList:Title", backend="box")])
    assert_ok(r)
    after = fields(r.output)
    assert after["xmp:dc:title[1]"].value == "My title"
    assert after["xmp:dc:creator[1]"].value == "Me"
    tags = exiftool.read_tags(r.output)
    assert tags["QuickTime:ItemList:Title"] == "Item title"
    assert "XMP:XMP-x:XMPToolkit" not in tags          # no toolkit signature introduced
    assert not raw_contains(r.output, "MetaForge")


# ---- 6. location metadata ---------------------------------------------------------------------------
def test_06_edit_location_metadata(work):
    src = work("jpeg")
    r = run(src, [Operation(EDIT, "et:GPS:GPSLatitude", "-33.8688"),
                  Operation(EDIT, "et:GPS:GPSLongitude", "151.2093"),
                  Operation(EDIT, "xmp:photoshop:City", "Sydney"),
                  Operation(ADD, value="Australia", name="photoshop:Country", backend="xmp"),
                  Operation(EDIT, "et:IPTC:City", "Sydney")], suffix="_edited")
    assert r.status in (M.S_SUCCESS, M.S_PARTIAL), r.errors
    assert not [x for x in r.results if x.status in (M.V_FAILED, M.V_UNEXPECTED)]
    tags = exiftool.read_tags(r.output)
    assert tags["EXIF:GPS:GPSLatitudeRef"] == "South" and tags["EXIF:GPS:GPSLongitudeRef"] == "East"
    assert tags["EXIF:GPS:GPSLatitude"].startswith("33 deg 52'")
    assert tags["XMP:XMP-photoshop:City"] == "Sydney" and tags["XMP:XMP-photoshop:Country"] == "Australia"
    assert tags["IPTC:City"] == "Sydney"
    assert tags["EXIF:IFD0:Make"] == "TestCam"
    assert r.media_verdict == M.M_BYTE_IDENTICAL


def test_06b_location_cleanup_preset(work):
    for key in ("jpeg", "mov"):
        src = work(key)
        insp = engine.inspect_file(str(src))
        r = run(src, plan(PRESET["Location Cleanup"], insp))
        assert_ok(r)
        tags = exiftool.read_tags(r.output)
        assert not any("GPS" in k and "Version" not in k for k in tags if not k.startswith("Composite")), tags
        assert not any("52.52" in v or "13.40" in v for v in tags.values())
        if key == "jpeg":
            assert tags["EXIF:IFD0:Make"] == "TestCam" and tags["EXIF:IFD0:Artist"] == "Jane Doe"
            assert "EXIF:ExifIFD:OffsetTimeOriginal" not in tags       # explicit timezone removed
            assert tags["EXIF:ExifIFD:DateTimeOriginal"] == "2025:07:04 14:30:00"


# ---- 8. timestamps ---------------------------------------------------------------------------------
def test_08_edit_timestamps(work):
    src = work("ae")
    r = run(src, [Operation(EDIT, "box:/moov/mvhd#creation_time", "2024-02-29T12:00:00Z"),
                  Operation(REMOVE, "box:/moov/mvhd#modification_time"),
                  Operation(EDIT, "xmp:xmp:CreateDate", "2024-02-29T13:00:00+01:00")])
    assert_ok(r)
    after = fields(r.output)
    assert after["box:/moov/mvhd#creation_time"].value == "2024-02-29T12:00:00Z"
    assert after["box:/moov/mvhd#modification_time"].value == "0 (not set)"
    assert after["xmp:xmp:CreateDate"].value == "2024-02-29T13:00:00+01:00"
    assert after["xmp:xmp:ModifyDate"].value == "2026-01-15T10:22:35+01:00"
    assert exiftool.read_tags(r.output)["QuickTime:CreateDate"] == "2024:02:29 12:00:00"
    assert r.strategy == M.STRAT_NATIVE

    img = work("jpeg")
    r2 = run(img, [Operation(EDIT, "et:ExifIFD:DateTimeOriginal", "2020:01:02 03:04:05"),
                   Operation(EDIT, "et:ExifIFD:OffsetTimeOriginal", "-05:00")])
    assert_ok(r2)
    tags = exiftool.read_tags(r2.output)
    assert tags["EXIF:ExifIFD:DateTimeOriginal"] == "2020:01:02 03:04:05"
    assert tags["EXIF:ExifIFD:OffsetTimeOriginal"] == "-05:00"


# ---- 9. EXIF removal without re-encoding ------------------------------------------------------------
def test_09_remove_exif_from_jpeg_without_reencoding(work):
    src = work("jpeg")
    insp = engine.inspect_file(str(src))
    ops = [Operation(REMOVE, f.id) for f in insp.fields
           if f.backend == "exiftool" and f.group == "EXIF" and not f.rendering_critical]
    r = run(src, ops)
    assert_ok(r)
    assert J.JpegFile(str(src)).payload_sha256() == J.JpegFile(r.output).payload_sha256()
    assert J.JpegFile(str(src)).image_bytes() == J.JpegFile(r.output).image_bytes()
    tags = exiftool.read_tags(r.output)
    assert "EXIF:IFD0:Make" not in tags and "EXIF:GPS:GPSLatitude" not in tags
    assert tags["XMP:XMP-dc:Creator"] == "Jane Doe"          # XMP was not selected, so it stays


# ---- 10/11. PNG ---------------------------------------------------------------------------------------
def test_10_11_remove_xmp_from_png_keeps_transparency(work):
    src = work("png")
    r = run(src, [Operation(REMOVE, "xmp-packet")])
    assert_ok(r)
    after = fields(r.output)
    assert not any(k.startswith("xmp") for k in after)
    assert after["chunk:tEXt:Software#0"].value == "TestPaint 2.0"
    a, b = hashing.pixel_fingerprint(str(src)), hashing.pixel_fingerprint(r.output)
    assert a["mode"] == b["mode"] == "RGBA" and a["has_transparency"] and b["has_transparency"]
    assert a["sha256"] == b["sha256"]
    assert P.PngFile(str(src)).payload_sha256() == P.PngFile(r.output).payload_sha256()


def test_10b_png_text_edit_add_and_compressed_chunk(work):
    src = work("png")
    r = run(src, [Operation(EDIT, "chunk:tEXt:Author#0", "Anonymous"),
                  Operation(REMOVE, "chunk:zTXt:Comment#0"),
                  Operation(ADD, value="CC0", name="PNG:Copyright", backend="chunk")])
    assert_ok(r)
    after = fields(r.output)
    assert after["chunk:tEXt:Author#0"].value == "Anonymous"
    assert "chunk:zTXt:Comment#0" not in after
    assert after["chunk:tEXt:Copyright#0"].value == "CC0"
    assert after["chunk:gAMA#0"].rendering_critical


# ---- 12/13. orientation and ICC ---------------------------------------------------------------------
def test_12_13_orientation_and_icc_survive_deep_clean(work):
    src = work("jpeg")
    insp = engine.inspect_file(str(src))
    icc_before = [s.payload for s in J.JpegFile(str(src)).segments if s.label == "ICC"]
    assert icc_before
    r = run(src, plan(PRESET["Full Deep Clean"], insp))
    assert_ok(r)
    tags = exiftool.read_tags(r.output)
    assert tags["EXIF:IFD0:Orientation"] == "Rotate 90 CW"
    assert [s.payload for s in J.JpegFile(r.output).segments if s.label == "ICC"] == icc_before
    assert "EXIF:IFD0:Make" not in tags and "EXIF:GPS:GPSLatitude" not in tags
    kept = {x.name for x in r.results if x.status in (M.V_PRESERVED, M.V_PROTECTED)}
    assert "ICC colour profile" in kept and "IFD0:Orientation" in kept


def test_13b_icc_removed_only_on_explicit_request(work):
    src = work("jpeg")
    refused = run(src, [Operation(REMOVE, "seg:ICC")])
    assert refused.status == M.S_FAILED and "explicit" in " ".join(refused.errors)
    r = run(src, [Operation(REMOVE, "seg:ICC", explicit=True)])
    assert r.status == M.S_SUCCESS, (r.errors, r.checks)
    assert not [s for s in J.JpegFile(r.output).segments if s.label == "ICC"]


# ---- 14. animation ----------------------------------------------------------------------------------
@pytest.mark.parametrize("key", ["webp", "gif"])
def test_14_animated_frames_preserved(work, key):
    src = work(key)
    insp = engine.inspect_file(str(src))
    r = run(src, plan(PRESET["Full Deep Clean"], insp))
    assert_ok(r)
    a, b = hashing.pixel_fingerprint(str(src)), hashing.pixel_fingerprint(r.output)
    assert a["frames"] == b["frames"] > 1
    assert a["durations"] == b["durations"] and a["loop"] == b["loop"]
    assert a["sha256"] == b["sha256"]
    if key == "webp":
        assert W.WebpFile(str(src)).payload_sha256() == W.WebpFile(r.output).payload_sha256()
        assert W.WebpFile(r.output).find(b"XMP ") is None
        assert not W.WebpFile(r.output).vp8x.data[0] & W.FLAG_XMP
        assert W.WebpFile(r.output).vp8x.data[0] & W.FLAG_ANIM


def test_14b_still_webp_xmp_edit(work):
    src = work("webp_still")
    r = run(src, [Operation(EDIT, "xmp:xmp:CreatorTool", "Other Tool")])
    assert_ok(r)
    assert fields(r.output)["xmp:xmp:CreatorTool"].value == "Other Tool"


# ---- 15. stream hashes ------------------------------------------------------------------------------
def test_15_stream_hashes_detect_real_changes(work, tmp_path):
    src = work("ae_fast")
    r = run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))))
    assert_ok(r)
    assert sha(src) != sha(r.output)                                   # container changed ...
    assert ffprobe.stream_hashes(str(src)) == ffprobe.stream_hashes(r.output)   # ... media did not
    assert r.hashes["streams_before"] == r.hashes["streams_after"] and len(r.hashes["streams_before"]) == 2
    assert iso.Mp4File(str(src)).mdat_sha256() == iso.Mp4File(r.output).mdat_sha256()
    reenc = tmp_path / "reencoded.mp4"
    subprocess.run([F.fixture_ffmpeg(), "-v", "error", "-y", "-i", str(src), "-c:v", "libx264", "-crf", "40",
                    "-c:a", "copy", str(reenc)], check=True)
    assert ffprobe.stream_hashes(str(src))["0:v"] != ffprobe.stream_hashes(str(reenc))["0:v"]


def test_15b_chunk_offsets_updated_when_moov_first(work):
    src = work("ae_fast")
    top = [b.name for b in iso.Mp4File(str(src)).top]
    assert top.index("moov") < top.index("mdat")
    r = run(src, [Operation(ADD, value="x" * 5000, name="dc:description", backend="xmp"),
                  Operation(EDIT, "box:/moov/trak[1]/mdia/hdlr#name", "A much longer handler name than before")])
    assert_ok(r)
    assert r.strategy == M.STRAT_REBUILD
    assert any("chunk offset" in n for n in r.notes)
    ok, err = ffprobe.decode_check(r.output)
    assert ok, err


def test_15c_fragmented_mp4(work):
    src = work("frag")
    insp = engine.inspect_file(str(src))
    assert insp.technical["container"]["fragmented"]
    r = run(src, plan(PRESET["Full Deep Clean"], insp))
    assert_ok(r)
    assert ffprobe.stream_hashes(str(src)) == ffprobe.stream_hashes(r.output)
    assert "QuickTime:ItemList:Title" not in exiftool.read_tags(r.output)


def test_mov_user_data_edit(work):
    src = work("mov")
    f = fields(src)
    title = next(k for k, v in f.items() if v.value == "Clip" and v.backend == "box")
    r = run(src, [Operation(EDIT, title, "Renamed clip")])
    assert_ok(r)
    assert "Renamed clip" in exiftool.read_tags(r.output).values()


# ---- 19. unsupported / protected ---------------------------------------------------------------------
def test_19_protected_and_unsupported(work, tmp_path):
    src = work("ae")
    r = run(src, [Operation(REMOVE, "box:/ftyp")])
    assert r.status == M.S_FAILED and "protected" in r.errors[0] and not r.output
    r = run(src, [Operation(EDIT, "box:/moov/trak[1]/mdia/minf/stbl/stsd#entry0", "hvc1")])
    assert r.status == M.S_FAILED                     # the sample format itself is structural
    odd = tmp_path / "notes.txt"
    odd.write_text("hello")
    r = run(odd, [Operation(REMOVE, "x")])
    assert r.status == M.S_SKIPPED and "Unsupported" in r.errors[0]
    from PIL import Image
    bmp = tmp_path / "pic.bmp"
    Image.new("RGB", (8, 8)).save(bmp)
    insp = engine.inspect_file(str(bmp))
    assert all(f.protected for f in insp.fields) and any("inspect-only" in w for w in insp.warnings)


def test_tiff_via_exiftool_adapter(work):
    src = work("tiff")
    insp = engine.inspect_file(str(src))
    r = run(src, plan(PRESET["Anonymous Image"], insp))
    assert r.status == M.S_SUCCESS, (r.errors, [(x.name, x.status, x.message) for x in r.results
                                                 if x.status in (M.V_FAILED, M.V_UNEXPECTED)], r.checks)
    tags = exiftool.read_tags(r.output)
    assert "EXIF:IFD0:Artist" not in tags and "EXIF:GPS:GPSLatitude" not in tags
    assert hashing.pixel_fingerprint(str(src))["sha256"] == hashing.pixel_fingerprint(r.output)["sha256"]


# ---- 20. original protection -------------------------------------------------------------------------
def test_20_original_is_never_modified_by_default(work):
    for key in ("ae", "jpeg", "png", "webp"):
        src = work(key)
        h = sha(src)
        mtime = src.stat().st_mtime_ns
        r = run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))))
        assert_ok(r)
        assert Path(r.output) != src and sha(src) == h and src.stat().st_mtime_ns == mtime
        r2 = run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))))
        assert Path(r2.output) != Path(r.output) and Path(r.output).exists()        # collision -> new name


def test_20b_overwrite_requires_explicit_flag_and_makes_backup(work):
    src = work("jpeg")
    h = sha(src)
    r = run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))), overwrite_original=True)
    assert_ok(r)
    assert Path(r.output) == src.resolve() and sha(src) != h
    backup = src.with_name("camera.backup.jpg")
    assert backup.exists() and sha(backup) == h
    assert not list(src.parent.glob(".*mftmp*"))


def test_20c_filesystem_times_kept_separate(work):
    import os
    src = work("jpeg")
    os.utime(src, (1_600_000_000, 1_600_000_000))
    r = run(src, plan(PRESET["Location Cleanup"], engine.inspect_file(str(src))), preserve_fs_times=True)
    assert_ok(r)
    assert abs(Path(r.output).stat().st_mtime - 1_600_000_000) < 2
    r2 = run(src, plan(PRESET["Location Cleanup"], engine.inspect_file(str(src))))
    assert Path(r2.output).stat().st_mtime > 1_700_000_000


# ---- 21. unicode ------------------------------------------------------------------------------------
@pytest.mark.parametrize("key,name", [("ae", "vidéo — 東京 клип ✓.mp4"), ("jpeg", "фото Ünïcödé 写真.jpg"),
                                      ("png", "图像 🙂 test.png"), ("mkv", "clip ñ 日本.mkv"), ("gif", "动画 ü.gif")])
def test_21_unicode_filenames(work, key, name):
    src = work(key, name)
    insp = engine.inspect_file(str(src))
    assert insp.fields
    r = run(src, plan(PRESET["Full Deep Clean"], insp), ctx=Context(allow_remux=True))
    assert r.status in (M.S_SUCCESS, M.S_PARTIAL), r.errors
    assert Path(r.output).exists() and Path(r.output).stem.endswith("_clean")


# ---- 23. verification failures -------------------------------------------------------------------------
def test_23_failed_removal_is_detected(work, monkeypatch):
    src = work("ae")
    h = sha(src)
    from app.formats import mp4 as mp4mod

    def lazy_apply(self, s, d, ops, insp, ctx):          # pretends to succeed but changes nothing
        shutil.copyfile(s, d)
        return M.ApplyResult()
    monkeypatch.setattr(mp4mod.Mp4Adapter, "apply", lazy_apply)
    r = run(src, [Operation(REMOVE, FULLPATH)])
    assert r.status == M.S_PARTIAL
    row = next(x for x in r.results if x.field_id == FULLPATH)
    assert row.status == M.V_FAILED and "Still present" in row.message
    assert sha(src) == h


def test_23b_media_damage_is_detected_and_output_discarded(work, monkeypatch):
    src = work("ae")
    h = sha(src)
    from app.formats import mp4 as mp4mod
    real = mp4mod.Mp4Adapter.apply

    def corrupting_apply(self, s, d, ops, insp, ctx):
        res = real(self, s, d, ops, insp, ctx)
        mdat = next(b for b in iso.Mp4File(d).top if b.type == b"mdat")
        with open(d, "r+b") as f:
            f.seek(mdat.offset + mdat.hdr + 400)
            f.write(b"\xff" * 64)
        return res
    monkeypatch.setattr(mp4mod.Mp4Adapter, "apply", corrupting_apply)
    r = run(src, [Operation(REMOVE, FULLPATH)])
    assert r.status == M.S_FAILED and r.media_verdict == M.M_REENCODED
    assert not r.output and sha(src) == h
    assert not list(src.parent.glob("*_clean*")) and not list(src.parent.glob(".*mftmp*"))


def test_23c_unexpected_new_metadata_is_flagged(work, monkeypatch):
    src = work("png")
    from app.formats import images

    real = images.PngAdapter.apply

    def chatty_apply(self, s, d, ops, insp, ctx):
        res = real(self, s, d, ops, insp, ctx)
        pf = P.PngFile(d)
        pf.insert_before_idat(P.make_text_chunk("Software", "SneakyTool 9"))
        pf.write(d)
        return res
    monkeypatch.setattr(images.PngAdapter, "apply", chatty_apply)
    r = run(src, [Operation(REMOVE, "chunk:tEXt:Author#0")])
    assert r.status == M.S_PARTIAL
    assert any(x.status == M.V_UNEXPECTED and "SneakyTool" in (x.actual or "") for x in r.results)


# ---- malformed input ----------------------------------------------------------------------------------
def test_malformed_files_fail_safely(lib, tmp_path):
    data = lib["ae_fast"].read_bytes()
    cases = {"trunc.mp4": data[:len(data) // 2], "empty.mp4": b"", "garbage.jpg": b"\xff\xd8" + b"\x00" * 64,
             "fake.png": b"\x89PNG\r\n\x1a\n" + b"\x7f\xff\xff\xff" + b"IHDR" + b"\x00" * 20,
             "fake.webp": b"RIFF\xff\xff\xff\x7fWEBPVP8 \xff\xff\xff\x7f", "text.mp4": b"just some text" * 10}
    for name, blob in cases.items():
        p = tmp_path / name
        p.write_bytes(blob)
        r = run(p, [Operation(REMOVE, "xmp-packet")])
        assert r.status == M.S_FAILED, name
        assert not r.output and r.errors, name
        assert not list(tmp_path.glob("*_clean*"))


# ---- reports ------------------------------------------------------------------------------------------
def test_reports_export_in_all_formats(work, tmp_path):
    src = work("ae")
    r = run(src, plan(PRESET["After Effects Privacy"], engine.inspect_file(str(src))))
    for ext in ("json", "txt", "csv", "html"):
        out = tmp_path / f"report.{ext}"
        report_mod.export([r], str(out))
        text = out.read_text(encoding="utf-8-sig")
        assert "creatorAtom:fullPath" in text and len(text) > 500
    assert "PASS" in (tmp_path / "report.txt").read_text(encoding="utf-8")
    import json
    data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert data["reports"][0]["status"] == "success"


def test_privacy_audit_on_real_files(lib):
    insp = engine.inspect_file(str(lib["ae"]))
    kinds = {f.kind for f in insp.findings}
    assert {"username", "filesystem path", "project reference", "document identifier", "editing history"} <= kinds
    img = engine.inspect_file(str(lib["jpeg"]))
    kinds = {f.kind for f in img.findings}
    assert {"GPS coordinates", "device serial number", "personal name", "location name"} <= kinds
    gps = next(f for f in img.findings if f.kind == "GPS coordinates")
    assert gps.confidence == "confirmed" and gps.field_id.startswith("et:GPS:")


# ---- 22. very large files (opt-in: METAFORGE_LARGE=1) ---------------------------------------------------
def _fake_large(path: Path, mdat_size: int) -> list[int]:
    """ftyp + XMP uuid + moov(co64) + 64-bit mdat. Offsets point at marker bytes inside mdat."""
    ftyp = struct.pack(">I4s", 20, b"ftyp") + b"isom\x00\x00\x02\x00isom"
    uuid = struct.pack(">I4s", 8 + 16 + 4000, b"uuid") + iso.XMP_UUID + F.AE_XMP.encode()[:4000].ljust(4000)
    marks = [1024, mdat_size // 2, mdat_size - 4096]
    co64_payload = struct.pack(">II", 0, len(marks)) + b"\x00" * (8 * len(marks))
    def box(t, p): return struct.pack(">I4s", 8 + len(p), t) + p
    def moov(offsets):
        co64 = box(b"co64", struct.pack(">II", 0, len(offsets)) + struct.pack(f">{len(offsets)}Q", *offsets))
        return box(b"moov", box(b"mvhd", b"\x00" * 100) + box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", co64)))))
    base = len(ftyp) + len(uuid) + len(moov([0] * len(marks))) + 16
    offsets = [base + m for m in marks]
    with open(path, "wb") as f:
        f.write(ftyp + uuid + moov(offsets))
        f.write(struct.pack(">I4sQ", 1, b"mdat", 16 + mdat_size))
        for m in marks:
            f.seek(base + m)
            f.write(b"MARK%04d" % marks.index(m))
        f.seek(base + mdat_size - 1)
        f.write(b"\x00")
    return offsets


@pytest.mark.parametrize("size", [8 * 1024 * 1024] + ([5 * 1024 ** 3] if __import__("os").environ.get("METAFORGE_LARGE") else []))
def test_22_large_file_streaming_and_64bit_offsets(tmp_path, size):
    src = tmp_path / "large.mp4"
    _fake_large(src, size)
    mp4 = iso.Mp4File(str(src))
    assert not mp4.damaged and [b.name for b in mp4.top] == ["ftyp", "uuid", "moov", "mdat"]
    before_hash = mp4.mdat_sha256()
    mp4.remove(next(b for b in mp4.top if b.type == b"uuid"))
    out = tmp_path / "large_out.mp4"
    notes = mp4.write(str(out))
    assert any("chunk offset" in n for n in notes)
    res = iso.Mp4File(str(out))
    assert res.mdat_sha256() == before_hash
    co64 = next(b for b in res.moov.walk() if b.type == b"co64")
    offs = struct.unpack_from(">3Q", co64.raw, 8)
    with open(out, "rb") as f:
        for i, o in enumerate(offs):
            f.seek(o)
            assert f.read(8) == b"MARK%04d" % i
    if size > 2 ** 32:
        assert max(offs) > 2 ** 32
