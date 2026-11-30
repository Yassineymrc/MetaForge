"""ExifTool wrapper: inspection, tag-level writes, raw XMP block transfer, image-data hashing.

Arguments are passed through an argument stream (``-@ -``), one per line, so no value
is ever interpreted by a shell and Unicode paths work on every Windows code page.
"""
from __future__ import annotations

import json
import os
import tempfile
from functools import lru_cache
from typing import Any, Optional

from app.utilities import tools

SKIP_KEYS = {"SourceFile"}


def available() -> bool:
    return tools.find_tool("exiftool") is not None


def _arg(s: str) -> str:
    if "\n" in s or "\r" in s or s != s.strip() or s.startswith("#"):
        esc = s.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
        return "#[CSTR]" + esc
    return s


def _run(args: list[str], timeout: float = 300, cancel=None):
    exe = tools.require_tool("exiftool")
    stream = "\n".join(_arg(a) for a in ["-charset", "filename=utf8", "-charset", "utf8"] + args) + "\n"
    return tools.run([exe, "-@", "-"], timeout=timeout, input_bytes=stream.encode("utf-8"), cancel=cancel)


@lru_cache(maxsize=1)
def version() -> str:
    try:
        return _run(["-ver"], timeout=30).stdout.decode("ascii", "replace").strip()
    except Exception:
        return ""


def _to_str(v: Any) -> str:
    if isinstance(v, list):
        return ", ".join(_to_str(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


_last_ids: dict[str, dict[str, int]] = {}


def tag_ids(path: str) -> dict[str, int]:
    """Numeric tag ids of the most recent read_tags() call for `path` ({'Family0:Family1:Tag': id})."""
    return _last_ids.get(tools.safe_path(path), {})


_errors: dict[str, str] = {}


def read_tags(path: str, cancel=None) -> dict[str, str]:
    """Return {'Family0:Family1:Tag': value}. Raises ToolError when ExifTool is missing."""
    res = _run(["-j", "-G0:1", "-a", "-s", "-U", "-D", "-l", "-api", "LargeFileSupport=1", tools.safe_path(path)],
               timeout=tools.LONG_TIMEOUT, cancel=cancel)
    key = tools.safe_path(path)
    _errors.pop(key, None)
    try:
        data = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        data = None
    if not data:
        # nothing readable came back: that is a failure of the tool, not a file without metadata
        text = res.stderr.decode("utf-8", errors="replace").strip() or f"exit code {res.returncode}, no output"
        if len(_errors) > 512:
            _errors.clear()
        _errors[key] = text[:300]
        return {}
    out: dict[str, str] = {}
    ids: dict[str, int] = {}
    for k, v in data[0].items():
        if k in SKIP_KEYS:
            continue
        if isinstance(v, dict) and "val" in v:
            if isinstance(v.get("id"), int):
                ids[k] = v["id"]
            v = v["val"]
        out[k] = _to_str(v)
    if len(_last_ids) > 512:
        _last_ids.clear()
    _last_ids[tools.safe_path(path)] = ids
    return out


def last_error(path: str) -> str:
    """Why the last `read_tags` of this file returned nothing ('' when it worked)."""
    return _errors.get(tools.safe_path(path), "")


def read_xmp_packet(path: str) -> Optional[bytes]:
    res = _run(["-xmp", "-b", "-api", "LargeFileSupport=1", tools.safe_path(path)], timeout=tools.LONG_TIMEOUT)
    return res.stdout if res.stdout.strip() else None


def _parse_result(res) -> tuple[bool, str]:
    text = (res.stdout + b"\n" + res.stderr).decode("utf-8", errors="replace").strip()
    updated = "1 image files updated" in text or "1 image files unchanged" in text
    return updated, text


def write_tags(path: str, assignments: list[str], cancel=None) -> tuple[bool, str]:
    """Apply raw ExifTool assignments (e.g. '-IFD0:Make=') to `path` in place."""
    if not assignments:
        return True, ""
    res = _run(["-overwrite_original", "-api", "LargeFileSupport=1"] + assignments + [tools.safe_path(path)],
               timeout=tools.LONG_TIMEOUT, cancel=cancel)
    return _parse_result(res)


def write_xmp_block(path: str, packet: Optional[bytes]) -> tuple[bool, str]:
    """Replace the XMP of `path` with `packet` verbatim (no toolkit rewrite), or delete it."""
    if packet is None:
        return write_tags(path, ["-XMP:all="])
    fd, tmp = tempfile.mkstemp(suffix=".xmp", prefix="mf_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(packet)
        return write_tags(path, ["-XMP<=" + tmp])
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def image_data_hash(path: str, cancel=None) -> Optional[str]:
    """ExifTool's hash of the image/media data only (independent of metadata)."""
    try:
        res = _run(["-api", "ImageHashType=SHA256", "-api", "LargeFileSupport=1", "-ImageDataHash", "-s3",
                    tools.safe_path(path)], timeout=3600, cancel=cancel)
    except tools.ToolError:
        return None
    h = res.stdout.decode("ascii", "replace").strip()
    return h if len(h) == 64 else None


@lru_cache(maxsize=1)
def writable_tags() -> frozenset[str]:
    try:
        res = _run(["-listw"], timeout=60)
    except Exception:
        return frozenset()
    names = set()
    for line in res.stdout.decode("ascii", "replace").splitlines():
        if line.startswith(" "):
            names.update(t.lower() for t in line.split())
    return frozenset(names)


def is_writable(tag: str) -> bool:
    w = writable_tags()
    return not w or tag.lower() in w
