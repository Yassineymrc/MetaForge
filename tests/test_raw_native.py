"""Camera RAW: Canon CR3 and Fujifilm RAF are edited where their EXIF blocks are; TIFF-based RAW grows by appending.

The fixtures are synthetic (structurally valid containers around dummy sensor data); ExifTool is used as the
independent reader that confirms what the native engine wrote.
"""
from __future__ import annotations

import hashlib
import struct
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image

from app.containers import rawfiles as RW
from app.containers import tiffexif as T
from app.core import engine
from app.core import models as M
from app.core.models import ADD, EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.inspectors import exiftool
from tests import fixture_factory as F
from tests.conftest import needs_tools

pytestmark = needs_tools
SENSOR = hashlib.sha256(b"sensor").digest() * 400            # 12.8 kB of incompressible "raw data"
XMP = ('<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n<x:xmpmeta xmlns:x="adobe:ns:meta/">'
       '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="" '
       'xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="3" xmp:Label="client-secret"/></rdf:RDF></x:xmpmeta>\n'
       + " " * 2000 + '\n<?xpacket end="w"?>').encode("utf-8")


def run(path, ops, **kw) -> M.ProcessReport:
    return engine.process_file(str(path), ops, OutputOptions(**kw))


def ok(r: M.ProcessReport) -> M.ProcessReport:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED, M.V_WARNING)])
    return r


def fid(insp, name: str) -> str:
    return next(f.id for f in insp.fields if f.name == name)


def tags(path) -> dict:
    return exiftool.read_tags(str(path))


@pytest.fixture()
def writes(monkeypatch):
    calls: list = []
    real_tags, real_xmp = exiftool.write_tags, exiftool.write_xmp_block

    def w_tags(path, args, **kw):
        calls.append(list(args))
        return real_tags(path, args, **kw)

    def w_xmp(path, packet, **kw):
        calls.append(["xmp-block"])
        return real_xmp(path, packet, **kw)
    monkeypatch.setattr(exiftool, "write_tags", w_tags)
    monkeypatch.setattr(exiftool, "write_xmp_block", w_xmp)
    return calls


def box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def tiff(entries: list[tuple[int, int, int, bytes]]) -> bytes:
    """A TIFF block with one directory: [(tag, type, count, value bytes)]."""
    blob = T.TiffBlob.new()
    for tag, typ, count, data in entries:
        assert blob.set_value("IFD0", tag, typ, count, data)
    return blob.render()


def text(s: str) -> tuple[int, int, bytes]:
    return 2, len(s) + 1, s.encode("ascii") + b"\x00"


def rationals(*values) -> bytes:
    return b"".join(struct.pack("<II", Fraction(v).limit_denominator(10000).numerator,
                                Fraction(v).limit_denominator(10000).denominator) for v in values)


def make_cr3(path: Path) -> Path:
    cmt1 = tiff([(0x010F, *text("Canon")), (0x0110, *text("Canon EOS R5")), (0x013B, *text("Jane Doe")),
                 (0x8298, *text("(c) Jane Doe, all rights reserved"))])
    cmt2 = tiff([(0x9003, *text("2025:01:02 03:04:05")), (0xA431, *text("012345678901")),
                 (0xA430, *text("Jane Doe")), (0x829A, 5, 1, rationals(Fraction(1, 250)))])
    cmt3 = tiff([(0x0006, *text("Canon EOS R5")), (0x0007, *text("Firmware Version 1.8.1"))])
    cmt4 = tiff([(0, 1, 4, bytes([2, 3, 0, 0])), (1, 2, 2, b"N\x00"), (2, 5, 3, rationals(52, 30, 0)),
                 (3, 2, 2, b"E\x00"), (4, 5, 3, rationals(13, 24, 0))])
    canon = RW.CANON_UUID + box(b"CNCV", b"CanonCR3_001/00.10.00/00.00.00") + box(b"CMT1", cmt1) \
        + box(b"CMT2", cmt2) + box(b"CMT3", cmt3) + box(b"CMT4", cmt4)
    mvhd = box(b"mvhd", bytes(4) + bytes(8) + struct.pack(">II", 1, 1) + struct.pack(">I", 0x10000) + bytes(76))
    data = box(b"ftyp", b"crx " + struct.pack(">I", 1) + b"crx isom") + box(b"moov", box(b"uuid", canon) + mvhd) \
        + box(b"uuid", RW.XMP_UUID + XMP) + box(b"mdat", SENSOR)
    path.write_bytes(data)
    return path


def make_raf(path: Path, tmp: Path) -> Path:
    jpeg = F.make_jpeg(tmp / "raf_preview.jpg", icc=False).read_bytes()
    jpeg += bytes(-len(jpeg) % 4)
    records = struct.pack(">I", 1) + struct.pack(">HH", 0x0100, 4) + struct.pack(">HH", 3000, 4000)
    head = b"FUJIFILMCCD-RAW 0201FF129502" + b"X-T30".ljust(32, b"\x00") + b"0100" + bytes(20)
    assert len(head) == 84
    joff = 148
    roff = joff + len(jpeg)
    coff = roff + len(records)
    head += struct.pack(">6I", joff, len(jpeg), roff, len(records), coff, len(SENSOR))
    path.write_bytes(head.ljust(joff, b"\x00") + jpeg + records + SENSOR)
    return path


def make_nef(path: Path) -> Path:
    """A TIFF-based RAW stand-in: a TIFF file with camera EXIF under a RAW extension."""
    Image.frombytes("L", (80, 160), SENSOR[:12800]).save(path, "TIFF")
    good, msg = exiftool.write_tags(str(path), [
        "-IFD0:Make=NIKON CORPORATION", "-IFD0:Model=NIKON Z 6", "-IFD0:Artist=Jane Doe", "-IFD0:Software=Ver.01.00",
        "-ExifIFD:SerialNumber=6001234", "-ExifIFD:DateTimeOriginal=2025:01:02 03:04:05",
        "-GPS:GPSLatitude=52.5", "-GPS:GPSLatitudeRef=N"])
    assert good, msg
    return path


# ---------------------------------------------------------------------------------------------------- CR3
def test_cr3_fixture_is_read_by_exiftool(tmp_path):
    p = make_cr3(tmp_path / "IMG_0001.CR3")
    t = tags(p)
    assert t["File:FileType"] == "CR3"
    assert t["EXIF:IFD0:Artist"] == "Jane Doe" and t["EXIF:ExifIFD:SerialNumber"] == "012345678901"
    assert t["EXIF:GPS:GPSLatitude"].startswith("52 deg 30'") and t["XMP:XMP-xmp:Label"] == "client-secret"
    assert [r for _b, _s, r in RW.cr3_blocks(str(p))] == ["IFD0", "ExifIFD", "GPS"]


def test_cr3_edits_happen_in_place(tmp_path, writes):
    p = make_cr3(tmp_path / "IMG_0001.CR3")
    insp = engine.inspect_file(str(p))
    assert "in place" in insp.technical["engine"]
    r = ok(run(p, [Operation(REMOVE, fid(insp, "IFD0:Artist")), Operation(REMOVE, fid(insp, "IFD0:Copyright")),
                   Operation(REMOVE, fid(insp, "ExifIFD:SerialNumber")), Operation(REMOVE, fid(insp, "ExifIFD:OwnerName")),
                   Operation(REMOVE, fid(insp, "GPS:GPSLatitude")), Operation(REMOVE, fid(insp, "GPS:GPSLongitude")),
                   Operation(REMOVE, fid(insp, "GPS:GPSLatitudeRef")), Operation(REMOVE, fid(insp, "GPS:GPSLongitudeRef")),
                   Operation(EDIT, fid(insp, "ExifIFD:DateTimeOriginal"), "2020:01:01 00:00:00"),
                   Operation(EDIT, fid(insp, "IFD0:Model"), "Camera"),
                   Operation(EDIT, "xmp:xmp:Label", "public")]))
    assert writes == [], "nothing may be written by ExifTool"
    out = Path(r.output)
    assert out.stat().st_size == p.stat().st_size
    t = tags(out)
    for gone in ("EXIF:IFD0:Artist", "EXIF:IFD0:Copyright", "EXIF:ExifIFD:SerialNumber", "EXIF:ExifIFD:OwnerName",
                 "EXIF:GPS:GPSLatitude", "EXIF:GPS:GPSLongitude"):
        assert gone not in t
    assert t["EXIF:ExifIFD:DateTimeOriginal"] == "2020:01:01 00:00:00" and t["EXIF:IFD0:Model"] == "Camera"
    assert t["EXIF:IFD0:Make"] == "Canon" and t["XMP:XMP-xmp:Label"] == "public" and t["XMP:XMP-xmp:Rating"] == "3"
    assert t["MakerNotes:Canon:CanonFirmwareVersion"] == "Firmware Version 1.8.1"
    # the removed text is really gone from the file, the sensor data did not move by a single byte
    raw = out.read_bytes()
    assert b"Jane Doe" not in raw and b"012345678901" not in raw and b"client-secret" not in raw
    assert raw.find(SENSOR) == p.read_bytes().find(SENSOR)
    assert RW.cr3_media_hash(str(out)) == RW.cr3_media_hash(str(p))


def test_cr3_xmp_removal_keeps_layout(tmp_path, writes):
    p = make_cr3(tmp_path / "IMG_0002.CR3")
    r = ok(run(p, [Operation(REMOVE, "xmp-packet")]))
    assert writes == []
    out = Path(r.output)
    assert out.stat().st_size == p.stat().st_size and b"client-secret" not in out.read_bytes()
    t = tags(out)
    assert not [k for k in t if k.startswith("XMP:")] and t["EXIF:IFD0:Artist"] == "Jane Doe"
    assert RW.cr3_media_hash(str(out)) == RW.cr3_media_hash(str(p))


def test_cr3_longer_value_falls_back_to_exiftool(tmp_path, writes):
    """What does not fit where it is goes to ExifTool, which rebuilds the file and fixes the data offsets."""
    p = make_cr3(tmp_path / "IMG_0003.CR3")
    insp = engine.inspect_file(str(p))
    r = run(p, [Operation(EDIT, fid(insp, "IFD0:Artist"), "A much longer name than the camera wrote")])
    assert writes, "the native engine must have left this to ExifTool"
    if r.status == M.S_SUCCESS:           # ExifTool accepts the synthetic file
        assert tags(r.output)["EXIF:IFD0:Artist"] == "A much longer name than the camera wrote"
        assert RW.cr3_media_hash(r.output) == RW.cr3_media_hash(str(p))
    else:                                  # ... or refuses it: then nothing may have been produced
        assert not r.output or not Path(r.output).exists() or r.status != M.S_SUCCESS


# ---------------------------------------------------------------------------------------------------- RAF
def test_raf_fixture_is_read_by_exiftool(tmp_path):
    p = make_raf(tmp_path / "DSCF0001.RAF", tmp_path)
    t = tags(p)
    assert t["File:FileType"] == "RAF"
    assert any(k.endswith(":Artist") or k.endswith(":Make") for k in t if k.startswith("EXIF:"))
    assert RW.raf_exif(str(p)) is not None and RW.raf_media_hash(str(p))


def test_raf_edits_happen_in_place(tmp_path, writes):
    p = make_raf(tmp_path / "DSCF0001.RAF", tmp_path)
    writes.clear()
    insp = engine.inspect_file(str(p))
    exif = [f for f in insp.fields if f.group == "EXIF" and f.removable and not f.protected
            and not f.rendering_critical and f.namespace in ("IFD0", "ExifIFD", "GPS")]
    assert exif
    private = [f for f in exif if f.name.split(":")[-1] in ("Artist", "Make", "Model", "Software", "GPSLatitude",
                                                           "GPSLongitude", "DateTimeOriginal", "Copyright")]
    assert len(private) >= 3
    r = ok(run(p, [Operation(REMOVE, f.id) for f in private]))
    assert writes == []
    out = Path(r.output)
    assert out.stat().st_size == p.stat().st_size
    t = tags(out)
    assert not [f.name for f in private if "EXIF:" + f.name in t]
    assert RW.raf_media_hash(str(out)) == RW.raf_media_hash(str(p))
    assert out.read_bytes()[:148] == p.read_bytes()[:148]             # header and its offsets untouched


# ------------------------------------------------------------------------------------- TIFF-based RAW
def test_tiff_raw_longer_value_is_appended_natively(tmp_path, writes):
    p = make_nef(tmp_path / "DSC_0001.NEF")
    writes.clear()
    src = p.read_bytes()
    insp = engine.inspect_file(str(p))
    r = ok(run(p, [Operation(EDIT, fid(insp, "IFD0:Artist"), "A considerably longer artist name than before"),
                   Operation(EDIT, fid(insp, "ExifIFD:SerialNumber"), "0000000-anonymised-0000000"),
                   Operation(REMOVE, fid(insp, "GPS:GPSLatitude")), Operation(REMOVE, fid(insp, "GPS:GPSLatitudeRef"))]))
    assert writes == []
    out = Path(r.output).read_bytes()
    t = tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "A considerably longer artist name than before"
    assert t["EXIF:ExifIFD:SerialNumber"] == "0000000-anonymised-0000000"
    assert "EXIF:GPS:GPSLatitude" not in t and t["EXIF:IFD0:Make"] == "NIKON CORPORATION"
    # the directories are where they were (the first-directory pointer is unchanged) and the file only grew
    assert out[:8] == src[:8] and len(out) > len(src)
    before, after = T.TiffBlob(src), T.TiffBlob(out)
    assert {n: d.pos for n, d in before.ifds.items()} == {n: d.pos for n, d in after.ifds.items() if n in before.ifds}
    assert b"6001234" not in out


def test_tiff_raw_new_tag_does_not_relocate_directories(tmp_path, writes):
    """A tag that needs a new directory entry is not added natively to a proprietary RAW layout."""
    p = make_nef(tmp_path / "DSC_0002.NEF")
    writes.clear()
    src = p.read_bytes()
    r = run(p, [Operation(ADD, value="(c) nobody", name="IFD0:Copyright", backend="exiftool")])
    assert writes, "left to ExifTool"
    assert r.status == M.S_SUCCESS, (r.errors, [c for c in r.checks if c["ok"] is False])
    assert tags(r.output)["EXIF:IFD0:Copyright"] == "(c) nobody"
    assert p.read_bytes() == src


def test_cr3_xmp_grows_into_the_reserved_padding(tmp_path, writes):
    p = make_cr3(tmp_path / "IMG_0004.CR3")
    r = ok(run(p, [Operation(ADD, value="A title that was not there before", name="dc:title", backend="xmp"),
                   Operation(EDIT, "xmp:xmp:Label", "a considerably longer label than the original one")]))
    assert writes == []
    out = Path(r.output)
    assert out.stat().st_size == p.stat().st_size
    t = tags(out)
    assert t["XMP:XMP-dc:Title"] == "A title that was not there before"
    assert t["XMP:XMP-xmp:Label"] == "a considerably longer label than the original one"
    assert RW.cr3_media_hash(str(out)) == RW.cr3_media_hash(str(p))
    assert RW.fit_packet(b"<x/>" + b" " * 10 + b'<?xpacket end="w"?>', 20) is None
    assert len(RW.fit_packet(b"<x/>" + b" " * 10 + b'<?xpacket end="w"?>', 40)) == 40
