"""The native EXIF engine: typed edits, growth, new tags and new directories - without ExifTool writing anything."""
from __future__ import annotations

import struct
from pathlib import Path

import pytest

from app.containers import jpeg as J
from app.containers import tiffexif as T
from app.containers.heif import HeifItems
from app.containers.isobmff import Mp4File
from app.core import engine
from app.core import models as M
from app.core.models import ADD, EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.formats import base as B
from app.inspectors import exiftool
from app.verification import hashing
from tests import fixture_factory as F
from tests import fixture_factory2 as F2


def run(path, ops, **kw) -> M.ProcessReport:
    return engine.process_file(str(path), ops, OutputOptions(**kw))


def ok(r: M.ProcessReport) -> M.ProcessReport:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED, M.V_WARNING)])
    return r


def add(name: str, value: str) -> Operation:
    return Operation(ADD, value=value, name=name, backend="exiftool")


@pytest.fixture()
def writes(monkeypatch):
    """Every call that would let ExifTool modify a file is recorded here."""
    calls: list = []
    real_tags, real_xmp = exiftool.write_tags, exiftool.write_xmp_block

    def tags(path, args, **kw):
        calls.append(list(args))
        return real_tags(path, args, **kw)

    def xmp(path, packet, **kw):
        calls.append(["xmp-block"])
        return real_xmp(path, packet, **kw)
    monkeypatch.setattr(exiftool, "write_tags", tags)
    monkeypatch.setattr(exiftool, "write_xmp_block", xmp)
    return calls


def exif_blob(path) -> T.TiffBlob:
    seg = next(s for s in J.JpegFile(str(path)).segments if s.label == "EXIF")
    return T.TiffBlob(bytearray(seg.payload), len(J.SIG_EXIF))


EDITS = [Operation(EDIT, "et:IFD0:Artist", "A considerably longer artist name than the one stored before"),
         Operation(EDIT, "et:GPS:GPSLatitude", "-33.8688"),
         Operation(EDIT, "et:GPS:GPSLongitude", "151 deg 12' 33.48\" E"),
         Operation(EDIT, "et:GPS:GPSAltitude", "58.5 m"),
         Operation(EDIT, "et:IFD0:Orientation", "1"),
         Operation(EDIT, "et:ExifIFD:DateTimeOriginal", "2020:01:02 03:04:05"),
         add("ExifIFD:ExposureTime", "1/250"), add("ExifIFD:FNumber", "2.8"),
         add("ExifIFD:UserComment", "Grüße aus Köln"), add("ExifIFD:LensMake", "TestLens Co"),
         add("GPS:GPSDateStamp", "2024:05:06"), add("IFD0:XPTitle", "Windows title")]


def test_typed_edits_new_tags_and_growth_in_jpeg(work, writes):
    src = work("jpeg")
    pixels = hashing.pixel_fingerprint(str(src))
    r = ok(run(src, EDITS))
    assert writes == [], "ExifTool was asked to write although the native engine can do all of this"
    assert any("appended behind" in n for n in r.notes) and r.media_verdict == M.M_BYTE_IDENTICAL
    t = exiftool.read_tags(r.output)
    assert "ExifTool:Warning" not in t and "ExifTool:Error" not in t
    assert t["EXIF:IFD0:Artist"].startswith("A considerably longer") and t["EXIF:IFD0:Orientation"] == "Horizontal (normal)"
    assert t["EXIF:GPS:GPSLatitude"].startswith("33 deg 52' 7.68") and t["EXIF:GPS:GPSLatitudeRef"] == "South"
    assert t["EXIF:GPS:GPSLongitude"].startswith("151 deg 12' 33.48") and t["EXIF:GPS:GPSLongitudeRef"] == "East"
    assert t["EXIF:GPS:GPSAltitude"] == "58.5 m" and t["EXIF:GPS:GPSDateStamp"] == "2024:05:06"
    assert t["EXIF:ExifIFD:DateTimeOriginal"] == "2020:01:02 03:04:05" and t["EXIF:ExifIFD:ExposureTime"] == "1/250"
    assert t["EXIF:ExifIFD:FNumber"] == "2.8" and t["EXIF:ExifIFD:UserComment"] == "Grüße aus Köln"
    assert t["EXIF:ExifIFD:LensMake"] == "TestLens Co" and t["EXIF:IFD0:XPTitle"] == "Windows title"
    # everything that was not selected is still there
    assert t["EXIF:IFD0:Make"] == "TestCam" and t["EXIF:ExifIFD:SerialNumber"] == "SN-0012345678"
    assert t["IPTC:By-line"] == "Jane Doe" and hashing.pixel_fingerprint(r.output) == pixels
    assert not Path(r.output).read_bytes().count(b"Jane Doe\x00(c)")          # the old artist value was wiped


def test_exif_is_created_from_nothing_and_removed_again(work, writes):
    src = work("jpeg_plain")
    assert not any(s.label == "EXIF" for s in J.JpegFile(str(src)).segments)
    r = ok(run(src, [add("IFD0:Artist", "Jane Doe"), add("IFD0:Copyright", "(c) Jane"),
                     add("ExifIFD:DateTimeOriginal", "2024:01:02 03:04:05"), add("GPS:GPSLatitude", "48.8566"),
                     add("GPS:GPSLongitude", "2.3522"), add("GPS:GPSAltitude", "-12")]))
    assert writes == [] and any("created by the native engine" in n for n in r.notes)
    t = exiftool.read_tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "Jane Doe" and t["EXIF:GPS:GPSLatitudeRef"] == "North"
    assert t["EXIF:GPS:GPSLongitude"].startswith("2 deg 21' 7.92") and t["EXIF:GPS:GPSAltitudeRef"] == "Below Sea Level"
    assert t["EXIF:GPS:GPSVersionID"] == "2.3.0.0" and t["EXIF:ExifIFD:ExifVersion"] == "0232"
    assert "ExifTool:Warning" not in t
    insp = engine.inspect_file(r.output)
    wipe = [Operation(REMOVE, f.id) for f in insp.fields if f.backend == "exiftool" and f.group == "EXIF" and f.removable]
    back = ok(run(r.output, wipe, suffix="_none"))
    assert writes == [] and not any(s.label == "EXIF" for s in J.JpegFile(back.output).segments)
    assert not any(k.startswith("EXIF:") for k in exiftool.read_tags(back.output))
    assert hashing.pixel_fingerprint(back.output) == hashing.pixel_fingerprint(str(src))


def test_existing_data_never_moves(work, writes):
    """Maker notes and every untouched value stay at the same offset, whatever is added or grows."""
    src = work("jpeg")
    jf = J.JpegFile(str(src))
    seg = next(s for s in jf.segments if s.label == "EXIF")
    blob = T.TiffBlob(bytearray(seg.payload), len(J.SIG_EXIF))
    note = b"FAKEMAKER\x00" + struct.pack("<I", 0x11223344) * 40             # stands for offset-sensitive vendor data
    assert blob.set_value("ExifIFD", T.T_MAKERNOTE, 7, len(note), note)
    seg.payload = blob.render()
    jf.write(str(src))
    before = exif_blob(src)
    where = {(n, e.tag): (e.value_pos, e.value_size) for n, d in before.ifds.items() for e in d.entries if not e.inline}
    r = ok(run(src, EDITS + [Operation(REMOVE, "et:IFD0:Software")]))
    assert writes == []
    after = exif_blob(r.output)
    edited = {("IFD0", 0x013B), ("GPS", 2), ("GPS", 4), ("GPS", 6), ("ExifIFD", 0x9003), ("IFD0", 0x0131)}
    moved = {k for k, v in where.items() if k not in edited and
             (after.entry(*k) is None or (after.entry(*k).value_pos, after.entry(*k).value_size) != v)}
    assert not moved, moved
    m = after.entry("ExifIFD", T.T_MAKERNOTE)
    assert bytes(after.data[m.value_pos:m.value_pos + m.value_size]) == note
    assert m.value_pos == where[("ExifIFD", T.T_MAKERNOTE)][0]


@pytest.mark.parametrize("key", ["png", "webp_still", "tiff", "psd"])
def test_native_exif_in_other_containers(work, lib, writes, tmp_path, key):
    src = F2.make_psd(tmp_path / "art.psd", lib["jpeg"]) if key == "psd" else work(key)
    pixels = hashing.pixel_fingerprint(str(src))
    had = any(f.id == "et:IFD0:Artist" for f in engine.inspect_file(str(src)).fields)
    ops = [Operation(EDIT, "et:IFD0:Artist", "Somebody with a much longer name than before") if had
           else add("IFD0:Artist", "Somebody with a much longer name than before"),
           add("ExifIFD:DateTimeOriginal", "2021:02:03 04:05:06"), add("ExifIFD:ISO", "400"),
           add("GPS:GPSLongitude", "-0.1276"), add("GPS:GPSLatitude", "51.5072")]
    r = ok(run(src, ops))
    assert writes == []
    t = exiftool.read_tags(r.output)
    assert "ExifTool:Warning" not in t and "ExifTool:Error" not in t
    assert t["EXIF:IFD0:Artist"].startswith("Somebody with") and t["EXIF:ExifIFD:ISO"] == "400"
    assert t["EXIF:ExifIFD:DateTimeOriginal"] == "2021:02:03 04:05:06"
    assert t["EXIF:GPS:GPSLongitudeRef"] == "West" and t["EXIF:GPS:GPSLatitude"].startswith("51 deg 30' 25.92")
    assert hashing.pixel_fingerprint(r.output) == pixels and r.media_verdict == M.M_BYTE_IDENTICAL
    if key == "tiff":
        assert Path(r.output).read_bytes().startswith(src.read_bytes()[:8][:4])      # still the same byte order
        assert Path(r.output).stat().st_size > src.stat().st_size


def test_values_the_engine_cannot_parse_go_to_exiftool(work, writes):
    src = work("jpeg")
    r = ok(run(src, [Operation(EDIT, "et:IFD0:Orientation", "Rotate 180"),            # a word, not a number
                     Operation(EDIT, "et:IFD0:Artist", "Me")]))
    assert len(writes) == 1 and writes[0] == ["-IFD0:Orientation=Rotate 180"]
    t = exiftool.read_tags(r.output)
    assert t["EXIF:IFD0:Orientation"] == "Rotate 180" and t["EXIF:IFD0:Artist"] == "Me"


def test_jpeg_segment_limit_is_respected():
    blob = T.TiffBlob.new(J.SIG_EXIF)
    blob.max_size = J.MAX_SEGMENT - len(J.SIG_EXIF)
    assert T.write_tag(blob, "IFD0", 0x013B, "ok", 2, 0)
    with pytest.raises(M.UnsupportedOperation):
        T.write_tag(blob, "ExifIFD", 0x9286, "x" * 70000, 7, 0)
    assert len(blob.render()) < 400                       # the refused value left nothing behind


def test_value_encoding():
    enc = T.encode_value
    assert enc("ExifIFD", 0x829A, 5, 1, "1/250", "<") == (1, struct.pack("<II", 1, 250))
    assert enc("ExifIFD", 0x920A, 5, 1, "50.0 mm", ">") == (1, struct.pack(">II", 50, 1))
    assert enc("ExifIFD", 0x9204, 10, 1, "-0.33", "<")[1] == struct.pack("<ii", -33, 100)
    assert enc("IFD0", 0x0112, 3, 1, "6", "<") == (1, b"\x06\x00") and enc("IFD0", 0x0112, 3, 1, "Rotate 90 CW", "<") is None
    assert enc("GPS", 0, 1, 4, "2.3.0.0", "<") == (4, bytes([2, 3, 0, 0]))
    assert enc("GPS", 7, 5, 3, "12:34:56", "<") == (3, struct.pack("<6I", 12, 1, 34, 1, 56, 1))
    assert enc("GPS", 2, 5, 3, "95.0", "<") is None and enc("GPS", 4, 5, 3, "181", "<") is None
    assert T.parse_coordinate("52 deg 31' 12.00\" N", "NS") == (T.Fraction(52) + T.Fraction(31, 60) + T.Fraction(12, 3600), "N")
    assert T.parse_coordinate("-13.5", "EW")[1] == "W" and T.parse_coordinate("13,24.3E", "EW")[1] == "E"
    assert enc("ExifIFD", 0x9286, 7, 0, "plain", "<")[1] == b"ASCII\x00\x00\x00plain"
    assert enc("ExifIFD", 0x9286, 7, 0, "ü", ">")[1] == b"UNICODE\x00\x00\xfc"
    assert B.native_exif_addable("GPS:GPSLatitude") and not B.native_exif_addable("IPTC:City")


# ------------------------------------------------------------------------------ HEIF / AVIF items
def avif(path: Path, lib, with_metadata: bool) -> Path:
    from PIL import Image, features
    if not features.check("avif"):
        pytest.skip("this Pillow build cannot write AVIF")
    if with_metadata:
        F2.make_avif(path, lib["jpeg"])
    else:
        Image.new("RGB", (64, 48), (30, 90, 160)).save(path, "AVIF")
    return path


def test_heif_items_are_created_natively(lib, writes, tmp_path):
    src = avif(tmp_path / "bare.avif", lib, False)
    assert not HeifItems(Mp4File(str(src))).metadata_items()
    pixels = hashing.pixel_fingerprint(str(src))
    r = ok(run(src, [Operation(ADD, value="AVIF title", name="dc:title", backend="xmp"),
                     add("IFD0:Artist", "Jane Doe"), add("GPS:GPSLatitude", "35.6762")]))
    assert writes == [] and any("Created XMP item" in n for n in r.notes) and any("Created EXIF item" in n for n in r.notes)
    t = exiftool.read_tags(r.output)
    assert t["XMP:XMP-dc:Title"] == "AVIF title" and t["EXIF:IFD0:Artist"] == "Jane Doe"
    assert t["EXIF:GPS:GPSLatitude"].startswith("35 deg 40' 34.32") and "ExifTool:Warning" not in t
    items = HeifItems(Mp4File(r.output))
    assert sorted(i.type for i in items.metadata_items()) == ["Exif", "mime"]
    assert all(i.describes == [items.primary] for i in items.metadata_items())
    assert hashing.pixel_fingerprint(r.output) == pixels
    clean = ok(run(r.output, [Operation(REMOVE, f.id) for f in engine.inspect_file(r.output).fields
                              if f.removable and f.backend in ("xmp", "exiftool") and f.group in ("XMP", "EXIF")],
                   suffix="_none"))
    assert not HeifItems(Mp4File(clean.output)).metadata_items() and hashing.pixel_fingerprint(clean.output) == pixels


def test_heif_exif_growth_and_split_items(lib, writes, tmp_path):
    src = avif(tmp_path / "photo.avif", lib, True)
    pixels = hashing.pixel_fingerprint(str(src))
    r = ok(run(src, [Operation(EDIT, "et:IFD0:Artist", "A considerably longer artist name than the one stored before"),
                     add("ExifIFD:LensMake", "TestLens Co"), Operation(EDIT, "et:GPS:GPSLatitude", "-10.5")]))
    assert writes == [] and any("rewritten as one block" in n for n in r.notes)
    t = exiftool.read_tags(r.output)
    assert t["EXIF:IFD0:Artist"].startswith("A considerably") and t["EXIF:ExifIFD:LensMake"] == "TestLens Co"
    assert t["EXIF:GPS:GPSLatitudeRef"] == "South" and t["EXIF:IFD0:Model"] == "TC-1000"
    assert hashing.pixel_fingerprint(r.output) == pixels
    # the same packet split over two extents (as some writers store it) is read and rewritten as one
    mp4 = Mp4File(str(src))
    items = HeifItems(mp4)
    xmp = next(i for i in items.metadata_items() if i.is_xmp)
    iloc = items.meta.find(b"iloc")
    e = next(x for x in items._iloc_entries(iloc.raw) if x["id"] == xmp.id)
    if not (e["osz"] and e["lsz"]) or len(e["ext"]) != 1:
        pytest.skip("item location layout of this encoder cannot express two extents here")
    ver, idw, osz, lsz, bsz, isz = items._iloc_layout(iloc.raw)
    off, ln = e["ext"][0]["off"], e["ext"][0]["len"]
    first = ln // 3
    head = iloc.raw[e["start"]:e["base_pos"] + bsz]
    two = head + (2).to_bytes(2, "big") + bytes(isz) + off.to_bytes(osz, "big") + first.to_bytes(lsz, "big") \
        + bytes(isz) + (off + first).to_bytes(osz, "big") + (ln - first).to_bytes(lsz, "big")
    iloc.raw = iloc.raw[:e["start"]] + two + iloc.raw[e["end"]:]
    split = tmp_path / "split.avif"
    mp4.write(str(split))
    assert len(next(i for i in HeifItems(Mp4File(str(split))).metadata_items() if i.is_xmp).extents) == 2
    assert "xmp:xmp:CreatorTool" in engine.inspect_file(str(split)).field_map()
    r2 = ok(run(split, [Operation(EDIT, "xmp:xmp:CreatorTool", "Tool"),
                        Operation(ADD, value="y" * 5000, name="dc:description", backend="xmp")]))
    assert writes == []
    out = next(i for i in HeifItems(Mp4File(r2.output)).metadata_items() if i.is_xmp)
    assert len(out.extents) == 1
    t = exiftool.read_tags(r2.output)
    assert t["XMP:XMP-xmp:CreatorTool"] == "Tool" and t["XMP:XMP-dc:Description"] == "y" * 5000
    assert hashing.pixel_fingerprint(r2.output) == pixels


# ------------------------------------------------------------------------------ IPTC
def test_iptc_is_edited_natively_in_jpeg(work, writes):
    src = work("jpeg")
    pixels = hashing.pixel_fingerprint(str(src))
    r = ok(run(src, [Operation(EDIT, "et:IPTC:By-line", "Zoë Roe"), Operation(REMOVE, "et:IPTC:City"),
                     add("IPTC:Keywords", "alpha, beta, gamma"), add("IPTC:Caption-Abstract", "A caption"),
                     add("IPTC:DateCreated", "2024:01:02"), add("IPTC:TimeCreated", "10:11:12+01:00"),
                     add("IPTC:CopyrightNotice", "(c) Me")]))
    assert writes == [] and any("IPTC datasets edited natively" in n for n in r.notes)
    t = exiftool.read_tags(r.output)
    assert t["IPTC:By-line"] == "Zoë Roe" and "IPTC:City" not in t and t["IPTC:Keywords"] == "alpha, beta, gamma"
    assert t["IPTC:Caption-Abstract"] == "A caption" and t["IPTC:DateCreated"] == "2024:01:02"
    assert t["IPTC:TimeCreated"] == "10:11:12+01:00" and t["IPTC:CopyrightNotice"] == "(c) Me"
    assert t["EXIF:IFD0:Artist"] == "Jane Doe" and "ExifTool:Warning" not in t
    assert hashing.pixel_fingerprint(r.output) == pixels
    from app.containers import iptc as IP
    seg = next(s for s in J.JpegFile(r.output).segments if s.label == "Photoshop")
    block = next(x for x in IP.parse_resources(seg.payload[len(IP.PS_SIG):]) if x.id == IP.RES_IPTC)
    keys = [(a, b) for a, b, _v in IP.parse_iim(block.data)]
    at = keys.index((2, 25))
    assert keys[at:at + 3] == [(2, 25)] * 3 and keys.count((2, 25)) == 3      # one dataset per keyword, together
    assert (2, 90) not in keys and keys.count((2, 80)) == 1
    # text that the block's legacy encoding cannot hold is the one thing left to ExifTool
    r2 = run(src, [Operation(EDIT, "et:IPTC:By-line", "東京")], suffix="_jp")
    assert len(writes) == 1 and r2.status in (M.S_SUCCESS, M.S_PARTIAL)


@pytest.mark.parametrize("key", ["jpeg_plain", "psd", "tiff"])
def test_iptc_block_is_created_and_removed_natively(work, lib, writes, tmp_path, key):
    src = F2.make_psd(tmp_path / "art.psd", lib["jpeg"]) if key == "psd" else work(key)
    pixels = hashing.pixel_fingerprint(str(src))
    assert not any(f.group == "IPTC" for f in engine.inspect_file(str(src)).fields)
    r = ok(run(src, [add("IPTC:By-line", "Zoë 東京"), add("IPTC:City", "Köln"),
                     add("IPTC:Keywords", "one, two")]))
    assert writes == []
    t = exiftool.read_tags(r.output)
    assert t["IPTC:By-line"] == "Zoë 東京" and t["IPTC:City"] == "Köln" and t["IPTC:Keywords"] == "one, two"
    assert t["IPTC:CodedCharacterSet"] == "UTF8" and "ExifTool:Warning" not in t
    assert hashing.pixel_fingerprint(r.output) == pixels
    edit = ok(run(r.output, [Operation(EDIT, "et:IPTC:City", "Bonn"), Operation(REMOVE, "et:IPTC:Keywords")], suffix="_e"))
    t = exiftool.read_tags(edit.output)
    assert t["IPTC:City"] == "Bonn" and "IPTC:Keywords" not in t and t["IPTC:By-line"] == "Zoë 東京"
    insp = engine.inspect_file(edit.output)
    gone = ok(run(edit.output, [Operation(REMOVE, f.id) for f in insp.fields if f.group == "IPTC"], suffix="_none"))
    assert writes == [] and not any(k.startswith("IPTC:") for k in exiftool.read_tags(gone.output))
    assert hashing.pixel_fingerprint(gone.output) == pixels
    data = Path(gone.output).read_bytes()
    assert "Köln".encode() not in data and b"Bonn" not in data


def test_iim_round_trip():
    from app.containers import iptc as IP
    items = [(1, 90, IP.UTF8_MARK), (2, 0, b"\x00\x04"), (2, 25, b"a"), (2, 25, b"b"), (2, 120, b"x" * 40000)]
    blob = IP.build_iim(items)
    assert IP.parse_iim(blob) == items and IP.parse_iim(blob + bytes(3)) == items
    with pytest.raises(M.MalformedFile):
        IP.parse_iim(b"\x1c\x02\x19\x00\x09ab")
    res = [IP.PsResource(b"8BIM", 0x0404, b"\x00\x00", blob[:11]), IP.PsResource(b"8BIM", 0x0425, b"\x00\x00", bytes(16))]
    assert IP.parse_resources(IP.build_resources(res)) == res
    block = IP.IptcBlock.parse(None)
    assert block.set((2, 80), "Zoë") and block.utf8 and not block.set((2, 55), "yesterday") and not block.set((2, 0), "4")
    assert block.set((2, 55), "2024-01-02") and (2, 55, b"20240102") in block.items
    legacy = IP.IptcBlock.parse(IP.build_iim([(2, 0, b"\x00\x04"), (2, 80, b"Jane")]))
    assert legacy.set((2, 80), "Zoë") and (2, 80, "Zoë".encode("cp1252")) in legacy.items
    assert not legacy.set((2, 80), "東京") and not legacy.is_empty() and legacy.remove((2, 80)) and legacy.is_empty()
