"""Tests for the native container engines added to remove former limitations."""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from app.containers import flvogg as FO
from app.containers import isobmff as iso
from app.containers import jpeg as J
from app.containers import matroska as K
from app.containers import psdgif as G
from app.containers import tiffexif as T
from app.containers import tsmxf as X
from app.containers import webp as W
from app.core import engine
from app.core import models as M
from app.core.models import ADD, EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.inspectors import exiftool, ffprobe
from app.presets.manager import BUILTINS, Preset, PresetManager, plan
from app.verification import hashing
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


def raw_contains(path, text: str) -> bool:
    data = Path(path).read_bytes()
    return any(text.encode(enc) in data for enc in ("utf-8", "utf-16-le", "utf-16-be"))


@pytest.fixture(scope="module")
def lib2(lib, tmp_path_factory):
    d = tmp_path_factory.mktemp("library2")
    out = {ext: F2.make_container(d / f"clip{ext}") for ext in (".mkv", ".webm", ".avi", ".wmv", ".ts", ".m2ts",
                                                                ".mxf", ".flv", ".ogg", ".ogv", ".opus",
                                                                ".oga")}
    out.update(frag_abs=F2.make_frag(d / "frag_abs.mp4", "frag_keyframe+empty_moov"),
               frag_dash=F2.make_frag(d / "frag_dash.mp4", "frag_keyframe+empty_moov+dash"),
               sub=F2.make_sub_mp4(d / "subs.mp4"), keys=F2.make_keys_mov(d / "keys.mov"),
               fs_abs=F2.make_frag_sub(d / "fs_abs.mp4", "frag_keyframe+empty_moov"),
               fs_moof=F2.make_frag_sub(d / "fs_moof.mp4", "frag_keyframe+empty_moov+default_base_moof", True),
               fs_dash=F2.make_frag_sub(d / "fs_dash.mp4", "frag_keyframe+empty_moov+dash", True),
               fs_hybrid=F2.make_frag_sub(d / "fs_hybrid.mp4", "frag_keyframe"),
               fs_implicit=F2.make_frag_sub(d / "fs_implicit.mp4", "frag_keyframe+empty_moov+omit_tfhd_offset", True),
               h264=F2.make_h264(d / "raw.m4v"), mpo=F2.make_mpo(d / "stereo.jpg"),
               webp_vp8=F2.make_simple_webp(d / "simple_lossy.webp", False),
               webp_vp8l=F2.make_simple_webp(d / "simple_lossless.webp", True),
               psd=F2.make_psd(d / "art.psd", lib["jpeg"]))
    if F2.make_avif(d / "photo.avif", lib["jpeg"]):
        out["avif"] = d / "photo.avif"
    return out


@pytest.fixture()
def work2(lib, lib2, tmp_path):
    def _copy(key: str, name: str | None = None) -> Path:
        src = lib2.get(key) or lib[key]
        dst = tmp_path / (name or src.name)
        shutil.copyfile(src, dst)
        return dst
    return _copy


# ---------------------------------------------------------------- content sniffing
def test_files_are_routed_by_content_not_extension(work2):
    for name in ("IMG_0001.DNG", "download.heic", "clip.mp4"):
        src = work2("jpeg", name)
        insp = engine.inspect_file(str(src))
        assert insp.format == "JPEG" and any("does not match the content" in w for w in insp.warnings)
        r = ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
        assert Path(r.output).suffix == Path(name).suffix and not raw_contains(r.output, "Jane Doe")
        assert not list(src.parent.glob(".*mftmp*"))
    raw = work2("h264")
    insp = engine.inspect_file(str(raw))
    assert "elementary" in insp.adapter.lower() and all(f.protected or f.stream_level for f in insp.fields)
    assert run(raw, plan(PRESET["Full Deep Clean"], insp)).status == M.S_SKIPPED


def test_encoder_info_in_a_raw_h264_stream(work2):
    raw = work2("h264")
    sei = next(f for f in engine.inspect_file(str(raw)).fields if f.stream_level)
    assert sei.value.startswith("x264 - core") and raw_contains(raw, "x264 - core")
    refused = run(raw, [Operation(REMOVE, sei.id)])
    assert refused.status == M.S_FAILED and "explicit" in refused.errors[0]
    r = ok(run(raw, [Operation(REMOVE, sei.id, explicit=True)]))
    assert r.media_verdict == M.M_DECODED_IDENTICAL and not raw_contains(r.output, "x264")
    assert Path(r.output).stat().st_size == raw.stat().st_size
    assert r.hashes["decoded_video_before"] == r.hashes["decoded_video_after"]
    e = ok(run(raw, [Operation(EDIT, sei.id, "encoder", explicit=True)], suffix="_e"))
    assert next(f for f in engine.inspect_file(e.output).fields if f.stream_level).value.startswith("encoder")


# ------------------------------------------------------------------ in-place EXIF
def test_exif_tags_are_removed_in_place(work2):
    src = work2("jpeg")
    before = exiftool.read_tags(str(src))
    r = ok(run(src, [Operation(REMOVE, "et:IFD0:Make"), Operation(REMOVE, "et:ExifIFD:SerialNumber"),
                     Operation(EDIT, "et:IFD0:Artist", "Anon")]))
    assert Path(r.output).stat().st_size == src.stat().st_size          # nothing moved
    assert any("in place" in n for n in r.notes) and not any("ExifTool" in n for n in r.notes)
    after = exiftool.read_tags(r.output)
    assert "EXIF:IFD0:Make" not in after and "EXIF:ExifIFD:SerialNumber" not in after
    assert after["EXIF:IFD0:Artist"] == "Anon"
    changed = {k for k in before if before.get(k) != after.get(k) and not k.startswith(("File:", "Composite:"))}
    assert changed == {"EXIF:IFD0:Make", "EXIF:ExifIFD:SerialNumber", "EXIF:IFD0:Artist"}
    assert not raw_contains(r.output, "TestCam") and not raw_contains(r.output, "SN-0012345678")
    tif = work2("tiff")
    r = ok(run(tif, [Operation(REMOVE, "et:IFD0:Artist")]))
    assert Path(r.output).stat().st_size == tif.stat().st_size and "EXIF:IFD0:Artist" not in exiftool.read_tags(r.output)


def test_tiff_directory_engine_unit():
    def ifd(entries, nxt=0):
        return struct.pack("<H", len(entries)) + b"".join(entries) + struct.pack("<I", nxt)
    make = b"TestCam\x00"
    gps = ifd([struct.pack("<HHI4s", 1, 2, 2, b"N\x00\x00\x00")])
    e_make = struct.pack("<HHII", 0x010F, 2, len(make), 8 + 2 + 36 + 4)
    e_orient = struct.pack("<HHIHH", 0x0112, 3, 1, 6, 0)
    e_gps = struct.pack("<HHII", 0x8825, 4, 1, 8 + 2 + 36 + 4 + len(make))
    blob = bytearray(b"II*\x00" + struct.pack("<I", 8) + ifd([e_make, e_orient, e_gps]) + make + gps)
    t = T.TiffBlob(blob)
    assert set(t.ifds) == {"IFD0", "GPS"} and t.has("IFD0", 0x010F)
    assert t.remove("IFD0", 0x010F) and t.remove("GPS", 1)       # emptying GPS removes its pointer too
    size = len(blob)
    t.apply_to(blob)
    assert len(blob) == size and b"TestCam" not in blob
    t2 = T.TiffBlob(blob)
    assert set(t2.ifds) == {"IFD0"} and [e.tag for e in t2.ifds["IFD0"].entries] == [0x0112]


# ---------------------------------------------------------------------- JPEG
def test_jpeg_xmp_larger_than_64k_spills_into_extended_xmp(work2):
    src = work2("jpeg")
    big = "Lorem ipsum dolor sit amet. " * 6000                   # ~168 KB
    r = ok(run(src, [Operation(ADD, value=big, name="dc:description", backend="xmp")], suffix="_big"))
    jf = J.JpegFile(r.output)
    assert all(len(s.payload) <= J.MAX_SEGMENT for s in jf.segments)
    assert len([s for s in jf.segments if s.label == "ExtendedXMP"]) >= 3 and jf.extended_xmp() is not None
    assert exiftool.read_tags(r.output)["XMP:XMP-dc:Description"].strip() == big.strip()
    f = fields(r.output)
    assert f["xmp#1:dc:description[1]"].value == big and f["xmp:dc:creator[1]"].value == "Jane Doe"
    r2 = ok(run(r.output, [Operation(REMOVE, "xmp#1:dc:description")], suffix="_small"))
    jf2 = J.JpegFile(r2.output)
    assert not [s for s in jf2.segments if s.label == "ExtendedXMP"]
    assert "xmp:xmpNote:HasExtendedXMP" not in fields(r2.output)
    assert jf.payload_sha256() == jf2.payload_sha256() == J.JpegFile(str(src)).payload_sha256()


def test_jpeg_comment_add_and_secondary_images(work2):
    src = work2("jpeg_plain")
    r = ok(run(src, [Operation(ADD, value="hello world", name="JPEG:Comment", backend="segment")]))
    assert fields(r.output)["seg:COM#0"].value == "hello world"
    mpo = work2("mpo")
    insp = engine.inspect_file(str(mpo))
    assert insp.field_map()["seg:trailer"].rendering_critical
    assert not [o for o in plan(PRESET["Full Deep Clean"], insp) if o.field_id in ("seg:trailer", "seg:MPF#0")]
    assert hashing.pixel_fingerprint(str(mpo))["frames"] == 2
    r = ok(run(mpo, [Operation(REMOVE, "seg:trailer", explicit=True), Operation(REMOVE, "seg:MPF#0", explicit=True)]))
    assert hashing.pixel_fingerprint(r.output)["frames"] == 1
    assert Path(r.output).stat().st_size < mpo.stat().st_size


# ---------------------------------------------------------------------- WebP / GIF / PSD / AVIF
@pytest.mark.parametrize("key", ["webp_vp8", "webp_vp8l"])
def test_simple_webp_is_upgraded_natively(work2, key):
    src = work2(key)
    assert W.WebpFile(str(src)).vp8x is None
    r = ok(run(src, [Operation(ADD, value="Title", name="dc:title", backend="xmp")]))
    wf = W.WebpFile(r.output)
    assert wf.vp8x is not None and wf.vp8x.data[0] & W.FLAG_XMP and wf.find(b"XMP ") is not None
    assert bool(wf.vp8x.data[0] & W.FLAG_ALPHA) == (key == "webp_vp8l")
    assert not any("ExifTool" in n for n in r.notes)
    assert wf.payload_sha256() == W.WebpFile(str(src)).payload_sha256()


def test_gif_native_blocks(work2):
    src = work2("gif")
    r = ok(run(src, [Operation(EDIT, "gif:comment#0", "edited comment"),
                     Operation(ADD, value="GIF title", name="dc:title", backend="xmp")], suffix="_e"))
    gf = G.GifFile(r.output)
    assert [b.text for b in gf.blocks if b.kind == "comment"] == [b"edited comment"]
    assert exiftool.read_tags(r.output)["XMP:XMP-dc:Title"] == "GIF title"
    assert gf.payload_sha256() == G.GifFile(str(src)).payload_sha256()
    r2 = ok(run(r.output, plan(PRESET["Full Deep Clean"], engine.inspect_file(r.output))))
    assert not [b for b in G.GifFile(r2.output).blocks if b.kind in ("comment", "xmp")]
    assert r2.media_verdict == M.M_BYTE_IDENTICAL


def test_psd_native_resources(work2):
    src = work2("psd")
    insp = engine.inspect_file(str(src))
    assert {"res:0421#0", "res:040C#0", "xmp-packet", "et:IFD0:Make"} <= set(insp.field_map())
    r = ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
    pf = G.PsdFile(r.output)
    assert pf.find(G.RES_XMP) is None and pf.find(0x0421) is None and pf.find(0x040C) is None
    assert pf.find(0x03ED) is not None                                    # rendering-critical resolution info kept
    tags = exiftool.read_tags(r.output)
    assert "EXIF:IFD0:Make" not in tags and tags["EXIF:IFD0:Orientation"] == "Rotate 90 CW"
    assert pf.payload_sha256() == G.PsdFile(str(src)).payload_sha256()
    for needle in ("TestCam", "Jane Doe", "TestWriter", "JaneDoe", "FAKE-THUMBNAIL"):
        assert not raw_contains(r.output, needle), needle
    r2 = ok(run(src, [Operation(REMOVE, "xmp:creatorAtom:aeProjectLink/creatorAtom:fullPath")], suffix="_sel"))
    assert G.PsdFile(r2.output).find(0x040C) is not None and not raw_contains(r2.output, "JaneDoe")


def test_avif_native_items(lib2, work2):
    if "avif" not in lib2:
        pytest.skip("this Pillow build cannot write AVIF")
    src = work2("avif")
    insp = engine.inspect_file(str(src))
    assert "native items" in insp.adapter and "xmp:xmp:CreatorTool" in insp.field_map()
    r = ok(run(src, [Operation(REMOVE, "et:IFD0:Make"), Operation(REMOVE, "xmp:xmpMM:DocumentID"),
                     Operation(EDIT, "xmp:xmp:CreatorTool", "Tool")], suffix="_a"))
    tags = exiftool.read_tags(r.output)
    assert "EXIF:IFD0:Make" not in tags and tags["EXIF:IFD0:Model"] == "TC-1000"
    assert tags["XMP:XMP-xmp:CreatorTool"] == "Tool" and "XMP:XMP-xmpMM:DocumentID" not in tags
    grow = ok(run(src, [Operation(ADD, value="x" * 9000, name="dc:description", backend="xmp")], suffix="_g"))
    assert any("relocated" in n for n in grow.notes)
    assert exiftool.read_tags(grow.output)["XMP:XMP-dc:Description"] == "x" * 9000
    clean = ok(run(src, plan(PRESET["Full Deep Clean"], insp), suffix="_c"))
    tags = exiftool.read_tags(clean.output)
    assert not any(k.startswith("XMP:") for k in tags) and "EXIF:GPS:GPSLatitude" not in tags
    for needle in ("Jane Doe", "JaneDoe", "TestCam", F.DOC_ID):
        assert not raw_contains(clean.output, needle), needle
    for rep in (r, grow, clean):
        assert rep.media_verdict in (M.M_BYTE_IDENTICAL, M.M_DECODED_IDENTICAL, M.M_CONTAINER_ONLY)


# ---------------------------------------------------------------------- MP4 extras
def test_bitstream_encoder_info_is_overwritten_only_on_request(work2):
    src = work2("ae")
    f = fields(src)["bs:/x264"]
    assert f.stream_level and f.value.startswith("x264 - core")
    assert not [o for o in plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))) if o.field_id == f.id]
    refused = run(src, [Operation(REMOVE, f.id)])
    assert refused.status == M.S_FAILED and "explicit" in refused.errors[0]
    r = ok(run(src, [Operation(REMOVE, f.id, explicit=True)]))
    assert r.media_verdict == M.M_DECODED_IDENTICAL
    assert Path(r.output).stat().st_size == src.stat().st_size and not raw_contains(r.output, "x264 - core")
    assert r.hashes["decoded_video_before"] == r.hashes["decoded_video_after"]
    assert r.hashes["streams_before"]["0:v"] != r.hashes["streams_after"]["0:v"]       # stream bytes did change ...
    assert r.hashes["streams_before"]["1:a"] == r.hashes["streams_after"]["1:a"]       # ... audio did not
    forced = Preset("t", rules=[{"match": {"name": "*EncoderInfo*"}, "action": REMOVE, "force": True}])
    assert plan(forced, engine.inspect_file(str(src)))[0].explicit


def test_sample_description_strings_and_language(work2):
    src = work2("ae")
    r = ok(run(src, [Operation(REMOVE, "box:/moov/trak[1]/mdia/minf/stbl/stsd#entry0.compressor"),
                     Operation(EDIT, "box:/moov/trak[2]/mdia/mdhd#language", "fra")]))
    assert Path(r.output).stat().st_size == src.stat().st_size
    f = fields(r.output)
    assert "box:/moov/trak[1]/mdia/minf/stbl/stsd#entry0.compressor" not in f
    assert f["box:/moov/trak[2]/mdia/mdhd#language"].value == "fra"
    assert ffprobe.probe(r.output)["streams"][1]["tags"]["language"] == "fra"


def media_bytes(path) -> int:
    return sum(b.size - b.hdr for b in iso.Mp4File(str(path)).top if b.type == b"mdat")


@pytest.mark.parametrize("compact", [True, False])
def test_track_removal_cuts_or_wipes_its_sample_data(work2, compact):
    src = work2("sub")
    assert len(ffprobe.probe(str(src))["streams"]) == 3
    track = fields(src)["box:/moov/trak[3]"]
    nbytes = int(re.search(r"(\d+) bytes of sample data", track.value).group(1))
    assert nbytes > 0 and "box:/mdat#unreferenced" not in fields(src)
    r = ok(engine.process_file(str(src), [Operation(REMOVE, "box:/moov/trak[3]")], OutputOptions(),
                               M.Context(compact_tracks=compact)))
    streams = ffprobe.probe(r.output)["streams"]
    assert [s["codec_type"] for s in streams] == ["video", "audio"]
    assert not raw_contains(r.output, "Hello") and Path(r.output).stat().st_size < src.stat().st_size
    assert r.media_verdict == M.M_BYTE_IDENTICAL
    good, err = ffprobe.decode_check(r.output)
    assert good, err
    if compact:
        assert any("cut out of the file" in c["name"] and c["ok"] for c in r.checks)
        assert media_bytes(r.output) == media_bytes(src) - nbytes
        assert "box:/mdat#unreferenced" not in fields(r.output)
        return
    assert any("overwritten with zeros" in c["name"] and c["ok"] for c in r.checks)
    assert media_bytes(r.output) == media_bytes(src)
    # what the zero-fill left behind is reported as unreferenced data and can be compacted later, on request only
    left = fields(r.output)["box:/mdat#unreferenced"]
    assert left.stream_level and str(nbytes) in left.value and "zero-filled" in left.value
    assert not [o for o in plan(PRESET["Full Deep Clean"], engine.inspect_file(r.output)) if o.field_id == left.id]
    assert run(r.output, [Operation(REMOVE, left.id)], suffix="_x").status == M.S_FAILED
    c = ok(run(r.output, [Operation(REMOVE, left.id, explicit=True)], suffix="_compact"))
    assert media_bytes(c.output) == media_bytes(src) - nbytes and c.media_verdict == M.M_BYTE_IDENTICAL
    assert ffprobe.stream_hashes(c.output) == ffprobe.stream_hashes(r.output)
    good, err = ffprobe.decode_check(c.output)
    assert good, err


def tfra_entries(raw: bytes):
    """(position of the traf number, its width, moof offset, traf number) of every random-access entry."""
    lens, n = struct.unpack_from(">II", raw, 8)
    l_traf, l_trun, l_samp = ((lens >> 4) & 3) + 1, ((lens >> 2) & 3) + 1, (lens & 3) + 1
    w, p = (8 if raw[0] == 1 else 4), 16
    for _ in range(n):
        q = p + 2 * w
        yield q, l_traf, int.from_bytes(raw[p + w:q], "big"), int.from_bytes(raw[q:q + l_traf], "big")
        p += 2 * w + l_traf + l_trun + l_samp


def with_accurate_tfra(src: Path, dst: Path) -> Path:
    """FFmpeg always writes traf number 1; store the real position so that renumbering can be checked."""
    mp4 = iso.Mp4File(str(src))
    moofs = {b.offset: b for b in mp4.top if b.type == b"moof"}
    for tfra in next(b for b in mp4.top if b.type == b"mfra").find_all(b"tfra"):
        raw = bytearray(tfra.raw)
        tid = struct.unpack_from(">I", raw, 4)[0]
        for q, width, moof_offset, _number in tfra_entries(bytes(raw)):
            ids = [iso.traf_track_id(t) for t in moofs[moof_offset].find_all(b"traf")]
            raw[q:q + width] = (ids.index(tid) + 1).to_bytes(width, "big")
        tfra.raw = bytes(raw)
    mp4.write(str(dst))
    return dst


def assert_fragments_consistent(path, gone: int, strict: bool = False) -> None:
    """No trace of track `gone`; every random-access entry points at a fragment of its own track."""
    mp4 = iso.Mp4File(str(path))
    moofs = {b.offset: b for b in mp4.top if b.type == b"moof"}
    mdats = [(b.offset, b.offset + b.size) for b in mp4.top if b.type == b"mdat"]
    assert moofs and gone not in iso.trex_default_sizes(mp4.moov)
    assert gone not in [iso.track_id(t) for t in mp4.moov.find_all(b"trak")]
    defaults = iso.trex_default_sizes(mp4.moov)
    for moof in moofs.values():
        for info in iso.fragment_layout(moof, defaults):
            assert info["track"] != gone
            for off, size in info["samples"]:
                assert any(a <= off and off + size <= b for a, b in mdats), "sample outside the media data"
    for top in mp4.top:
        if top.type == b"sidx":
            assert struct.unpack_from(">I", top.raw, 4)[0] != gone
        if top.type != b"mfra":
            continue
        assert struct.unpack_from(">I", top.find(b"mfro").raw, 4)[0] == top.size
        for tfra in top.find_all(b"tfra"):
            tid = struct.unpack_from(">I", tfra.raw, 4)[0]
            assert tid != gone
            for _q, _width, moof_offset, number in tfra_entries(tfra.raw):
                ids = [iso.traf_track_id(t) for t in moofs[moof_offset].find_all(b"traf")]
                assert tid in ids and 1 <= number <= len(ids)
                if strict:
                    assert ids[number - 1] == tid


@pytest.mark.parametrize("key", ["fs_abs", "fs_moof", "fs_dash", "fs_hybrid", "fs_implicit"])
def test_track_removal_in_fragmented_files(work2, key):
    src = work2(key)
    assert sorted(s["codec_type"] for s in ffprobe.probe(str(src))["streams"]) == ["audio", "subtitle", "video"]
    f = fields(src)
    track = next(v for v in f.values() if v.group == "Tracks")
    assert track.removable and "fragment" in track.value
    src_mp4 = iso.Mp4File(str(src))
    gone = next(iso.track_id(t) for t in src_mp4.moov.find_all(b"trak") if iso.track_handler(t) in ("sbtl", "text"))
    if key == "fs_implicit":            # later track fragments really do rely on the implicit data origin
        layouts = [iso.fragment_layout(b, {}) for b in src_mp4.top if b.type == b"moof"]
        assert any(info["implicit"] for layout in layouts for info in layout)
    r = ok(run(src, [Operation(REMOVE, track.id)]))
    assert sorted(s["codec_type"] for s in ffprobe.probe(r.output)["streams"]) == ["audio", "video"]
    assert any("cut out of the file" in c["name"] and c["ok"] for c in r.checks)
    assert any("track fragment" in n for n in r.notes) and r.media_verdict == M.M_BYTE_IDENTICAL
    nbytes = int(re.search(r"(\d+) bytes of sample data", track.value).group(1))
    assert media_bytes(r.output) == media_bytes(src) - nbytes and "box:/mdat#unreferenced" not in fields(r.output)
    wiped = ok(engine.process_file(str(src), [Operation(REMOVE, track.id)], OutputOptions(suffix="_zero"),
                                   M.Context(compact_tracks=False)))
    assert any("overwritten with zeros" in c["name"] and c["ok"] for c in wiped.checks)
    assert media_bytes(wiped.output) == media_bytes(src)
    assert ffprobe.stream_hashes(wiped.output) == ffprobe.stream_hashes(r.output)
    for word in ("Hello", "World", "Again", "Bye"):
        assert not raw_contains(r.output, word), word
    assert Path(r.output).stat().st_size < src.stat().st_size
    good, err = ffprobe.decode_check(r.output)
    assert good, err
    assert_fragments_consistent(r.output, gone)
    # seeking through the rewritten index lands on the same pictures as in the source
    def frame_at(path) -> bytes:
        res = subprocess.run([F.fixture_ffmpeg(), "-v", "error", "-ss", "2.5", "-i", str(path), "-frames:v", "1",
                              "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True)
        assert res.returncode == 0 and res.stdout, res.stderr
        return res.stdout
    assert frame_at(src) == frame_at(r.output)
    again = ok(run(r.output, plan(PRESET["Full Deep Clean"], engine.inspect_file(r.output)), suffix="_deep"))
    assert again.media_verdict == M.M_BYTE_IDENTICAL
    if key in ("fs_moof", "fs_implicit"):      # the removed fragment comes first: the others move up by one
        exact = with_accurate_tfra(src, src.with_name("accurate.mp4"))
        r2 = ok(run(exact, [Operation(REMOVE, track.id)]))
        assert_fragments_consistent(r2.output, gone, strict=True)
        assert frame_at(src) == frame_at(r2.output)


def test_bitstream_encoder_info_in_fragmented_files(work2):
    src = work2("frag_abs")
    sei = fields(src)["bs:/x264"]
    assert sei.stream_level and sei.value.startswith("x264 - core")
    r = ok(run(src, [Operation(REMOVE, sei.id, explicit=True)]))
    assert r.media_verdict == M.M_DECODED_IDENTICAL and not raw_contains(r.output, "x264 - core")
    assert Path(r.output).stat().st_size == src.stat().st_size


def test_key_based_quicktime_metadata(work2):
    src = work2("keys")
    f = fields(src)
    assert f["box:/moov/udta/meta/ilst/key:com.example.project"].name == "Keys:com.example.project"
    r = ok(run(src, [Operation(REMOVE, "box:/moov/udta/meta/ilst/key:com.example.owner"),
                     Operation(REMOVE, "box:/moov/udta/meta/ilst/key:com.example.project"),
                     Operation(ADD, value="added", name="Keys:com.example.added", backend="box"),
                     Operation(ADD, value="QT title", name="UserData:Title", backend="box")]))
    mp4 = iso.Mp4File(r.output)
    meta = mp4.moov.find(b"udta", b"meta")
    assert iso.parse_keys(meta.find(b"keys")) == ["com.example.keep", "encoder", "com.example.added"]
    assert not raw_contains(r.output, "com.example.owner") and not raw_contains(r.output, "Secret Project")
    tags = exiftool.read_tags(r.output)
    assert "keep me" in tags.values() and "added" in tags.values() and "QT title" in tags.values()


@pytest.mark.parametrize("key", ["frag_abs", "frag_dash"])
def test_fragmented_files_with_absolute_offsets_and_sidx(work2, key):
    src = work2(key)
    insp = engine.inspect_file(str(src))
    top = insp.technical["container"]["top_level"]
    assert "moof" in top and (key != "frag_dash" or "sidx" in top)
    ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
    r = ok(run(src, [Operation(ADD, value="y" * 4000, name="dc:description", backend="xmp"),
                     Operation(EDIT, "box:/moov/trak[1]/mdia/hdlr#name", "A much longer handler name " * 4)],
               suffix="_grow"))
    assert r.strategy == M.STRAT_REBUILD and any("fragment offset" in n for n in r.notes)
    good, err = ffprobe.decode_check(r.output)
    assert good, err


# ---------------------------------------------------------------------- other video containers
GROWTH = {
    ".mkv": [Operation(EDIT, "mkv:/Info/Title", "A much longer title " * 30),
             Operation(ADD, value="(c) Me", name="Tag:COPYRIGHT", backend="mkv")],
    ".webm": [Operation(EDIT, "mkv:/Info/Title", "A much longer title " * 30)],
    ".avi": [Operation(EDIT, "avi:/INFO/INAM", "A much longer title " * 80),
             Operation(ADD, value="XMP title", name="dc:title", backend="xmp")],
    ".wmv": [Operation(EDIT, "asf:cd:Title", "A much longer title " * 30),
             Operation(ADD, value="Docs", name="Extended:WM/Genre", backend="asf")],
    ".ts": [Operation(EDIT, "ts:/service[1]/name", "Renamed channel")],
    ".m2ts": [Operation(EDIT, "ts:/service[1]/name", "X")],
    ".mxf": [Operation(EDIT, "mxf:/Identification[1]/CompanyName", "A longer company name than the original one"),
             Operation(EDIT, "mxf:/Identification[1]/ModificationDate", "2020-02-02T02:02:02Z")],
}


@pytest.mark.parametrize("ext", [".mkv", ".webm", ".avi", ".wmv", ".ts", ".m2ts", ".mxf"])
def test_native_video_containers_without_remux(work2, ext):
    src = work2(ext)
    h = sha(src)
    insp = engine.inspect_file(str(src))
    assert "native" in insp.adapter.lower()
    clean = ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
    assert clean.strategy != M.STRAT_REMUX and clean.media_verdict == M.M_BYTE_IDENTICAL
    for needle in ("Jane Doe", "Private title", "secret note", "My Private Channel", "SecretEdit"):
        assert not raw_contains(clean.output, needle), needle
    probe = ffprobe.probe(clean.output)
    leftovers = {k.lower(): v for k, v in (probe["format"].get("tags") or {}).items() if v}
    assert not {"title", "artist", "comment", "company_name", "product_name"} & set(leftovers), leftovers
    grown = ok(run(src, GROWTH[ext], suffix="_edit"))
    assert grown.strategy != M.STRAT_REMUX and grown.media_verdict == M.M_BYTE_IDENTICAL
    good, err = ffprobe.decode_check(grown.output)
    assert good, err
    assert sha(src) == h


def test_avi_growth_relocates_media_data(work2):
    src = work2(".avi")
    from app.containers.riffasf import AviFile
    avi = AviFile(str(src))
    r = ok(run(src, [Operation(ADD, value="z" * 5000, name="INFO:Comment", backend="avi"),
                     Operation(ADD, value="(c) Me", name="INFO:Copyright", backend="avi")]))
    f = fields(r.output)
    assert f["avi:/INFO/ICMT"].value == "z" * 5000 and f["avi:/INFO/ICOP"].value == "(c) Me"
    assert AviFile(r.output).movi.offset > avi.movi.offset
    assert ffprobe.stream_hashes(str(src)) == ffprobe.stream_hashes(r.output)


def test_avi_opendml_and_legacy_indexes_follow_the_data(tmp_path):
    """Hand-built AVI with an OpenDML super index, a standard index chunk and an absolute idx1."""
    from app.containers.riffasf import AviFile, RChunk

    def chunk(cid, data):
        return cid + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")

    def lst(typ, body):
        return b"LIST" + struct.pack("<I", 4 + len(body)) + typ + body

    def build(ix_offset, base, frame_offset):
        indx = struct.pack("<HBBI4s12x", 4, 0, 0, 1, b"00dc") + struct.pack("<QII", ix_offset, 40, 1)
        hdrl = lst(b"hdrl", chunk(b"avih", bytes(56)) + lst(b"strl", chunk(b"strh", b"vidsH264" + bytes(48))
                                                              + chunk(b"strf", bytes(40)) + chunk(b"indx", indx)))
        ix = struct.pack("<HBBI4sQI", 2, 0, 1, 1, b"00dc", base, 0) + struct.pack("<II", 8, 16)
        movi = lst(b"movi", chunk(b"ix00", ix) + chunk(b"00dc", b"FRAMEDATA-123456"))
        idx1 = chunk(b"idx1", struct.pack("<4sIII", b"00dc", 0x10, frame_offset, 16))
        body = b"AVI " + hdrl + movi + idx1
        return b"RIFF" + struct.pack("<I", len(body)) + body, 12 + len(hdrl)

    _data, movi_at = build(0, 0, 0)
    ix_at = movi_at + 12
    frame_at = ix_at + 8 + 32
    data, _ = build(ix_at, movi_at + 12, frame_at)
    src = tmp_path / "odml.avi"
    src.write_bytes(data)
    assert data[frame_at:frame_at + 4] == b"00dc" and data[ix_at:ix_at + 4] == b"ix00"
    avi = AviFile(str(src))
    avi.chunks.insert(1, RChunk(b"LIST", b"INFO", children=[RChunk(b"INAM", data=b"A new title\x00")]))
    out = tmp_path / "odml_out.avi"
    notes = avi.write(str(out))
    assert any("index offset" in n for n in notes), notes
    res = out.read_bytes()
    delta = len(res) - len(data)
    new = AviFile(str(out))
    indx = new.hdrl.find(b"LIST", b"strl").find(b"indx").data
    assert struct.unpack_from("<Q", indx, 24)[0] == ix_at + delta
    assert res[ix_at + delta:ix_at + delta + 4] == b"ix00"
    assert struct.unpack_from("<Q", res, ix_at + delta + 8 + 12)[0] == movi_at + 12 + delta       # standard index base
    idx1 = new.find(b"idx1").data
    assert struct.unpack_from("<I", idx1, 8)[0] == frame_at + delta
    assert res[frame_at + delta:frame_at + delta + 4] == b"00dc"
    assert new.media_sha256() == AviFile(str(src)).media_sha256()


def test_matroska_positions_stay_consistent(work2):
    src = work2(".mkv")
    r = ok(run(src, [Operation(EDIT, "mkv:/Info/Title", "T" * 3000)]))
    mkv = K.MkvFile(r.output)
    positions = {i.old_pos for i in mkv.level1}
    for sh in mkv.all(K.ID_SEEKHEAD):
        for seek in sh.find_all(K.ID_SEEK):
            assert seek.find(K.ID_SEEKPOS).uint() in positions
    cues = mkv.first(K.ID_CUES)
    clusters = {i.old_pos for i in mkv.level1 if i.id == K.ID_CLUSTER}
    assert cues is not None and all(tp.find(K.ID_CUECLUSTERPOS).uint() in clusters
                                    for p in cues.children for tp in p.find_all(K.ID_CUETRACKPOS))


def test_remux_is_only_a_fallback_and_needs_permission(work2):
    """No bundled format depends on a remux any more; the engine itself is still exercised here."""
    from app.formats import registry
    from app.formats.generic import RemuxAdapter

    class ForcedRemux(RemuxAdapter):
        extensions = (".flv",)
    forced = ForcedRemux()
    registry.register(forced)
    try:
        src = work2(".flv")
        insp = engine.inspect_file(str(src), use_cache=False)
        ops = [Operation(REMOVE, f.id) for f in insp.fields if f.backend == "ffmeta" and f.name.lower() in
               ("format:title", "format:artist")]
        assert len(ops) == 2
        refused = run(src, ops)
        assert refused.status == M.S_FAILED and "remux" in refused.errors[0].lower() and not refused.output
        r = engine.process_file(str(src), ops, OutputOptions(), M.Context(allow_remux=True))
        assert r.status in (M.S_SUCCESS, M.S_PARTIAL) and r.strategy == M.STRAT_REMUX
        assert r.media_verdict == M.M_BYTE_IDENTICAL
    finally:
        registry.ADAPTERS.remove(forced)
        registry._rebuild()
        engine._cache.clear()
    assert "native" in engine.inspect_file(str(src), use_cache=False).adapter.lower()


# ---------------------------------------------------------------------- FLV and Ogg, natively
def ogg_pages(path) -> list[tuple[int, int, int, bool]]:
    """(serial, sequence number, flags, checksum valid) of every page."""
    data, pos, out = Path(path).read_bytes(), 0, []
    while pos + 27 <= len(data):
        assert data[pos:pos + 4] == b"OggS", pos
        nseg = data[pos + 26]
        size = 27 + nseg + sum(data[pos + 27:pos + 27 + nseg])
        page = bytearray(data[pos:pos + size])
        stored = struct.unpack_from("<I", page, 22)[0]
        struct.pack_into("<I", page, 22, 0)
        serial, seq = struct.unpack_from("<II", page, 14)
        out.append((serial, seq, page[5], FO.ogg_crc(bytes(page)) == stored))
        pos += size
    return out


def assert_ogg_sound(path) -> None:
    pages = ogg_pages(path)
    assert pages and all(good for *_x, good in pages), "bad page checksum"
    for serial in {p[0] for p in pages}:
        seqs = [p[1] for p in pages if p[0] == serial]
        assert seqs == list(range(len(seqs))), "page sequence numbers are not continuous"
    good, err = ffprobe.decode_check(str(path))
    assert good, err


@pytest.mark.parametrize("ext", [".flv", ".ogg", ".ogv", ".opus", ".oga"])
def test_flv_and_ogg_are_edited_natively(work2, ext):
    src = work2(ext)
    h = sha(src)
    insp = engine.inspect_file(str(src))
    assert "native" in insp.adapter.lower()
    if ext != ".flv":
        assert_ogg_sound(src)
    clean = ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
    assert clean.strategy != M.STRAT_REMUX and clean.media_verdict == M.M_BYTE_IDENTICAL
    for needle in ("Jane Doe", "Private title", "secret note", "Lavf", "Lavc"):
        assert not raw_contains(clean.output, needle), needle
    probe = ffprobe.probe(clean.output)
    left = {k.lower() for scope in [probe["format"], *probe["streams"]] for k, v in (scope.get("tags") or {}).items() if v}
    assert not {"title", "artist", "comment", "encoder"} & left, left
    assert ffprobe.stream_hashes(str(src)) == ffprobe.stream_hashes(clean.output)
    if ext == ".flv":
        good, err = ffprobe.decode_check(clean.output)
        assert good, err
        assert FO.FlvFile(clean.output).metadata.value["filesize"] == os.path.getsize(clean.output)
    else:
        assert_ogg_sound(clean.output)
    assert sha(src) == h


def test_flv_script_data_editing(work2):
    src = work2(".flv")
    before = FO.FlvFile(str(src))
    assert before.metadata.value["filesize"] == os.path.getsize(src)
    r = ok(run(src, [Operation(EDIT, "flv:/onMetaData/title", "A much longer title " * 50),
                     Operation(REMOVE, "flv:/onMetaData/artist"),
                     Operation(ADD, value="(c) Me", name="onMetaData:copyright", backend="flv"),
                     Operation(ADD, value="XMP title", name="dc:title", backend="xmp")]))
    f = fields(r.output)
    assert f["flv:/onMetaData/title"].value == "A much longer title " * 50 and "flv:/onMetaData/artist" not in f
    assert f["flv:/onMetaData/copyright"].value == "(c) Me" and f["xmp:dc:title[1]"].value == "XMP title"
    assert f["flv:/onMetaData/duration"].protected and f["flv:/onMetaData/comment"].value == "secret note"
    after = FO.FlvFile(r.output)
    assert after.metadata.value["filesize"] == os.path.getsize(r.output) and after.xmp_script() is not None
    assert after.media_sha256() == before.media_sha256() and r.media_verdict == M.M_BYTE_IDENTICAL
    assert run(r.output, [Operation(REMOVE, "flv:/onMetaData/duration")]).status in (M.S_FAILED, M.S_SKIPPED)
    too_long = run(src, [Operation(EDIT, "flv:/onMetaData/title", "x" * 2000)], suffix="_long")
    assert too_long.status != M.S_SUCCESS and "1023" in " ".join(too_long.errors + too_long.notes + [x.message for x in too_long.results])
    back = ok(run(r.output, [Operation(REMOVE, "xmp-packet")], suffix="_noxmp"))
    assert FO.FlvFile(back.output).xmp_script() is None and not raw_contains(back.output, "XMP title")


@pytest.mark.parametrize("ext", [".ogg", ".ogv", ".opus", ".oga"])
def test_ogg_comment_editing_and_page_renumbering(work2, ext):
    src = work2(ext)
    pages_before = len(ogg_pages(src))
    f = fields(src)
    # the audio stream is the last one (in the .ogv file the first stream is Theora video)
    title = [k for k, v in f.items() if v.backend == "ogg" and v.name.lower().endswith(":title")][-1]
    artist = [k for k, v in f.items() if v.backend == "ogg" and v.name.lower().endswith(":artist")][-1]
    n = int(re.search(r"stream\[(\d+)\]", title).group(1))
    big = "cover " * 60000                                   # 360 kB: the comment header grows by 5 pages
    grown = ok(run(src, [Operation(EDIT, title, "A much longer title " * 30), Operation(REMOVE, artist),
                         Operation(ADD, value=big, name=f"Stream{n}:DESCRIPTION", backend="ogg"),
                         Operation(ADD, value="(c) Me", name=f"Stream{n}:COPYRIGHT", backend="ogg")]))
    assert grown.media_verdict == M.M_BYTE_IDENTICAL and any("renumbered" in n for n in grown.notes)
    assert_ogg_sound(grown.output)
    assert len(ogg_pages(grown.output)) >= pages_before + 5
    g = fields(grown.output)
    stream = title.split("/comment")[0]
    names = {v.name.split(":")[-1].lower(): v for v in g.values() if v.id.startswith(stream + "/comment")}
    assert names["title"].value == "A much longer title " * 30 and names["copyright"].value == "(c) Me"
    assert names["description"].value == big and "artist" not in names
    probe = ffprobe.probe(grown.output)
    tags = {k.lower(): v for scope in [probe["format"], *probe["streams"]] for k, v in (scope.get("tags") or {}).items()}
    assert tags.get("copyright") == "(c) Me"
    shrunk = ok(run(grown.output, [Operation(REMOVE, names["description"].id)], suffix="_small"))
    assert_ogg_sound(shrunk.output)
    assert len(ogg_pages(shrunk.output)) == pages_before and not raw_contains(shrunk.output, "cover cover")
    assert FO.OggFile(str(src)).media_sha256() == FO.OggFile(shrunk.output).media_sha256()
    assert ffprobe.stream_hashes(str(src)) == ffprobe.stream_hashes(shrunk.output)
    if ext == ".ogv":           # FFmpeg keeps Theora headers with 16-bit lengths: refused with an explanation
        refused = run(src, [Operation(ADD, value=big, name="Stream1:DESCRIPTION", backend="ogg")], suffix="_theora")
        assert refused.status == M.S_FAILED and "64 KB" in refused.errors[0] and not refused.output
        small = ok(run(src, [Operation(ADD, value="x" * 30000, name="Stream1:DESCRIPTION", backend="ogg")], suffix="_th"))
        assert_ogg_sound(small.output)


def test_ogg_flac_picture_block_and_chained_streams(work2, tmp_path):
    src = work2(".oga")
    ogg = FO.OggFile(str(src))
    st = next(iter(ogg.streams.values()))
    assert st.codec == "flac" and st.clean
    # insert a PICTURE block and an APPLICATION block the way a tagger would
    picture = bytes([6]) + (5000).to_bytes(3, "big") + b"JPEGDATA-Jane-Doe" + bytes(4983)
    app = bytes([2]) + (12).to_bytes(3, "big") + b"testSECRETID"
    last = st.packets[-1]
    st.packets[-1] = bytes([last[0] & 0x7F]) + last[1:]
    st.packets += [picture, bytes([app[0] | 0x80]) + app[1:]]
    first = bytearray(st.packets[0])
    struct.pack_into(">H", first, 7, len(st.packets) - 1)
    st.packets[0], st.first_dirty, st.dirty, st.wanted = bytes(first), True, True, len(st.packets)
    tagged = tmp_path / "tagged.oga"
    ogg.write(str(tagged))
    assert_ogg_sound(tagged)
    f = fields(tagged)
    blocks = [v for v in f.values() if "flac_block" in v.id]
    assert [b.name.split(" ")[-1] for b in blocks] == ["PICTURE", "APPLICATION"] and blocks[0].category == "thumbnail"
    clean = ok(run(tagged, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(tagged)))))
    assert_ogg_sound(clean.output)
    assert not raw_contains(clean.output, "JPEGDATA") and not raw_contains(clean.output, "SECRETID")
    out = FO.OggFile(clean.output)
    cleaned = next(iter(out.streams.values()))
    assert len(cleaned.packets) == 2 and struct.unpack_from(">H", cleaned.packets[0], 7)[0] == 1
    assert cleaned.packets[1][0] == 0x84 and out.media_sha256() == FO.OggFile(str(src)).media_sha256()
    # two files joined end to end form a chained stream: both comment headers are found and cleaned
    a, b = work2(".ogg", "a.ogg"), work2(".opus", "b.opus")
    chain = tmp_path / "chain.ogg"
    chain.write_bytes(a.read_bytes() + b.read_bytes())
    insp = engine.inspect_file(str(chain))
    assert len([x for x in insp.fields if x.name.lower().endswith(":title")]) == 2
    r = ok(run(chain, plan(PRESET["Full Deep Clean"], insp)))
    assert not raw_contains(r.output, "Jane Doe") and not raw_contains(r.output, "Private title")
    assert all(good for *_x, good in ogg_pages(r.output))
    assert FO.OggFile(r.output).media_sha256() == FO.OggFile(str(chain)).media_sha256()


def test_amf_and_vorbis_comment_round_trip():
    value = FO.EcmaArray({"duration": 2.0, "title": "T\u00e9st", "flag": True, "none": None,
                          "list": FO.StrictArray([1.0, "x"]), "obj": {"a": 1.0}, "long": "y" * 70000})
    date = FO.AmfDate(1700000000000.0)
    date.tz = -120
    value["date"] = date
    blob = FO.amf_write("onMetaData") + FO.amf_write(value)
    name, p = FO.amf_read(blob, 0)
    back, p = FO.amf_read(blob, p)
    assert name == "onMetaData" and p == len(blob) and back == value and isinstance(back, FO.EcmaArray)
    assert isinstance(back["date"], FO.AmfDate) and back["date"].tz == -120 and FO.amf_write(back) == FO.amf_write(value)
    vc = FO.VorbisComment(b"\x03vorbis", "vendor", [("TITLE", b"a=b"), ("ARTIST", "J\u00fcrgen".encode())])
    again = FO.VorbisComment.parse(vc.pack("vorbis"), "vorbis")
    assert again.vendor == "vendor" and again.items == vc.items and vc.pack("vorbis").endswith(b"\x01")
    with pytest.raises(M.MalformedFile):
        FO.VorbisComment.parse(b"\x03vorbis\xff\xff\xff\xff", "vorbis")
    assert FO.ogg_crc(b"") == 0 and FO.ogg_crc(b"123456789") == 0x89A1897F


# ---------------------------------------------------------------------- small units
def test_low_level_helpers():
    assert X.crc32_mpeg(b"123456789") == 0x0376E6E7
    for value in (0, 1, 126, 127, 128, 16383, 2 ** 28, 2 ** 40):
        enc = K.enc_size(value)
        assert K.read_size(enc, 0) == (value, len(enc))
    assert K.read_size(b"\xff", 0)[0] == K.UNKNOWN and K.read_id(b"\x1a\x45\xdf\xa3", 0) == (0x1A45DFA3, 4)
    assert X.read_ber(X.enc_ber(300, 4), 0) == (300, 4) and X.read_ber(b"\x05", 0) == (5, 1)
    assert X.mxf_ts(X.mxf_ts_bytes("2020-02-02T02:02:02Z")) == "2020-02-02T02:02:02Z"


def test_preset_names_never_collide_on_disk(tmp_path):
    pm = PresetManager(tmp_path / "presets")
    long_a, long_b = "x" * 100 + " A", "x" * 100 + " B"
    for name in (long_a, long_b, "a/b", "a?b"):
        pm.save(Preset(name, rules=[{"match": {}, "action": "keep"}]))
    assert {long_a, long_b, "a/b", "a?b"} <= set(pm.names())
    pm.save(Preset(long_a, description="updated"))
    assert pm.get(long_a).description == "updated" and len(pm.list()) == 7 + 4


def test_custom_filesystem_timestamp(work2):
    src = work2("png")
    r = ok(run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))),
               custom_fs_time="2001-02-03T04:05:06+00:00"))
    st = Path(r.output).stat()
    assert abs(st.st_mtime - 981173106) < 2 and abs(getattr(st, "st_birthtime", st.st_ctime) - 981173106) < 2


# ---------------------------------------------------------------------- co64 upgrade (large, opt-in)
@pytest.mark.skipif(not os.environ.get("METAFORGE_LARGE"), reason="set METAFORGE_LARGE=1 for the 4 GiB test")
def test_stco_is_upgraded_to_co64_when_offsets_pass_4gib(tmp_path):
    src = tmp_path / "edge.mp4"
    size = 2 ** 32 + 4096

    def box(t, p):
        return struct.pack(">I4s", 8 + len(p), t) + p
    ftyp = box(b"ftyp", b"isom\x00\x00\x02\x00isom")

    def moov(offsets):
        stco = box(b"stco", struct.pack(">II", 0, len(offsets)) + struct.pack(f">{len(offsets)}I", *offsets))
        return box(b"moov", box(b"mvhd", b"\x00" * 100) + box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", stco)))))
    base = len(ftyp) + len(moov([0, 0])) + 16
    offsets = [base + 64, 2 ** 32 - 8]                              # the second one is 8 bytes below the limit
    with open(src, "wb") as f:
        f.write(ftyp + moov(offsets) + struct.pack(">I4sQ", 1, b"mdat", 16 + size))
        for i, o in enumerate(offsets):
            f.seek(o)
            f.write(b"MARK%04d" % i)
        f.seek(base + size - 1)
        f.write(b"\x00")
    mp4 = iso.Mp4File(str(src))
    udta = iso.make_box(b"udta", children=[iso.make_qt_text(b"\xa9nam", "a title that moves the media data")])
    udta.parent = mp4.moov
    mp4.moov.children.append(udta)
    out = tmp_path / "edge_out.mp4"
    notes = mp4.write(str(out))
    assert any("co64" in n for n in notes)
    res = iso.Mp4File(str(out))
    co = next(b for b in res.moov.walk() if b.type == b"co64")
    assert not [b for b in res.moov.walk() if b.type == b"stco"]
    vals = struct.unpack_from(">2Q", co.raw, 8)
    assert vals[1] > 2 ** 32
    with open(out, "rb") as f:
        for i, o in enumerate(vals):
            f.seek(o)
            assert f.read(8) == b"MARK%04d" % i


# ---------------------------------------------------------------------- Xtra, loci, UTF-32 XMP
def test_windows_xtra_tags_and_3gpp_location(work2):
    base = work2("keys", "base.mov")
    src = base.with_name("win.mov")
    mp4 = iso.Mp4File(str(base))
    udta = mp4.moov.find(b"udta")
    filetime = struct.pack(">I", 14) + struct.pack(">H", 21) + struct.pack("<Q", 133500000000000000)
    encoding_time = struct.pack(">I", len(b"WM/EncodingTime")) + b"WM/EncodingTime" + struct.pack(">I", 1) + filetime
    xtra = (iso.xtra_text_entry("WM/Category", "Private") + iso.xtra_text_entry("WM/Category", "Family")
            + iso.xtra_text_entry("WM/Publisher", "Jane Doe Productions")
            + struct.pack(">I", 4 + len(encoding_time)) + encoding_time)
    loci = bytes(4) + b"\x15\xc7" + b"Home of Jane\x00" + b"\x00" + struct.pack(">iii", int(13.405 * 65536),
                                                                               int(52.52 * 65536), 34 << 16) + b"earth\x00\x00"
    for typ, raw in ((b"Xtra", xtra), (b"loci", loci)):
        box = iso.make_box(typ, raw)
        box.parent = udta
        udta.children.append(box)
    mp4.write(str(src))
    f = fields(src)
    assert f["box:/moov/udta/Xtra#WM/Category[1]"].value == "Private" and f["box:/moov/udta/Xtra#WM/Category[2]"].value == "Family"
    assert f["box:/moov/udta/Xtra#WM/EncodingTime"].value.startswith("2024-") and not f["box:/moov/udta/Xtra#WM/EncodingTime"].editable
    location = f["box:/moov/udta/loci"]
    assert location.category == "location" and "+52.51" in location.value and "Home of Jane" in location.value
    r = ok(run(src, [Operation(REMOVE, "box:/moov/udta/Xtra#WM/Category[2]"), Operation(REMOVE, "box:/moov/udta/Xtra#WM/Category[1]"),
                     Operation(EDIT, "box:/moov/udta/Xtra#WM/Publisher", "Nobody"), Operation(REMOVE, "box:/moov/udta/loci")]))
    g = fields(r.output)
    assert [k for k in g if "Xtra#" in k] == ["box:/moov/udta/Xtra#WM/Publisher", "box:/moov/udta/Xtra#WM/EncodingTime"]
    assert g["box:/moov/udta/Xtra#WM/Publisher"].value == "Nobody" and "box:/moov/udta/loci" not in g
    for needle in ("Private", "Family", "Jane Doe Productions", "Home of Jane"):
        assert not raw_contains(r.output, needle), needle
    assert exiftool.read_tags(r.output).get("Microsoft:Publisher", exiftool.read_tags(r.output).get("QuickTime:Microsoft:Publisher")) == "Nobody"
    clean = ok(run(src, plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))), suffix="_deep"))
    assert iso.Mp4File(clean.output).moov.find(b"udta", b"Xtra") is None and r.media_verdict == M.M_BYTE_IDENTICAL


def test_utf32_xmp_packets_are_edited_in_their_encoding():
    from app.xmp.packet import XmpPacket
    text = F.AE_XMP
    for codec, bom in (("utf-32-le", b"\xff\xfe\x00\x00"), ("utf-32-be", b"\x00\x00\xfe\xff"), ("utf-32-le", b"")):
        raw = bom + text.lstrip("﻿").encode(codec) + bytes(8)
        pk = XmpPacket.parse(raw)
        assert pk.encoding == codec and pk.prop_map()["xmp:CreatorTool"].value == F.AE_TOOL
        assert pk.serialize() == raw                                  # untouched packets stay byte-identical
        assert not pk.apply(["xmpMM:DocumentID"], {"xmp:CreatorTool": "Tööl"}, {})
        out = pk.serialize()
        assert out.startswith(bom) and out.endswith(bytes(8))
        again = XmpPacket.parse(out)
        assert again.prop_map()["xmp:CreatorTool"].value == "Tööl" and "xmpMM:DocumentID" not in again.prop_map()


def test_matroska_chapters_and_attachments_can_be_created(work2, lib, tmp_path):
    src = work2(".mkv")
    assert not [k for k in fields(src) if "Chapters" in k or "Attachments" in k]
    cover = lib["jpeg_plain"]
    r = ok(run(src, [Operation(ADD, value="Second part", name="Chapter:00:00:01.000", backend="mkv"),
                     Operation(ADD, value="Opening", name="Chapter:0", backend="mkv"),
                     Operation(ADD, value=str(cover), name="Attachment:cover.jpg", backend="mkv")]))
    assert r.media_verdict == M.M_BYTE_IDENTICAL
    probe = ffprobe.probe(r.output)
    chapters = subprocess.run([str(Path(F.fixture_ffmpeg()).with_name("ffprobe.exe")), "-v", "error", "-show_chapters",
                               "-of", "json", r.output], capture_output=True, text=True).stdout
    assert '"title": "Opening"' in chapters and '"title": "Second part"' in chapters
    assert chapters.index("Opening") < chapters.index("Second part")
    attached = [s for s in probe["streams"] if s.get("tags", {}).get("filename") == "cover.jpg"]
    assert attached and attached[0]["tags"]["mimetype"] == "image/jpeg"
    f = fields(r.output)
    assert f["mkv:/Chapters/Chapter[1]"].value == "00:00:00.000" and f["mkv:/Chapters/Chapter[2]/Title[1]"].value == "Second part"
    assert f["mkv:/Attachments/File[1]"].name == "Attachment1:cover.jpg"
    other = lib["jpeg"]                        # a different, valid picture
    e = ok(run(r.output, [Operation(REMOVE, "mkv:/Chapters/Chapter[1]"), Operation(EDIT, "mkv:/Chapters/Chapter[2]/Title[1]", "Only"),
                          Operation(EDIT, "mkv:/Attachments/File[1]", str(other))], suffix="_e"))
    g = fields(e.output)
    assert g["mkv:/Chapters/Chapter[1]/Title[1]"].value == "Only" and "mkv:/Chapters/Chapter[2]" not in g
    assert g["mkv:/Attachments/File[1]"].value.endswith(f"{other.stat().st_size} bytes") and raw_contains(e.output, "TestCam")
    gone = ok(run(e.output, [Operation(REMOVE, "mkv:/Chapters/Chapter[1]"), Operation(REMOVE, "mkv:/Attachments/File[1]")],
                  suffix="_none"))
    assert not [k for k in fields(gone.output) if "Chapters" in k or "Attachments" in k]
    assert K.MkvFile(gone.output).clusters_sha256() == K.MkvFile(str(src)).clusters_sha256()
    good, err = ffprobe.decode_check(gone.output)
    assert good, err
    missing = run(src, [Operation(ADD, value=str(tmp_path / "nope.png"), name="Attachment:x.png", backend="mkv")], suffix="_x")
    assert missing.status != M.S_SUCCESS


def test_secondary_picture_offsets_follow_segment_changes(work2):
    """A comment added after the MPF index must not break access to the second picture of an MPO file."""
    from PIL import Image
    src = work2("mpo")
    with Image.open(src) as im:
        assert im.format == "MPO" and im.n_frames == 2
        im.seek(1)
        second = im.convert("RGB").tobytes()
    jf = J.JpegFile(str(src))
    order = [x.label for x in jf.segments]
    r = ok(run(src, [Operation(ADD, value="a comment that sits behind the MPF index " * 20, name="Comment",
                                backend="segment")]))
    out = [x.label for x in J.JpegFile(r.output).segments]
    assert out.index("COM") > out.index("MPF") and "MPF" in order
    with Image.open(r.output) as im:
        assert im.format == "MPO" and im.n_frames == 2
        im.seek(1)
        assert im.convert("RGB").tobytes() == second
    tags = exiftool.read_tags(r.output)
    assert not any("Warning" in k or "Error" in k for k in tags), [v for k, v in tags.items() if "Warning" in k]
