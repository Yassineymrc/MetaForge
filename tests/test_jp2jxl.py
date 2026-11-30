"""Native JPEG 2000 and JPEG XL engines: metadata boxes are edited without ExifTool writing anything."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from app.containers import boxfile as BF
from app.containers.boxfile import BoxFile
from app.core import engine
from app.core import models as M
from app.core.models import ADD, EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.formats import registry
from app.formats.jp2jxl import Jp2Adapter, JxlAdapter
from app.inspectors import exiftool
from app.utilities import tools
from tests import fixture_factory as F
from tests.conftest import needs_tools

pytestmark = needs_tools
TAGS = ["-m", "-EXIF:Artist=Jane Doe", "-EXIF:Make=TestCam", "-GPS:GPSLatitude=52.5", "-GPS:GPSLatitudeRef=N",
        "-EXIF:DateTimeOriginal=2025:01:02 03:04:05", "-XMP-dc:Title=Secret"]


def run(path, ops, **kw) -> M.ProcessReport:
    return engine.process_file(str(path), ops, OutputOptions(**kw))


def ok(r: M.ProcessReport) -> M.ProcessReport:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED, M.V_WARNING)])
    return r


def add(name: str, value: str, backend: str = "exiftool") -> Operation:
    return Operation(ADD, value=value, name=name, backend=backend)


def fid(insp, name: str) -> str:
    return next(f.id for f in insp.fields if f.name == name)


def cleanable(insp) -> list[Operation]:
    return [Operation(REMOVE, f.id) for f in insp.fields
            if f.removable and not f.protected and not f.stream_level and not f.rendering_critical]


def tags(path) -> dict:
    return exiftool.read_tags(str(path))


def boxes(path) -> list[bytes]:
    return [b.type for b in BoxFile(str(path)).boxes]


def stream(path, types) -> bytes:
    bf = BoxFile(str(path))
    return b"".join(bf.payload(b) for b in bf.boxes if b.type in types)


def et(path, args) -> None:
    good, text = exiftool.write_tags(str(path), args)
    assert good, text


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


@pytest.fixture()
def jp2(tmp_path) -> Path:
    p = tmp_path / "pic.jp2"
    Image.radial_gradient("L").resize((64, 48)).convert("RGB").save(p)
    et(p, TAGS + ["-IPTC:City=Berlin", "-IPTC:Keywords=one"])
    return p


@pytest.fixture(scope="module")
def jxl_stream(tmp_path_factory) -> Path:
    exe = tools.find_tool("ffmpeg")
    if not exe:
        pytest.skip("FFmpeg not available")
    encoders = subprocess.run([exe, "-v", "error", "-encoders"], capture_output=True, text=True).stdout
    if "libjxl" not in encoders:
        pytest.skip("this FFmpeg build has no JPEG XL encoder")
    p = tmp_path_factory.mktemp("jxl") / "bare.jxl"
    subprocess.run([exe, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=1:duration=1",
                    "-frames:v", "1", "-c:v", "libjxl", str(p)], check=True)
    assert p.read_bytes()[:2] == BF.JXL_CODESTREAM
    return p


@pytest.fixture()
def jxl(tmp_path, jxl_stream) -> Path:
    p = tmp_path / "pic.jxl"
    p.write_bytes(jxl_stream.read_bytes())
    et(p, TAGS)
    return p


# ---------------------------------------------------------------------------------------------- JPEG 2000
def test_registry_routes_to_native_adapters(jp2, jxl, jxl_stream, tmp_path):
    assert isinstance(registry.adapter_for(str(jp2)), Jp2Adapter)
    assert isinstance(registry.adapter_for(str(jxl)), JxlAdapter)
    assert isinstance(registry.adapter_for(str(jxl_stream)), JxlAdapter)
    raw = tmp_path / "raw.j2k"
    Image.new("RGB", (16, 16), 7).save(raw)
    assert isinstance(registry.adapter_for(str(raw)), Jp2Adapter)
    disguised = tmp_path / "holiday.png"
    disguised.write_bytes(jp2.read_bytes())
    adapter, real, mismatch = registry.resolve(str(disguised))
    assert isinstance(adapter, Jp2Adapter) and real == ".jp2" and mismatch


def test_jp2_clean_is_native_and_keeps_codestream(jp2, writes):
    insp = engine.inspect_file(str(jp2))
    names = {f.name for f in insp.fields}
    assert {"IFD0:Artist", "GPS:GPSLatitude", "IPTC:City", "dc:title[1]"} <= names
    before = stream(jp2, {b"jp2h", b"jp2c"})
    r = ok(run(jp2, cleanable(insp)))
    assert writes == [], "ExifTool must not write anything"
    after = tags(r.output)
    assert not [k for k in after if k.split(":")[0] in ("XMP", "IPTC")]
    assert not [k for k in after if k.endswith((":Artist", ":Make", ":GPSLatitude", ":DateTimeOriginal"))]
    assert stream(r.output, {b"jp2h", b"jp2c"}) == before
    assert Image.open(r.output).tobytes() == Image.open(jp2).tobytes()
    assert BoxFile(r.output).find(b"uuid", BF.UUID_XMP) is None
    assert BoxFile(r.output).find(b"uuid", BF.UUID_IPTC) is None


def test_jp2_edit_and_add_native(jp2, writes):
    insp = engine.inspect_file(str(jp2))
    r = ok(run(jp2, [Operation(EDIT, fid(insp, "IFD0:Artist"), "John Roe with a considerably longer name"),
                     add("IFD0:Copyright", "(c) nobody"), add("IPTC:Sub-location", "Mitte"),
                     Operation(EDIT, fid(insp, "IPTC:City"), "Hamburg"),
                     Operation(EDIT, "xmp:dc:title[1]", "Public"), add("xmp:CreatorTool", "tool", "xmp")]))
    assert writes == []
    t = tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "John Roe with a considerably longer name"
    assert t["EXIF:IFD0:Copyright"] == "(c) nobody" and t["EXIF:IFD0:Make"] == "TestCam"
    assert t["IPTC:City"] == "Hamburg" and t["IPTC:Sub-location"] == "Mitte" and t["IPTC:Keywords"] == "one"
    assert t["XMP:XMP-dc:Title"] == "Public" and t["XMP:XMP-xmp:CreatorTool"] == "tool"
    assert t["EXIF:GPS:GPSLatitude"].startswith("52 deg 30'")
    assert stream(r.output, {b"jp2c"}) == stream(jp2, {b"jp2c"})


def test_jp2_metadata_created_from_nothing(tmp_path, writes):
    p = tmp_path / "plain.jp2"
    Image.new("L", (32, 32), 128).save(p)
    r = run(p, [add("IFD0:Artist", "Jane"), add("dc:title", "T", "xmp"), add("IPTC:City", "Berlin")])
    assert r.status == M.S_SUCCESS, (r.errors, [c for c in r.checks if c["ok"] is False])
    assert writes == []
    t = tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "Jane" and t["XMP:XMP-dc:Title"] == "T" and t["IPTC:City"] == "Berlin"
    # metadata boxes sit in front of the codestream, which is the last box and unchanged
    assert boxes(r.output)[-1] == b"jp2c" and boxes(r.output).count(b"uuid") == 3
    out = subprocess.run([tools.find_tool("exiftool"), "-validate", "-warning", "-error", "-a", r.output],
                         capture_output=True, text=True).stdout
    assert "Validate" in out and "OK" in out, out


def test_jp2_unknown_boxes_are_listed_and_removable(jp2, tmp_path):
    bf = BoxFile(str(jp2))
    bf.add(b"xml ", b"<note>client: ACME, internal draft</note>", before=(b"jp2c",))
    bf.add(b"uuid", b"vendor private data", bytes(range(16)))
    bf.add(b"jumb", b"\x00\x00\x00\x15jumdc2pa\x00\x11\x00\x10\x80\x00\x00\xaa\x00\x38\x9b\x71\x03c2pa\x00")
    p = tmp_path / "boxes.jp2"
    bf.write(str(p))
    insp = engine.inspect_file(str(p))
    blocks = {f.id: f for f in insp.fields if f.id.startswith("jbox:")}
    assert set(blocks) == {"jbox:xml#0", f"jbox:uuid-{bytes(range(16)).hex()}#0", "jbox:jumb#0"}
    assert "ACME" in blocks["jbox:xml#0"].value and insp.provenance
    r = ok(run(p, [Operation(REMOVE, i) for i in blocks]))
    assert not [f for f in engine.inspect_file(r.output).fields if f.id.startswith("jbox:")]
    left = boxes(r.output)
    assert b"xml " not in left and b"jumb" not in left
    assert tags(r.output)["EXIF:IFD0:Artist"] == "Jane Doe"            # unrelated metadata untouched
    assert stream(r.output, {b"jp2c"}) == stream(jp2, {b"jp2c"})


def test_jp2_codestream_comment_in_place(jp2):
    insp = engine.inspect_file(str(jp2))
    com = next(f for f in insp.fields if f.id == "j2k:/com[1]")
    assert com.stream_level and "OpenJPEG" in com.value
    # not touched by a general clean ...
    r = ok(run(jp2, cleanable(insp)))
    assert "OpenJPEG" in next(f.value for f in engine.inspect_file(r.output).fields if f.id == "j2k:/com[1]")
    # ... removed or replaced only on explicit request, with the file size and the picture unchanged
    r = ok(run(jp2, [Operation(REMOVE, com.id, explicit=True)]))
    assert Path(r.output).stat().st_size == jp2.stat().st_size
    assert b"OpenJPEG" not in Path(r.output).read_bytes()
    assert Image.open(r.output).tobytes() == Image.open(jp2).tobytes()
    r = ok(run(jp2, [Operation(EDIT, com.id, "MetaForge", explicit=True)]))
    assert next(f.value for f in engine.inspect_file(r.output).fields if f.id == com.id).strip() == "MetaForge"
    r = run(jp2, [Operation(EDIT, com.id, "x" * 500, explicit=True)])
    assert r.status != M.S_SUCCESS


def test_bare_j2k_codestream(tmp_path):
    p = tmp_path / "raw.j2k"
    Image.new("RGB", (32, 32), 5).save(p)
    insp = engine.inspect_file(str(p))
    assert [f.id for f in insp.fields] == ["j2k:/com[1]"]
    r = ok(run(p, [Operation(REMOVE, "j2k:/com[1]", explicit=True)]))
    assert b"OpenJPEG" not in Path(r.output).read_bytes()
    assert Image.open(r.output).tobytes() == Image.open(p).tobytes()


def test_jpx_fragment_table_is_refused(jp2, tmp_path):
    bf = BoxFile(str(jp2))
    bf.add(b"ftbl", b"\x00\x00\x00\x16flst\x00\x01" + bytes(12), before=(b"jp2c",))
    p = tmp_path / "frag.jpx"
    bf.write(str(p))
    insp = engine.inspect_file(str(p))
    assert any("fragments" in w for w in insp.warnings)
    r = run(p, [Operation(REMOVE, "xmp-packet")])
    assert r.status == M.S_FAILED and not r.output


# ----------------------------------------------------------------------------------------------- JPEG XL
def test_jxl_clean_is_native(jxl, jxl_stream, writes):
    insp = engine.inspect_file(str(jxl))
    assert {"IFD0:Artist", "GPS:GPSLatitude", "dc:title[1]"} <= {f.name for f in insp.fields}
    r = ok(run(jxl, cleanable(insp)))
    assert writes == []
    after = tags(r.output)
    assert not [k for k in after if k.startswith("XMP:")]
    assert not [k for k in after if k.endswith((":Artist", ":Make", ":GPSLatitude", ":DateTimeOriginal"))]
    assert b"xml " not in boxes(r.output)
    assert stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()


def test_jxl_edit_and_add_native(jxl, jxl_stream, writes):
    insp = engine.inspect_file(str(jxl))
    r = ok(run(jxl, [Operation(EDIT, fid(insp, "IFD0:Artist"), "John Roe with a considerably longer name"),
                     add("IFD0:Copyright", "(c) nobody"), Operation(EDIT, "xmp:dc:title[1]", "Public")]))
    assert writes == []
    t = tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "John Roe with a considerably longer name"
    assert t["EXIF:IFD0:Copyright"] == "(c) nobody" and t["XMP:XMP-dc:Title"] == "Public"
    assert t["EXIF:IFD0:Make"] == "TestCam" and t["EXIF:GPS:GPSLatitude"].startswith("52 deg 30'")
    assert stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()


def test_bare_jxl_codestream_is_wrapped_for_metadata(jxl_stream, tmp_path, writes):
    p = tmp_path / "bare.jxl"
    p.write_bytes(jxl_stream.read_bytes())
    assert [f for f in engine.inspect_file(str(p)).fields if f.removable] == []
    r = ok(run(p, [add("IFD0:Artist", "Jane"), add("dc:title", "T", "xmp")]))
    assert writes == []
    assert boxes(r.output) == [b"JXL ", b"ftyp", b"jxlc", b"Exif", b"xml "]
    assert stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()
    t = tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "Jane" and t["XMP:XMP-dc:Title"] == "T"
    out = subprocess.run([tools.find_tool("exiftool"), "-validate", "-warning", "-error", "-a", r.output],
                         capture_output=True, text=True).stdout
    assert "OK" in out, out
    # the wrapped file decodes to the same picture as the bare codestream
    exe = tools.find_tool("ffmpeg")

    def frame(path) -> str:
        raw = subprocess.run([exe, "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True, check=True).stdout
        return hashlib.sha256(raw).hexdigest()
    assert frame(r.output) == frame(p)


def test_jxl_partial_codestream_boxes_and_end_of_file_box(jxl_stream, tmp_path):
    """A codestream split into 'jxlp' parts, the last box running "to the end of the file" (size 0)."""
    data = jxl_stream.read_bytes()
    half = len(data) // 2
    import struct
    head = BF.JXL_SIGNATURE + struct.pack(">I4s", 20, b"ftyp") + b"jxl \x00\x00\x00\x00jxl "
    part1 = struct.pack(">I4sI", 12 + half, b"jxlp", 0) + data[:half]
    xml = b"<x:xmpmeta xmlns:x='adobe:ns:meta/'><rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>" \
          b"<rdf:Description rdf:about='' xmlns:dc='http://purl.org/dc/elements/1.1/' dc:format='secret'/>" \
          b"</rdf:RDF></x:xmpmeta>"
    part2 = struct.pack(">I4sI", 0, b"jxlp", 0x80000001) + data[half:]
    p = tmp_path / "parts.jxl"
    p.write_bytes(head + part1 + struct.pack(">I4s", 8 + len(xml), b"xml ") + xml + part2)
    insp = engine.inspect_file(str(p))
    assert any(f.id == "xmp-packet" for f in insp.fields)
    r = ok(run(p, [Operation(REMOVE, "xmp-packet"), add("IFD0:Artist", "Jane")]))
    bf = BoxFile(r.output)
    assert [b.type for b in bf.boxes] == [b"JXL ", b"ftyp", b"jxlp", b"jxlp", b"Exif"]
    # the box that used to run to the end of the file now has an explicit size, its payload is unchanged
    assert not bf.boxes[3].to_end and bf.payload(bf.boxes[3])[4:] == data[half:]
    assert tags(r.output)["EXIF:IFD0:Artist"] == "Jane"


def test_jxl_compressed_metadata_boxes(jxl_stream, tmp_path):
    """Brotli-compressed ('brob') metadata boxes: listed, edited (XMP written back uncompressed) and removable."""
    p = tmp_path / "packed.jxl"
    p.write_bytes(jxl_stream.read_bytes())
    good, text = exiftool.write_tags(str(p), ["-m", "-api", "Compress=1", "-EXIF:Artist=Jane Doe",
                                              "-XMP-dc:Title=Secret"])
    if not good or b"brob" not in boxes(p):
        pytest.skip("this ExifTool cannot write Brotli-compressed boxes")
    insp = engine.inspect_file(str(p))
    assert {"IFD0:Artist", "dc:title[1]"} <= {f.name for f in insp.fields}
    r = ok(run(p, [Operation(EDIT, "xmp:dc:title[1]", "Public")]))
    t = tags(r.output)
    assert t["XMP:XMP-dc:Title"] == "Public" and t["EXIF:IFD0:Artist"] == "Jane Doe"
    assert stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()
    r = ok(run(p, [Operation(EDIT, fid(insp, "IFD0:Artist"), "John")]))
    assert tags(r.output)["EXIF:IFD0:Artist"] == "John"
    r = ok(run(p, cleanable(insp)))
    after = tags(r.output)
    assert not [k for k in after if k.startswith("XMP:") or k.endswith(":Artist")]
    assert stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()


def test_box_file_rejects_damage(jp2, tmp_path):
    data = jp2.read_bytes()
    bad = tmp_path / "cut.jp2"
    bad.write_bytes(data[:-10])
    r = run(bad, [Operation(REMOVE, "xmp-packet")])
    assert r.status == M.S_FAILED and not r.output
    assert bad.read_bytes() == data[:-10]


def test_jxl_compressed_boxes_are_edited_natively_with_brotli(jxl_stream, tmp_path, writes):
    """With the bundled Brotli decoder, EXIF and XMP inside compressed boxes never go through ExifTool."""
    brotli = pytest.importorskip("brotli")
    import struct
    from app.containers import tiffexif as T
    blob = T.TiffBlob.new()
    assert T.write_tag(blob, "IFD0", 0x013B, "Jane Doe", 2, 0) and T.write_tag(blob, "IFD0", 0x010F, "TestCam", 2, 0)
    exif = bytes(4) + blob.render()
    xmp = (b"<x:xmpmeta xmlns:x='adobe:ns:meta/'><rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'>"
           b"<rdf:Description rdf:about='' xmlns:xmp='http://ns.adobe.com/xap/1.0/' xmp:Label='client-secret'/>"
           b"</rdf:RDF></x:xmpmeta>")

    def box(typ: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), typ) + payload
    data = BF.JXL_SIGNATURE + box(b"ftyp", b"jxl \x00\x00\x00\x00jxl ") \
        + box(b"brob", b"Exif" + brotli.compress(exif)) + box(b"brob", b"xml " + brotli.compress(xmp)) \
        + box(b"jxlc", jxl_stream.read_bytes())
    p = tmp_path / "packed_native.jxl"
    p.write_bytes(data)
    insp = engine.inspect_file(str(p))
    assert {"IFD0:Artist", "IFD0:Make", "xmp:Label"} <= {f.name for f in insp.fields}
    r = ok(run(p, [Operation(EDIT, fid(insp, "IFD0:Artist"), "A much longer name than before"),
                   Operation(EDIT, "xmp:xmp:Label", "public")]))
    assert writes == [], "the native Brotli path must not need ExifTool"
    t = tags(r.output)
    assert t["EXIF:IFD0:Artist"] == "A much longer name than before" and t["EXIF:IFD0:Make"] == "TestCam"
    assert t["XMP:XMP-xmp:Label"] == "public"
    assert boxes(r.output) == [b"JXL ", b"ftyp", b"Exif", b"xml ", b"jxlc"]      # stored uncompressed now
    assert stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()
    r = ok(run(p, cleanable(insp)))
    assert writes == []
    out = Path(r.output).read_bytes()
    assert b"brob" not in out and b"xml " not in out and stream(r.output, {b"jxlc"}) == jxl_stream.read_bytes()
    after = tags(r.output)
    assert not [k for k in after if k.startswith("XMP:") or k.endswith((":Artist", ":Make"))]
