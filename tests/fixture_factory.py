"""Synthetic, legally redistributable test media.

Everything is generated locally with FFmpeg, Pillow, ExifTool and MetaForge's own container
writer. The "After Effects-like" and "Premiere-like" files reproduce the *structure* of
Adobe exports (MainConcept handler names, Adobe XMP uuid box with creatorAtom project link,
history, document IDs). They are NOT genuine Adobe exports.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.containers import isobmff as iso
from app.inspectors import exiftool
from app.utilities import tools

PRIVATE_PATH = r"C:\Users\JaneDoe\Documents\ClientWork\Secret Project\promo_final_v3.aep"
DOC_ID = "xmp.did:7c4b0f0e-9d2a-4a4b-8f1e-3b2a1c0d9e8f"
INST_ID = "xmp.iid:1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
ORIG_ID = "xmp.did:aa11bb22-cc33-4d44-9e55-ff6677889900"
AE_TOOL = "Adobe After Effects 2026 (Windows)"
AE_TOOLKIT = "Adobe XMP Core 9.1-c002 79.f354efc70, 2023/11/09-12:05:53        "

AE_XMP = f"""<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="{AE_TOOLKIT}">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
    xmlns:stDim="http://ns.adobe.com/xap/1.0/sType/Dimensions#"
    xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/"
    xmlns:stEvt="http://ns.adobe.com/xap/1.0/sType/ResourceEvent#"
    xmlns:stRef="http://ns.adobe.com/xap/1.0/sType/ResourceRef#"
    xmlns:creatorAtom="http://ns.adobe.com/creatorAtom/1.0/"
    xmlns:dc="http://purl.org/dc/elements/1.1/"
   xmp:CreateDate="2026-01-15T10:22:31+01:00"
   xmp:ModifyDate="2026-01-15T10:22:35+01:00"
   xmp:MetadataDate="2026-01-15T10:22:35+01:00"
   xmp:CreatorTool="{AE_TOOL}"
   xmpDM:videoFrameRate="30.000000"
   xmpDM:videoFieldOrder="Progressive"
   xmpDM:videoPixelAspectRatio="1/1"
   xmpDM:audioSampleRate="48000"
   xmpDM:audioSampleType="16Int"
   xmpDM:audioChannelType="Stereo"
   xmpDM:startTimeScale="30"
   xmpDM:startTimeSampleSize="1"
   xmpMM:InstanceID="{INST_ID}"
   xmpMM:DocumentID="{DOC_ID}"
   xmpMM:OriginalDocumentID="{ORIG_ID}"
   dc:format="H.264">
   <xmpDM:duration
    xmpDM:value="30"
    xmpDM:scale="1/30"/>
   <xmpDM:videoFrameSize
    stDim:w="320"
    stDim:h="240"
    stDim:unit="pixel"/>
   <xmpDM:startTimecode
    xmpDM:timeFormat="30Timecode"
    xmpDM:timeValue="00:00:00:00"/>
   <xmpMM:History>
    <rdf:Seq>
     <rdf:li
      stEvt:action="created"
      stEvt:instanceID="xmp.iid:00000000-1111-4222-8333-444444444444"
      stEvt:when="2026-01-15T10:22:31+01:00"
      stEvt:softwareAgent="{AE_TOOL}"/>
     <rdf:li
      stEvt:action="saved"
      stEvt:instanceID="{INST_ID}"
      stEvt:when="2026-01-15T10:22:35+01:00"
      stEvt:softwareAgent="{AE_TOOL}"
      stEvt:changed="/"/>
     <rdf:li
      stEvt:action="saved"
      stEvt:instanceID="xmp.iid:99999999-8888-4777-8666-555555555555"
      stEvt:when="2026-01-15T10:22:36+01:00"
      stEvt:softwareAgent="{AE_TOOL}"
      stEvt:changed="/metadata"/>
    </rdf:Seq>
   </xmpMM:History>
   <xmpMM:DerivedFrom
    stRef:instanceID="xmp.iid:00000000-1111-4222-8333-444444444444"
    stRef:documentID="xmp.did:00000000-1111-4222-8333-444444444444"
    stRef:originalDocumentID="{ORIG_ID}"/>
   <creatorAtom:windowsAtom rdf:parseType="Resource">
    <creatorAtom:extension>.aep</creatorAtom:extension>
    <creatorAtom:invocationFlags>/L</creatorAtom:invocationFlags>
   </creatorAtom:windowsAtom>
   <creatorAtom:macAtom rdf:parseType="Resource">
    <creatorAtom:applicationCode>1180193859</creatorAtom:applicationCode>
    <creatorAtom:invocationAppleEvent>1097101166</creatorAtom:invocationAppleEvent>
   </creatorAtom:macAtom>
   <creatorAtom:aeProjectLink rdf:parseType="Resource">
    <creatorAtom:renderTimeStamp>0</creatorAtom:renderTimeStamp>
    <creatorAtom:compositionID>1</creatorAtom:compositionID>
    <creatorAtom:renderQueueItemID>12</creatorAtom:renderQueueItemID>
    <creatorAtom:renderOutputModuleIndex>0</creatorAtom:renderOutputModuleIndex>
    <creatorAtom:fullPath>{PRIVATE_PATH}</creatorAtom:fullPath>
   </creatorAtom:aeProjectLink>
   <dc:title>
    <rdf:Alt>
     <rdf:li xml:lang="x-default">Promo &amp; Teaser</rdf:li>
    </rdf:Alt>
   </dc:title>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
{(' ' * 100 + chr(10)) * 20}<?xpacket end="w"?>"""

PREMIERE_XMP = AE_XMP.replace(AE_TOOL, "Adobe Premiere Pro 2026.0 (Windows)").replace(
    "<creatorAtom:extension>.aep</creatorAtom:extension>",
    "<creatorAtom:extension>.prproj</creatorAtom:extension>\n"
    r"    <creatorAtom:uncProjectPath>\\?\C:\Users\JaneDoe\Documents\Adobe\Premiere Pro\26.0\Edit.prproj</creatorAtom:uncProjectPath>")


_FIXTURE_FFMPEG: list[str] = []


def fixture_ffmpeg() -> str:
    """FFmpeg used to *generate* test media. The application under test may use a different build.

    Fixtures need encoders (libx264 for the bitstream tests) that an LGPL build does not ship, so the
    generator looks for a build that has them.
    """
    import os
    import shutil
    if _FIXTURE_FFMPEG:
        return _FIXTURE_FFMPEG[0]
    cands = [os.environ.get("METAFORGE_FIXTURE_FFMPEG"), tools.find_tool("ffmpeg")]
    cands += [str(d / "ffmpeg.exe") for d in tools.ffmpeg_dirs()] + [shutil.which("ffmpeg")]
    chosen = None
    for c in cands:
        if not c or not Path(c).is_file():
            continue
        out = subprocess.run([c, "-hide_banner", "-encoders"], capture_output=True).stdout
        if b"libx264" in out:
            chosen = c
            break
    _FIXTURE_FFMPEG.append(chosen or tools.require_tool("ffmpeg"))
    return _FIXTURE_FFMPEG[0]


def _ffmpeg(args: list[str]) -> None:
    exe = fixture_ffmpeg()
    res = subprocess.run([exe, "-v", "error", "-nostdin", "-y", *args], capture_output=True)
    if res.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + res.stderr.decode("utf-8", "replace"))


def make_video(path: Path, extra: list[str] | None = None, audio: bool = True, seconds: float = 1.0,
               bitexact: bool = False) -> Path:
    args = ["-f", "lavfi", "-i", f"testsrc=size=320x240:rate=30:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}"]
    args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"]
    if audio:
        args += ["-c:a", "aac", "-ac", "2", "-shortest"]
    if bitexact:
        args += ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact"]
    args += (extra or []) + [str(path)]
    _ffmpeg(args)
    return path


def make_adobe_like(path: Path, tmp: Path, xmp: str = AE_XMP, faststart: bool = False) -> Path:
    """MP4 with MainConcept handler names and an Adobe-style XMP uuid box."""
    base = make_video(tmp / f"_base_{path.stem}.mp4", bitexact=True,
                      extra=["-movflags", "+faststart"] if faststart else [])
    mp4 = iso.Mp4File(str(base))
    for trak in mp4.moov.find_all(b"trak"):
        hdlr = trak.find(b"mdia", b"hdlr")
        info = iso.hdlr_info(hdlr)
        iso.set_hdlr_name(hdlr, "Mainconcept Video Media Handler" if info["subtype"] == "vide"
                          else "Mainconcept MP4 Sound Media Handler")
    for name in (b"mvhd",):
        box = mp4.moov.find(name)
        iso.set_time(box, 0, iso.iso_to_qt_time("2026-01-15T09:22:31Z"))
        iso.set_time(box, 1, iso.iso_to_qt_time("2026-01-15T09:22:35Z"))
    mp4.add_top(iso.make_box(b"uuid", xmp.encode("utf-8"), uuid=iso.XMP_UUID))
    mp4.write(str(path))
    base.unlink()
    return path


def make_jpeg(path: Path, exif: bool = True, icc: bool = True, orientation: int = 6) -> Path:
    from PIL import Image, ImageCms, ImageDraw
    im = Image.new("RGB", (160, 120), (30, 90, 160))
    d = ImageDraw.Draw(im)
    d.rectangle((20, 20, 90, 80), fill=(240, 200, 40))
    d.ellipse((80, 40, 150, 110), fill=(200, 30, 60))
    kw = {}
    if icc:
        kw["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    im.save(path, "JPEG", quality=88, **kw)
    if exif:
        ok, msg = exiftool.write_tags(str(path), [
            "-IFD0:Make=TestCam", "-IFD0:Model=TC-1000", "-IFD0:Artist=Jane Doe", "-IFD0:Software=TestEditor 4.2",
            f"-IFD0:Orientation#={orientation}", "-IFD0:Copyright=(c) Jane Doe",
            "-ExifIFD:DateTimeOriginal=2025:07:04 14:30:00", "-ExifIFD:OffsetTimeOriginal=+02:00",
            "-ExifIFD:SerialNumber=SN-0012345678", "-ExifIFD:LensModel=TestLens 35mm",
            "-GPS:GPSLatitude=52.520008", "-GPS:GPSLatitudeRef=N", "-GPS:GPSLongitude=13.404954",
            "-GPS:GPSLongitudeRef=E", "-GPS:GPSAltitude=34", "-GPS:GPSAltitudeRef=0",
            "-XMP-dc:Creator=Jane Doe", "-XMP-dc:Title=Holiday picture", "-XMP-photoshop:City=Berlin",
            "-XMP-xmp:CreatorTool=TestEditor 4.2", "-IPTC:By-line=Jane Doe", "-IPTC:City=Berlin",
            "-Comment=shot on holiday"])
        if not ok:
            raise RuntimeError("exiftool fixture write failed: " + msg)
    return path


def make_png(path: Path) -> Path:
    from PIL import Image, PngImagePlugin
    im = Image.new("RGBA", (64, 48), (0, 0, 0, 0))
    for x in range(64):
        for y in range(48):
            im.putpixel((x, y), (x * 4 % 256, y * 5 % 256, 128, (x * 4) % 256))
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "TestPaint 2.0")
    info.add_text("Author", "Jane Doe")
    info.add_text("Comment", r"exported from C:\Users\JaneDoe\Pictures\draft.psd", zip=True)
    info.add_itxt("XML:com.adobe.xmp", AE_XMP.replace(AE_TOOL, "TestPaint 2.0"))
    im.save(path, "PNG", pnginfo=info)
    from app.containers import png as P
    import struct
    pf = P.PngFile(str(path))
    pf.chunks.insert(1, P.Chunk(b"gAMA", struct.pack(">I", 45455), -1))
    pf.write(str(path))
    return path


def make_webp(path: Path, animated: bool = True) -> Path:
    from PIL import Image
    frames = [Image.new("RGBA", (48, 48), (c, 255 - c, 80, 200)) for c in (0, 80, 160, 240)]
    xmp = AE_XMP.replace(AE_TOOL, "TestPaint 2.0").encode("utf-8")
    if animated:
        frames[0].save(path, "WEBP", save_all=True, append_images=frames[1:], duration=[100, 200, 100, 300],
                       loop=3, lossless=True, xmp=xmp)
    else:
        frames[0].save(path, "WEBP", lossless=True, xmp=xmp)
    return path


def make_gif(path: Path) -> Path:
    from PIL import Image
    frames = [Image.new("RGB", (32, 32), c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
    frames[0].save(path, "GIF", save_all=True, append_images=frames[1:], duration=120, loop=0,
                   comment=b"made by Jane Doe")
    return path


def make_tiff(path: Path) -> Path:
    from PIL import Image
    Image.new("RGB", (40, 30), (10, 200, 90)).save(path, "TIFF")
    exiftool.write_tags(str(path), ["-IFD0:Artist=Jane Doe", "-IFD0:Software=TestEditor 4.2",
                                    "-XMP-dc:Creator=Jane Doe", "-GPS:GPSLatitude=48.8566", "-GPS:GPSLatitudeRef=N"])
    return path
