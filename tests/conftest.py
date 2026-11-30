"""Shared pytest fixtures. All media is generated locally (see fixture_factory)."""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_DATA = tempfile.mkdtemp(prefix="mf_data_")
os.environ["METAFORGE_DATA"] = _DATA

from app.inspectors import exiftool, ffprobe  # noqa: E402
from tests import fixture_factory as F  # noqa: E402

needs_tools = pytest.mark.skipif(not (exiftool.available() and ffprobe.available()),
                                 reason="ExifTool and FFmpeg are required for media tests")


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.fixture(scope="session")
def lib(tmp_path_factory) -> dict[str, Path]:
    """A library of pristine fixtures, built once per session."""
    if not (exiftool.available() and ffprobe.available()):
        pytest.skip("ExifTool and FFmpeg are required for media tests")
    d = tmp_path_factory.mktemp("library")
    out = {
        "ae": F.make_adobe_like(d / "ae_export.mp4", d),
        "ae_fast": F.make_adobe_like(d / "ae_faststart.mp4", d, faststart=True),
        "premiere": F.make_adobe_like(d / "premiere_export.mp4", d, xmp=F.PREMIERE_XMP),
        "ffmpeg_mp4": F.make_video(d / "ffmpeg_tagged.mp4", extra=[
            "-metadata", "title=Family trip", "-metadata", "artist=Jane Doe", "-metadata", "comment=private note",
            "-metadata", "creation_time=2025-12-24T18:00:00Z"]),
        "plain_mp4": F.make_video(d / "plain.mp4", bitexact=True, audio=False),
        "frag": F.make_video(d / "fragmented.mp4", extra=["-movflags", "frag_keyframe+empty_moov+default_base_moof",
                                                           "-metadata", "title=Fragmented title"]),
        "mov": F.make_video(d / "phone.mov", extra=[
            "-metadata", "title=Clip", "-metadata", "make=TestPhone", "-metadata", "model=TP-9",
            "-metadata", "location=+52.5200+013.4050/", "-metadata", "creation_time=2025-06-01T08:00:00Z"]),
        "mkv": F.make_video(d / "clip.mkv", extra=["-metadata", "title=MKV title", "-metadata", "artist=Jane Doe"]),
        "jpeg": F.make_jpeg(d / "camera.jpg"),
        "jpeg_plain": F.make_jpeg(d / "plain.jpg", exif=False, icc=False),
        "png": F.make_png(d / "art.png"),
        "webp": F.make_webp(d / "anim.webp"),
        "webp_still": F.make_webp(d / "still.webp", animated=False),
        "gif": F.make_gif(d / "anim.gif"),
        "tiff": F.make_tiff(d / "scan.tif"),
    }
    return out


@pytest.fixture()
def work(lib, tmp_path):
    """Copy a pristine fixture into the test's own folder and return its path."""
    def _copy(key: str, name: str | None = None) -> Path:
        src = lib[key]
        dst = tmp_path / (name or src.name)
        shutil.copyfile(src, dst)
        return dst
    return _copy
