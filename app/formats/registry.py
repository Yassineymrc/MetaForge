"""Format registry: content sniffing, extension mapping and the capability matrix.

A file is routed by what it *contains*. The extension only decides between formats that
share a signature (for example the TIFF-based RAW family, or MKV vs WebM).
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from app.formats.base import Adapter
from app.formats.flvogg import FlvAdapter, OggAdapter
from app.formats.generic import ElementaryAdapter, ExifToolAdapter, RemuxAdapter
from app.formats.heif import HeifAdapter
from app.formats.jp2jxl import Jp2Adapter, JxlAdapter
from app.formats.images import GifAdapter, JpegAdapter, PngAdapter, PsdAdapter, WebpAdapter
from app.formats.matroska import MatroskaAdapter
from app.formats.mpegps import MpegPsAdapter
from app.formats.mp4 import Mp4Adapter
from app.formats.riffasf import AsfAdapter, AviAdapter
from app.formats.tsmxf import MxfAdapter, TsAdapter

ADAPTERS: list[Adapter] = [Mp4Adapter(), HeifAdapter(), JpegAdapter(), PngAdapter(), WebpAdapter(), GifAdapter(),
                           PsdAdapter(), MatroskaAdapter(), AviAdapter(), AsfAdapter(), TsAdapter(), MxfAdapter(), FlvAdapter(),
                           OggAdapter(), MpegPsAdapter(), Jp2Adapter(), JxlAdapter(), ExifToolAdapter(), RemuxAdapter(), ElementaryAdapter()]


def register(adapter: Adapter, first: bool = True) -> None:
    """Add an adapter; with first=True its extensions take precedence over earlier registrations."""
    ADAPTERS.insert(0, adapter) if first else ADAPTERS.append(adapter)
    _rebuild()


_BY_EXT: dict[str, Adapter] = {}


def _rebuild() -> None:
    _BY_EXT.clear()
    for a in reversed(ADAPTERS):
        for ext in a.extensions:
            _BY_EXT[ext] = a


_rebuild()

FORMAT_LABELS = {".jpg": "JPEG", ".jpeg": "JPEG", ".jpe": "JPEG", ".jfif": "JPEG", ".tif": "TIFF",
                 ".tiff": "TIFF", ".mpg": "MPEG", ".mpeg": "MPEG", ".heic": "HEIC", ".heif": "HEIF",
                 ".h264": "raw H.264 stream", ".h265": "raw HEVC stream", ".m2ts": "M2TS", ".mts": "MTS"}
HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"}
TIFF_FAMILY = {".tif", ".tiff", ".dng", ".cr2", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".pef", ".srw", ".erf",
               ".3fr", ".iiq", ".mef", ".mos", ".orf", ".rw2", ".raf"}
ASF_GUID = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")


def sniff(path: str) -> Optional[str]:
    """Extension-like name of the actual content ('.jpg', '.mp4' ...), or None when it is not recognised."""
    try:
        with open(path, "rb") as f:
            head = f.read(1024)
    except OSError:
        return None
    ext = Path(path).suffix.lower()
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and len(head) >= 12:
        return {b"WEBP": ".webp", b"AVI ": ".avi"}.get(head[8:12])
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in HEIF_BRANDS:
            return ".heic" if ext not in (".heif", ".hif") else ext
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand == b"crx ":
            return ".cr3"
        if brand == b"qt  ":
            return ".mov"
        if brand.startswith(b"jx") or brand in (b"jp2 ", b"jpx ", b"jpm "):
            return ext if ext in (".jxl", ".jp2", ".jpf", ".jpx", ".jpm") else ".jp2"
        return ext if ext in Mp4Adapter.extensions else ".mp4"
    if head[4:8] in (b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"):
        return ".mov"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return ext if ext in (".mkv", ".mka", ".webm", ".mk3d", ".mks") else (".webm" if b"webm" in head[:64] else ".mkv")
    if head[:16] == ASF_GUID:
        return ext if ext in (".wmv", ".asf", ".wma") else ".wmv"
    if head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+") or head[:4] in (b"IIRO", b"IIRS", b"IIU\x00"):
        return ext if ext in TIFF_FAMILY else ".tif"
    if head[:4] == b"8BPS":
        return ".psb" if head[4:6] == b"\x00\x02" else ".psd"
    if head[:2] == b"BM" and ext in (".bmp", ".dib"):
        return ext
    if b"\x06\x0e\x2b\x34\x02\x05\x01\x01\x0d\x01\x02" in head:
        return ".mxf"
    if head[:4] == b"\x00\x00\x01\xba":
        return ext if ext in MpegPsAdapter.extensions else ".mpg"
    if head[:4] == b"\x00\x00\x01\xb3":
        return ext if ext in (".m2v", ".m1v", ".mpv") else ".m2v"
    if len(head) >= 377 and head[0] == 0x47 and head[188] == 0x47 and head[376] == 0x47:
        return ext if ext in (".ts", ".mts", ".m2t") else ".ts"
    if len(head) >= 389 and head[4] == 0x47 and head[196] == 0x47 and head[388] == 0x47:
        return ext if ext in (".m2ts", ".mts") else ".m2ts"
    if head[:3] == b"FLV":
        return ".flv"
    if head[:4] == b"OggS":
        return ext if ext in OggAdapter.extensions else ".ogv"
    if head[:4] == b"FUJI":
        return ".raf"
    if head[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n" or head[:2] == b"\xff\x0a":
        return ".jxl"
    if head[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n":
        return ext if ext in (".jp2", ".jpf", ".jpx", ".jpm") else ".jp2"
    if head[:4] == b"\xff\x4f\xff\x51":
        return ext if ext in (".j2k", ".j2c", ".jpc") else ".j2k"
    if head[:4] == b"\x00\x00\x00\x01" or head[:3] == b"\x00\x00\x01":
        nal = head[4] if head[:4] == b"\x00\x00\x00\x01" else head[3]
        if nal & 0x1F in (7, 9, 6, 5) and not nal & 0x80:
            return ".h264"
        if (nal >> 1) & 0x3F in (32, 33, 35):
            return ".h265"
    return None


def resolve(path: str) -> tuple[Optional[Adapter], str, bool]:
    """(adapter, real extension, extension/content mismatch) for a file."""
    ext = Path(path).suffix.lower()
    by_ext = _BY_EXT.get(ext)
    real = sniff(path)
    if real is None:
        return by_ext, ext, False
    by_content = _BY_EXT.get(real)
    if by_content is None:
        return by_ext, ext, False
    if by_ext is by_content:
        return by_content, ext, False
    return by_content, real, by_ext is not None or bool(ext)


def adapter_for(path: str) -> Optional[Adapter]:
    p = Path(path)
    if p.is_file():
        return resolve(path)[0]
    return _BY_EXT.get(p.suffix.lower())


def is_supported(path: str) -> bool:
    return Path(path).suffix.lower() in _BY_EXT or sniff(path) in _BY_EXT


def supported_extensions() -> list[str]:
    return sorted(_BY_EXT)


def format_label(path_or_ext: str) -> str:
    ext = path_or_ext.lower() if path_or_ext.startswith(".") and "/" not in path_or_ext and "\\" not in path_or_ext \
        else Path(path_or_ext).suffix.lower()
    return FORMAT_LABELS.get(ext, ext.lstrip(".").upper())


def file_dialog_filter() -> str:
    vids = " ".join("*" + e for e in sorted(_BY_EXT) if _BY_EXT[e].kind == "video")
    imgs = " ".join("*" + e for e in sorted(_BY_EXT) if _BY_EXT[e].kind == "image")
    return f"Media files ({vids} {imgs});;Video ({vids});;Images ({imgs});;All files (*.*)"


def capability_matrix() -> list[dict]:
    rows = []
    for a in ADAPTERS:
        rows.append({"adapter": a.name, "kind": a.kind,
                     "formats": ", ".join(e.lstrip(".").upper() for e in a.extensions), **a.capabilities})
    return rows
