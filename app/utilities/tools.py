"""Locating and safely invoking the external tools (ExifTool, FFmpeg, FFprobe).

All invocations use argument arrays (never a shell), a timeout, no stdin and a
hidden console window. Nothing here ever performs a network request.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Optional, Sequence

from app.core.models import MetaForgeError

DEFAULT_TIMEOUT = 120
LONG_TIMEOUT = 6 * 3600


class ToolError(MetaForgeError):
    pass


def app_root() -> Path:
    """Folder containing the executable (frozen) or the repository root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_root() -> Path:
    """Folder containing bundled read-only resources."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", app_root()))
    return app_root()


def _candidates(name: str) -> list[Path]:
    exe = name + (".exe" if os.name == "nt" else "")
    roots: list[Path] = []
    env = os.environ.get("METAFORGE_TOOLS")
    if env:
        roots.append(Path(env))
    for base in (app_root(), resource_root()):
        roots += [base / "tools", base / "dependencies"]
    out = []
    for r in roots:
        out += [r / exe, r / name / exe, r / "bin" / exe]
        if name in ("ffmpeg", "ffprobe"):
            out.append(r / "ffmpeg" / exe)
            out.append(r / "ffmpeg" / "bin" / exe)
    return out


_overrides: dict[str, str] = {}
# what MetaForge needs from FFmpeg (it never encodes): readers, decoders for verification, a few muxers
FFMPEG_REQUIRED = {
    "muxers": ["streamhash", "hash", "null", "flv", "ogg", "vob"],
    "demuxers": ["mov", "matroska", "avi", "asf", "mpegts", "mxf", "flv", "ogg", "gif"],
    "decoders": ["h264", "hevc", "av1", "vp8", "vp9", "mpeg2video", "mpeg4", "prores", "mjpeg", "png", "aac",
                 "ac3", "mp3", "opus", "vorbis", "flac", "pcm_s16le"],
}


def _exe(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def set_ffmpeg_dir(folder: Optional[str]) -> bool:
    """Use the FFmpeg / FFprobe pair in `folder` (None or '' = automatic). Returns False if it is not usable."""
    _overrides.pop("ffmpeg", None)
    _overrides.pop("ffprobe", None)
    ok = True
    if folder:
        d = Path(folder)
        a, b = d / _exe("ffmpeg"), d / _exe("ffprobe")
        if a.is_file() and b.is_file():
            _overrides.update(ffmpeg=str(a), ffprobe=str(b))
        else:
            ok = False
    find_tool.cache_clear()
    return ok


def ffmpeg_dirs() -> list[Path]:
    """Every folder on this computer that MetaForge knows to contain an ffmpeg + ffprobe pair."""
    found: list[Path] = []

    def add(d: Optional[Path]) -> None:
        if d is None:
            return
        try:
            d = d.resolve()
        except OSError:
            return
        if (d / _exe("ffmpeg")).is_file() and (d / _exe("ffprobe")).is_file() and d not in found:
            found.append(d)

    for base in (app_root(), resource_root()):
        for sub in ("tools", "dependencies"):
            root = base / sub
            add(root / "ffmpeg")
            if root.is_dir():
                for extra in sorted(root.glob("ffmpeg-*")):
                    add(extra)
    if "ffmpeg" in _overrides:
        add(Path(_overrides["ffmpeg"]).parent)
    env = os.environ.get("METAFORGE_FFMPEG_DIR")
    if env:
        add(Path(env))
    on_path = shutil.which("ffmpeg")
    if on_path:
        add(Path(on_path).parent)
    return found


@lru_cache(maxsize=32)
def describe_ffmpeg(folder: str) -> dict:
    """Version, licence and fitness of the FFmpeg build in `folder`."""
    exe = str(Path(folder) / _exe("ffmpeg"))
    info = {"folder": folder, "version": "", "licence": "unknown", "shared": False, "missing": [], "ok": False}

    def out(*args: str) -> str:
        try:
            res = run([exe, "-hide_banner", *args], timeout=60)
            return (res.stdout + res.stderr).decode("utf-8", "replace")
        except (ToolError, OSError):
            return ""
    ver = out("-version")
    if not ver:
        return info
    info["version"] = ver.splitlines()[0].replace("ffmpeg version ", "").split(" Copyright")[0]
    conf = out("-buildconf")
    info["shared"] = "--enable-shared" in conf
    info["licence"] = ("non-free (not redistributable)" if "--enable-nonfree" in conf else
                       ("GPL-3.0-or-later" if "--enable-version3" in conf else "GPL-2.0-or-later")
                       if "--enable-gpl" in conf else
                       "LGPL-3.0-or-later" if "--enable-version3" in conf else "LGPL-2.1-or-later")
    for kind, wanted in FFMPEG_REQUIRED.items():
        listing = out("-" + kind)
        have = set()
        for line in listing.splitlines():
            parts = line.split()
            if len(parts) >= 2 and len(parts[0]) <= 6:
                have.update(parts[1].split(","))
        info["missing"] += [f"{kind[:-1]} {w}" for w in wanted if w not in have]
    info["ok"] = not info["missing"]
    return info


def current_ffmpeg_dir() -> Optional[str]:
    exe = find_tool("ffmpeg")
    return str(Path(exe).parent) if exe else None


def alternate_ffmpeg() -> Optional[str]:
    """Another installed FFmpeg, used when the selected build lacks a decoder for the file at hand."""
    cur = current_ffmpeg_dir()
    for d in ffmpeg_dirs():
        if cur is None or str(d) != str(Path(cur).resolve()):
            return str(d / _exe("ffmpeg"))
    return None


@lru_cache(maxsize=None)
def find_tool(name: str) -> Optional[str]:
    if name in _overrides:
        return _overrides[name]
    for c in _candidates(name):
        if c.is_file():
            return str(c)
    found = shutil.which(name)
    return found


def require_tool(name: str) -> str:
    p = find_tool(name)
    if not p:
        raise ToolError(f"Required tool '{name}' was not found. Run setup.bat or place it in the 'tools' folder.")
    return p


def tool_status() -> dict[str, Optional[str]]:
    return {n: find_tool(n) for n in ("exiftool", "ffmpeg", "ffprobe")}


def run(args: Sequence[str], timeout: float = DEFAULT_TIMEOUT, input_bytes: bytes | None = None,
        max_output: int = 1 << 31, cancel=None) -> subprocess.CompletedProcess:
    """Run a tool safely. `args[0]` must be an absolute tool path."""
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000 | 0x00004000  # NO_WINDOW | BELOW_NORMAL priority
    proc = subprocess.Popen(
        list(args), stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, **kwargs)
    try:
        if cancel is None:
            out, err = proc.communicate(input=input_bytes, timeout=timeout)
        else:
            import time
            deadline = time.monotonic() + timeout
            if input_bytes is not None:
                proc.stdin.write(input_bytes)
                proc.stdin.close()
            import threading
            bufs: dict[str, bytes] = {}

            def _read(stream, key):
                bufs[key] = stream.read()
            threads = [threading.Thread(target=_read, args=(proc.stdout, "o"), daemon=True),
                       threading.Thread(target=_read, args=(proc.stderr, "e"), daemon=True)]
            for t in threads:
                t.start()
            while proc.poll() is None:
                if cancel():
                    proc.kill()
                    from app.core.models import Cancelled
                    raise Cancelled("Operation cancelled")
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(args, timeout)
                time.sleep(0.1)
            for t in threads:
                t.join(5)
            out, err = bufs.get("o", b""), bufs.get("e", b"")
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise ToolError(f"{Path(args[0]).name} timed out after {timeout:.0f}s")
    finally:
        if proc.poll() is None:
            proc.kill()
    if len(out) > max_output:
        raise ToolError(f"{Path(args[0]).name} produced an unexpectedly large output")
    return subprocess.CompletedProcess(list(args), proc.returncode, out, err)


def safe_path(p: str | os.PathLike) -> str:
    """Absolute path, so that it can never be parsed as a command-line option."""
    return str(Path(p).resolve())


if os.environ.get("METAFORGE_FFMPEG_DIR"):
    set_ffmpeg_dir(os.environ["METAFORGE_FFMPEG_DIR"])
