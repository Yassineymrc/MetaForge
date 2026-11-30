"""More synthetic fixtures: additional containers and edge cases. Everything is generated locally."""
from __future__ import annotations

import struct
import subprocess
from pathlib import Path

from app.utilities import tools
from tests import fixture_factory as F

SRC = ["-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=2", "-f", "lavfi", "-i",
       "sine=frequency=440:sample_rate=48000:duration=2"]
TAGS = ["-metadata", "title=Private title", "-metadata", "artist=Jane Doe", "-metadata", "comment=secret note"]


def ff(args: list[str]) -> None:
    res = subprocess.run([F.fixture_ffmpeg(), "-v", "error", "-nostdin", "-y", *args], capture_output=True)
    if res.returncode != 0:
        raise RuntimeError("ffmpeg failed: " + res.stderr.decode("utf-8", "replace"))


def make_container(path: Path) -> Path:
    ext = path.suffix.lower()
    if ext in (".mkv", ".avi"):
        ff([*SRC, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac", *TAGS, str(path)])
    elif ext == ".webm":
        ff([*SRC, "-c:v", "libvpx", "-c:a", "libvorbis", *TAGS, str(path)])
    elif ext == ".wmv":
        ff([*SRC, "-c:v", "wmv2", "-c:a", "wmav2", *TAGS, "-metadata", "author=Jane Doe", "-metadata", "WM/Year=2025",
            str(path)])
    elif ext == ".ts":
        ff([*SRC, "-c:v", "mpeg2video", "-c:a", "mp2", "-metadata", "service_name=My Private Channel",
            "-metadata", "service_provider=Jane Doe Productions", str(path)])
    elif ext == ".m2ts":
        ff([*SRC, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-f", "mpegts", "-mpegts_m2ts_mode", "1",
            "-metadata", "service_name=Cam Channel", "-metadata", "service_provider=Jane Doe", str(path)])
    elif ext == ".mxf":
        ff([*SRC, "-c:v", "mpeg2video", "-c:a", "pcm_s16le", "-ar", "48000", "-metadata", "company_name=Jane Doe Studio",
            "-metadata", "product_name=SecretEdit", "-metadata", "product_version=9.9", str(path)])
    elif ext == ".flv":
        ff([*SRC, "-c:v", "flv", "-c:a", "mp3", "-ar", "44100", *TAGS, str(path)])
    elif ext == ".ogg":
        ff([*SRC, "-map", "1:a", "-c:a", "libvorbis", *TAGS, str(path)])
    elif ext == ".ogv":
        ff([*SRC, "-c:v", "libtheora", "-c:a", "libvorbis", *TAGS, str(path)])
    elif ext == ".opus":
        ff([*SRC, "-map", "1:a", "-c:a", "libopus", *TAGS, str(path)])
    elif ext == ".oga":
        ff([*SRC, "-map", "1:a", "-c:a", "flac", *TAGS, "-f", "ogg", str(path)])
    elif ext == ".mpg":
        ff([*SRC, "-c:v", "mpeg2video", "-c:a", "mp2", str(path)])
    else:
        raise ValueError(ext)
    return path


def make_frag(path: Path, flags: str) -> Path:
    ff([*SRC, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "25", "-c:a", "aac",
        "-movflags", flags, "-metadata", "title=Fragmented title", str(path)])
    return path


def make_sub_mp4(path: Path) -> Path:
    srt = path.with_suffix(".srt")
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n\n2\n00:00:01,000 --> 00:00:02,000\nWorld\n", encoding="utf-8")
    ff([*SRC, "-i", str(srt), "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-preset", "ultrafast", "-c:a", "aac", "-c:s", "mov_text", str(path)])
    srt.unlink()
    return path


def make_frag_sub(path: Path, flags: str, subs_first: bool = False) -> Path:
    """Fragmented MP4 with a subtitle track (optionally as the first track of every fragment)."""
    srt = path.with_suffix(".srt")
    srt.write_text("".join(f"{i + 1}\n00:00:0{i},000 --> 00:00:0{i},900\n{word}\n\n"
                           for i, word in enumerate(("Hello", "World", "Again", "Bye"))), encoding="utf-8")
    src = ["-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=4", "-f", "lavfi", "-i",
           "sine=frequency=440:sample_rate=48000:duration=4", "-i", str(srt)]
    maps = ["-map", "2:s", "-map", "0:v", "-map", "1:a"] if subs_first else ["-map", "0:v", "-map", "1:a", "-map", "2:s"]
    ff([*src, *maps, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "25", "-c:a", "aac",
        "-c:s", "mov_text", "-movflags", flags, str(path)])
    srt.unlink()
    return path


def make_keys_mov(path: Path) -> Path:
    ff([*SRC, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-c:a", "aac",
        "-movflags", "use_metadata_tags", "-metadata", "com.example.owner=Jane Doe",
        "-metadata", "com.example.project=Secret Project", "-metadata", "com.example.keep=keep me", str(path)])
    return path


def make_h264(path: Path) -> Path:
    ff(["-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=1", "-c:v", "libx264", "-preset", "ultrafast",
        "-f", "h264", str(path)])
    return path


def make_mpo(path: Path) -> Path:
    from PIL import Image
    a = Image.new("RGB", (96, 64), (200, 40, 40))
    b = Image.new("RGB", (48, 32), (40, 40, 200))
    tmp = path.with_suffix(".mpo")
    a.save(tmp, "MPO", save_all=True, append_images=[b])
    tmp.replace(path)
    return path


def make_simple_webp(path: Path, lossless: bool) -> Path:
    from PIL import Image
    im = Image.new("RGBA" if lossless else "RGB", (40, 30), (10, 200, 90, 128) if lossless else (10, 200, 90))
    im.save(path, "WEBP", lossless=lossless, quality=80)
    return path


def make_psd(path: Path, jpeg_with_exif: Path) -> Path:
    from PIL import Image
    w, h = 16, 12
    exif = Image.open(jpeg_with_exif).info.get("exif", b"")
    if exif.startswith(b"Exif\x00\x00"):
        exif = exif[6:]

    def res(rid: int, data: bytes) -> bytes:
        return b"8BIM" + struct.pack(">H", rid) + b"\x00\x00" + struct.pack(">I", len(data)) + data + \
            (b"\x00" if len(data) & 1 else b"")
    resources = (res(0x0421, b"\x00\x00\x00\x01\x01" + "Adobe Photoshop".encode("utf-16-be") + b"TestWriter 9")
                 + res(0x040C, b"FAKE-THUMBNAIL-" * 20) + res(0x0422, exif)
                 + res(0x0424, F.AE_XMP.replace(F.AE_TOOL, "Adobe Photoshop 25.0 (Windows)").encode("utf-8"))
                 + res(0x03ED, bytes(16)))
    pixels = bytes([180]) * (w * h) + bytes([90]) * (w * h) + bytes([30]) * (w * h)
    data = (b"8BPS" + struct.pack(">H6xHIIHH", 1, 3, h, w, 8, 3) + struct.pack(">I", 0)
            + struct.pack(">I", len(resources)) + resources + struct.pack(">I", 0) + struct.pack(">H", 0) + pixels)
    path.write_bytes(data)
    return path


def make_avif(path: Path, jpeg_with_exif: Path) -> bool:
    from PIL import Image, features
    if not features.check("avif"):
        return False
    exif = Image.open(jpeg_with_exif).info.get("exif", b"")
    Image.new("RGB", (64, 48), (30, 90, 160)).save(
        path, "AVIF", exif=exif, xmp=F.AE_XMP.replace(F.AE_TOOL, "TestPaint 2.0").encode("utf-8"))
    return True
