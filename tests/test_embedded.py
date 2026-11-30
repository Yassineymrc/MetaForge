"""Files inside files: secondary JPEG pictures, motion-photo video, Photoshop smart objects."""
from __future__ import annotations

import struct
from pathlib import Path

import pytest

from app.containers import jpeg as J
from app.containers import psdgif as G
from app.core import engine
from app.core import models as M
from app.core.models import EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.inspectors import exiftool, ffprobe
from app.presets.manager import BUILTINS, plan
from app.verification import hashing
from tests import fixture_factory as F
from tests import fixture_factory2 as F2
from tests.conftest import sha

PRESET = {p.name: p for p in BUILTINS}
PRIVATE = ("Jane Doe", "JaneDoe", "TestCam", "SN-0012345678", "Berlin")


def run(path, ops, **kw) -> M.ProcessReport:
    return engine.process_file(str(path), ops, OutputOptions(**kw))


def ok(r: M.ProcessReport) -> M.ProcessReport:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED)])
    return r


def fields(path) -> dict[str, M.MetaField]:
    return engine.inspect_file(str(path), use_cache=False).field_map()


def has(path, text: str) -> bool:
    data = Path(path).read_bytes()
    return any(text.encode(enc) in data for enc in ("utf-8", "utf-16-le", "utf-16-be"))


def trailer_items(path) -> list[tuple[str, bytes]]:
    jf = J.JpegFile(str(path))
    data = jf._read(*jf.trailer_range)
    return [(kind, data[s:e]) for kind, s, e in J.split_trailer(data)]


# ------------------------------------------------------------------------------ JPEG: pictures behind the image
def test_secondary_picture_metadata_is_cleaned_in_place(lib, tmp_path):
    main = lib["jpeg_plain"].read_bytes()
    second = lib["jpeg"].read_bytes()                      # full of EXIF, GPS, IPTC and XMP
    src = tmp_path / "burst.jpg"
    src.write_bytes(main + second + b"\x00" * 6 + second)  # two secondary pictures with padding between them
    h = sha(src)
    insp = engine.inspect_file(str(src))
    f = insp.field_map()
    assert f["emb:picture[1]|et:IFD0:Artist"].value == "Jane Doe" and f["emb:picture[2]|xmp:dc:title[1]"].value
    assert f["emb:picture[1]|et:IFD0:Artist"].name == "Secondary picture 1 > IFD0:Artist"
    assert sum(1 for x in insp.findings if x.field_id.startswith("emb:")) > 0       # the privacy audit sees them
    ops = plan(PRESET["Full Deep Clean"], insp)
    assert [o for o in ops if o.field_id.startswith("emb:picture[2]|")]
    r = ok(run(src, ops))
    for needle in PRIVATE:
        assert not has(r.output, needle), needle
    assert Path(r.output).stat().st_size == src.stat().st_size, "every picture keeps its slot"
    before, after = trailer_items(src), trailer_items(r.output)
    assert [k for k, _d in after if k == "jpeg"] == ["jpeg", "jpeg"] and len(after) >= len(before)
    pictures = [d for k, d in after if k == "jpeg"]
    for n, data in enumerate(pictures):
        one = tmp_path / f"extracted{n}.jpg"
        one.write_bytes(data)
        assert hashing.pixel_fingerprint(str(one)) == hashing.pixel_fingerprint(str(lib["jpeg"]))
        tags = exiftool.read_tags(str(one))
        assert "EXIF:IFD0:Artist" not in tags and not any(k.startswith(("XMP:", "IPTC:")) for k in tags)
        assert tags.get("EXIF:IFD0:Orientation")                                    # rendering data is kept
    assert any(k.startswith("embedded picture[1]") for k in r.hashes["payload_after"])
    assert r.hashes["payload_before"] == r.hashes["payload_after"]
    assert hashing.pixel_fingerprint(r.output) == hashing.pixel_fingerprint(str(src)) and sha(src) == h
    # one tag in one picture: everything else in both pictures stays
    one = ok(run(src, [Operation(REMOVE, "emb:picture[2]|et:IFD0:Artist")], suffix="_one"))
    g = fields(one.output)
    assert "emb:picture[2]|et:IFD0:Artist" not in g and g["emb:picture[1]|et:IFD0:Artist"].value == "Jane Doe"
    assert g["emb:picture[2]|et:IFD0:Model"].value == "TC-1000"


def test_indexed_secondary_picture_can_grow(lib, tmp_path):
    """An MPO file: the multi-picture index stores size and offset of the second picture."""
    from PIL import Image
    from app.containers.tiffexif import TiffBlob
    src = tmp_path / "stereo.jpg"
    base = tmp_path / "base.jpg"
    Image.new("RGB", (96, 64), (200, 40, 40)).save(base, "MPO", save_all=True,
                                                    append_images=[Image.new("RGB", (48, 32), (40, 40, 200))])
    # replace the second picture by one that carries EXIF, GPS, IPTC and XMP, and record its size in the index
    jf = J.JpegFile(str(base))
    second_file = lib["jpeg"].read_bytes()
    seg = next(x for x in jf.segments if x.label == "MPF")
    blob = TiffBlob(bytearray(seg.payload), 4)
    entry = blob.entry("IFD0", 0xB002)
    payload = bytearray(seg.payload)
    struct.pack_into(blob.bo + "I", payload, entry.value_pos + 16 + 4, len(second_file))
    seg.payload = bytes(payload)
    jf.new_trailer = second_file
    jf.write(str(src))
    with Image.open(src) as im:
        assert im.format == "MPO" and im.n_frames == 2
        im.seek(1)
        second = im.convert("RGB").tobytes()
    f = fields(src)
    artist = f["emb:picture[1]|et:IFD0:Artist"]
    assert artist.value == "Jane Doe"
    longer = "A much longer artist name than the original one " * 8
    r = ok(run(src, [Operation(EDIT, artist.id, longer)]))
    assert any("multi-picture index was updated" in n for n in r.notes)
    assert Path(r.output).stat().st_size > src.stat().st_size
    with Image.open(r.output) as im:
        assert im.format == "MPO" and im.n_frames == 2
        im.seek(1)
        assert im.convert("RGB").tobytes() == second
    assert fields(r.output)["emb:picture[1]|et:IFD0:Artist"].value == longer.strip()
    tags = exiftool.read_tags(r.output)
    assert not any("Warning" in k or "Error" in k for k in tags)
    clean = ok(run(r.output, plan(PRESET["Full Deep Clean"], engine.inspect_file(r.output)), suffix="_c"))
    with Image.open(clean.output) as im:
        im.seek(1)
        assert im.convert("RGB").tobytes() == second
    assert not has(clean.output, "Jane Doe") and not has(clean.output, "longer artist")


def test_motion_photo_video_is_cleaned_inside_the_picture(lib, tmp_path):
    main = lib["jpeg_plain"].read_bytes()
    video = lib["ae"].read_bytes()                         # an MP4 with Adobe XMP and a private project path
    src = tmp_path / "motion.jpg"
    src.write_bytes(main + video)
    insp = engine.inspect_file(str(src))
    emb = [x for x in insp.fields if x.id.startswith("emb:video[1]|")]
    assert emb and any("CreatorTool" in x.name for x in emb)
    private = [x for x in emb if "JaneDoe" in x.value or "Jane Doe" in x.value]
    assert private
    r = ok(run(src, plan(PRESET["After Effects Privacy"], insp)))
    assert not has(r.output, "JaneDoe") and Path(r.output).stat().st_size == src.stat().st_size
    items = trailer_items(r.output)
    assert [k for k, _d in items][0] == "mp4"
    out_video = tmp_path / "extracted.mp4"
    out_video.write_bytes(b"".join(d for _k, d in items))              # the video and the padding that follows it
    assert ffprobe.stream_hashes(str(out_video)) == ffprobe.stream_hashes(str(lib["ae"]))
    good, err = ffprobe.decode_check(str(out_video))
    assert good, err
    kept = fields(r.output)
    assert any("CreatorTool" in k and "After Effects" in v.value for k, v in kept.items() if k.startswith("emb:video[1]|"))
    assert hashing.pixel_fingerprint(r.output) == hashing.pixel_fingerprint(str(src))


def test_gain_map_properties_are_rendering_critical(lib, tmp_path):
    from app.formats.base import xmp_fields
    packet = (F.AE_XMP.replace('xmlns:xmp="http://ns.adobe.com/xap/1.0/"',
                               'xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/"')
              .replace('xmp:CreateDate="', 'hdrgm:Version="1.0"\n   xmp:CreateDate="', 1))
    insp = M.Inspection(path="x")
    got = {f.name: f for f in xmp_fields(packet.encode("utf-8"), 0, "test", 0, 0, insp)}
    assert not insp.warnings, insp.warnings
    assert got["hdrgm:Version"].rendering_critical and got["hdrgm:Version"].category == "rendering"
    assert not got["xmp:CreatorTool"].rendering_critical


def test_trailer_layout():
    jpeg = b"\xff\xd8\xff\xe0\x00\x04JF\xff\xda\x00\x02" + b"\x12\xff\x00\x34" + b"\xff\xd9"
    mp4 = struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0) + struct.pack(">I4s", 12, b"free") + b"abcd"
    data = jpeg + bytes(5) + mp4 + jpeg + b"unknown tail"
    kinds = J.split_trailer(data)
    assert [k for k, _s, _e in kinds] == ["jpeg", "gap", "mp4", "jpeg", "other"]
    assert data[kinds[2][1]:kinds[2][2]] == mp4 and data[kinds[3][1]:kinds[3][2]] == jpeg
    assert J.jpeg_extent(jpeg[:-2], 0) is None and J.mp4_extent(b"\x00\x00\x00\x08ftyp", 0) is None


# ------------------------------------------------------------------------------ Photoshop smart objects
def ustr(text: str) -> bytes:
    return struct.pack(">I", len(text)) + text.encode("utf-16-be")


def link_record(kind: bytes, uid: str, name: str, ftype: bytes, payload: bytes = b"", paths: dict | None = None) -> bytes:
    body = kind + struct.pack(">I", 7) + bytes([len(uid)]) + uid.encode("latin-1") + ustr(name) + ftype + b"    "
    body += struct.pack(">Q", len(payload)) + b"\x00"                    # file size, no open-parameter descriptor
    if kind == b"liFE":
        items = b"".join(struct.pack(">I", len(k)) + k.encode() + b"TEXT" + ustr(v + "\x00") for k, v in (paths or {}).items())
        body += struct.pack(">I", 16) + ustr("\x00") + struct.pack(">I", 0) + b"null" + struct.pack(">I", len(paths or {})) + items
        body += struct.pack(">IBBBBd", 2025, 7, 4, 14, 30, 0.0) + struct.pack(">Q", 123456)
    else:
        body += payload
    body += ustr("") + struct.pack(">d", 0.0) + b"\x00"                  # child document id, modification time, lock
    rec = struct.pack(">Q", len(body)) + body
    return rec + bytes(-len(rec) % 4)


def make_smart_psd(path: Path, embedded: bytes, exif_source: Path) -> Path:
    """A PSD whose layer section holds an embedded smart-object file and an external link, as Photoshop lays
    them out: tagged blocks behind the (here empty) layer records."""
    plain = F2.make_psd(path.with_name("plain.psd"), exif_source).read_bytes()
    pf = G.PsdFile(str(path.with_name("plain.psd")))
    lnk2 = link_record(b"liFD", "5a3c7d10-1111-2222-3333-444455556666", "portrait of Jane Doe.jpg", b"JPEG", embedded)
    lnke = link_record(b"liFE", "9b1e0f20-aaaa-bbbb-cccc-ddddeeeeffff", "client logo.psd", b"8BPS", b"",
                       {"fullPath": "file:///C:/Users/JaneDoe/Secret%20Project/client%20logo.psd",
                        "originalPath": "C:\\Users\\JaneDoe\\Secret Project\\client logo.psd", "relPath": "client logo.psd"})
    blocks = (b"8BIMPlLd" + struct.pack(">I", 8) + b"plcdtest"
              + b"8BIMlnk2" + struct.pack(">I", len(lnk2)) + lnk2
              + b"8BIMlnkE" + struct.pack(">I", len(lnke)) + lnke
              + b"8BIMPatt" + struct.pack(">I", 4) + b"\x01\x02\x03\x04")
    section = struct.pack(">I", 0) + struct.pack(">I", 0) + blocks       # no layer records, no global mask
    # the fixture PSD has an empty layer section (4 zero bytes) right behind its resources
    assert plain[pf.res_end:pf.res_end + 4] == bytes(4)
    path.write_bytes(plain[:pf.res_end] + struct.pack(">I", len(section)) + section + plain[pf.res_end + 4:])
    return path


def test_smart_object_documents_and_link_paths(lib, tmp_path):
    src = make_smart_psd(tmp_path / "smart.psd", lib["jpeg"].read_bytes(), lib["jpeg"])
    h = sha(src)
    pixels = hashing.pixel_fingerprint(str(src))
    pf = G.PsdFile(str(src))
    assert [(r.kind, r.data_len > 0) for r in pf.linked] == [(b"liFD", True), (b"liFE", False)]
    assert [b.key for b in pf.blocks] == [b"PlLd", b"lnk2", b"lnkE", b"Patt"] and all(b.parsed for b in pf.blocks if b.key in G.LINK_KEYS)
    insp = engine.inspect_file(str(src))
    f = insp.field_map()
    assert f["psd:/smartobject-1/name"].value == "portrait of Jane Doe.jpg"
    assert "JaneDoe" in f["psd:/smartobject-2/text:fullPath"].value and f["psd:/smartobject-2/text:originalPath"].category == "path"
    assert f["emb:smartobject[1]|et:IFD0:Artist"].value == "Jane Doe"
    assert f["emb:smartobject[1]|et:IFD0:Artist"].name == "Smart object 1 > IFD0:Artist"
    r = ok(run(src, plan(PRESET["Full Deep Clean"], insp)))
    for needle in PRIVATE + ("Secret Project", "portrait of Jane"):
        assert not has(r.output, needle), needle
    out = G.PsdFile(r.output)
    assert [b.key for b in out.blocks] == [b"PlLd", b"lnk2", b"lnkE", b"Patt"] and out.blocks[-1].next == out.lm_end
    assert out.linked[0].name == "" and out.linked[0].unique_id == pf.linked[0].unique_id
    assert out.linked[1].unique_id == pf.linked[1].unique_id and not any(t.strip() for _k, _o, _n, t in out.linked[1].texts)
    embedded = tmp_path / "embedded.jpg"
    embedded.write_bytes(out.linked_data(out.linked[0]))
    assert hashing.pixel_fingerprint(str(embedded)) == hashing.pixel_fingerprint(str(lib["jpeg"]))
    tags = exiftool.read_tags(str(embedded))
    assert "EXIF:IFD0:Artist" not in tags and "EXIF:GPS:GPSLatitude" not in tags and tags.get("EXIF:IFD0:Orientation")
    assert out.linked[0].data_len < pf.linked[0].data_len
    assert r.hashes["payload_before"] == r.hashes["payload_after"] and "smart_object_records" in r.hashes["payload_after"]
    assert any(k.startswith("embedded smartobject[1]") for k in r.hashes["payload_after"])
    assert hashing.pixel_fingerprint(r.output) == pixels and sha(src) == h
    # the image data behind the layer section is exactly where the section length says it is
    assert Path(r.output).read_bytes()[out.lm_end:] == src.read_bytes()[pf.lm_end:]
    # single, targeted changes
    one = ok(run(src, [Operation(EDIT, "psd:/smartobject-1/name", "photo.jpg"),
                       Operation(REMOVE, "emb:smartobject[1]|et:GPS:GPSLatitude")], suffix="_one"))
    g = fields(one.output)
    assert g["psd:/smartobject-1/name"].value == "photo.jpg" and "emb:smartobject[1]|et:GPS:GPSLatitude" not in g
    assert g["emb:smartobject[1]|et:IFD0:Artist"].value == "Jane Doe" and "JaneDoe" in g["psd:/smartobject-2/text:fullPath"].value
    longer = ok(run(src, [Operation(EDIT, "emb:smartobject[1]|et:IFD0:Artist", "Somebody with a much longer name " * 6)],
                    suffix="_grow"))
    grown = G.PsdFile(longer.output)
    assert grown.linked[0].data_len > pf.linked[0].data_len and grown.blocks[-1].next == grown.lm_end
    assert hashing.pixel_fingerprint(longer.output) == pixels


def test_psd_without_smart_objects_is_unchanged_in_behaviour(lib, tmp_path):
    src = F2.make_psd(tmp_path / "art.psd", lib["jpeg"])
    pf = G.PsdFile(str(src))
    assert not pf.linked and not pf.blocks and pf.payload_ranges() == [(0, pf.res_start), (pf.res_end, pf.size)]
    assert not [k for k in fields(src) if k.startswith(("emb:", "psd:/smartobject"))]


def test_descriptor_walker():
    texts: list = []
    desc = ustr("\x00") + struct.pack(">I", 0) + b"null" + struct.pack(">I", 4) \
        + struct.pack(">I", 0) + b"Nm  " + b"TEXT" + ustr("hello\x00") \
        + struct.pack(">I", 0) + b"Cnt " + b"long" + struct.pack(">i", 5) \
        + struct.pack(">I", 4) + b"list" + b"VlLs" + struct.pack(">I", 2) + b"doub" + struct.pack(">d", 1.5) + b"bool\x01" \
        + struct.pack(">I", 0) + b"Sub " + b"Objc" + ustr("\x00") + struct.pack(">I", 0) + b"null" + struct.pack(">I", 1) \
        + struct.pack(">I", 0) + b"Pth " + b"TEXT" + ustr("C:\\x\x00")
    end = G.skip_descriptor(desc + b"tail", 0, 0, texts)
    assert end == len(desc) and [(k, t) for k, _o, _n, t in texts] == [("Nm", "hello"), ("Pth", "C:\\x")]
    with pytest.raises(M.MalformedFile):
        G.skip_descriptor(ustr("\x00") + struct.pack(">I", 0) + b"null" + struct.pack(">I", 1) + struct.pack(">I", 0) + b"Key " + b"????", 0)
