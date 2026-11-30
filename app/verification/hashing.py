"""Hashing helpers: file hashes, decoded pixel hashes and residual-string scanning."""
from __future__ import annotations

import hashlib
import mmap
from typing import Any, Optional

from app.core.models import Cancelled


def file_sha256(path: str, cancel=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel and cancel():
                raise Cancelled("Operation cancelled")
            b = f.read(4 * 1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def pixel_fingerprint(path: str) -> Optional[dict[str, Any]]:
    """Decode an image with Pillow and fingerprint what a viewer would decode.

    Returns size, mode, frame count, per-frame timing, loop count, transparency presence and a
    SHA-256 over all decoded frames. Returns None when Pillow cannot open the format.
    EXIF orientation is deliberately *not* applied: the raw decoded pixels are compared.
    """
    try:
        from PIL import Image, ImageSequence
    except ImportError:
        return None
    try:
        with Image.open(path) as im:
            h = hashlib.sha256()
            durations = []
            frames = 0
            alpha = False
            first = ""
            main_size = list(im.size)
            for frame in ImageSequence.Iterator(im):
                frames += 1
                durations.append(frame.info.get("duration"))
                if frame.mode in ("RGBA", "LA", "PA") or "transparency" in frame.info:
                    alpha = True
                h.update(frame.mode.encode())
                h.update(repr(frame.size).encode())
                if frame.mode == "P":
                    h.update(bytes(frame.getpalette() or []))
                    h.update(repr(frame.info.get("transparency")).encode())
                h.update(frame.tobytes())
                if frames == 1:
                    first = h.copy().hexdigest()
            return {"first_sha256": first, "size": main_size, "mode": im.mode, "frames": frames, "durations": durations,
                    "loop": im.info.get("loop"), "has_transparency": alpha,
                    "has_icc": bool(im.info.get("icc_profile")), "format": im.format, "sha256": h.hexdigest()}
    except Exception:
        return None


def _variants(value: str) -> list[bytes]:
    out = []
    forms = {value}
    esc = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    forms.add(esc)
    forms.add(esc.replace('"', "&quot;"))
    forms.add(value.replace("\\", "\\\\"))
    forms.add(value.replace("\\", "/"))
    for form in forms:
        for enc in ("utf-8", "utf-16-le", "utf-16-be"):
            try:
                b = form.encode(enc)
            except UnicodeEncodeError:
                continue
            if b not in out:
                out.append(b)
    return out


def residual_scan(path: str, values: list[str], exclude: list[tuple[int, int]], cancel=None) -> list[tuple[str, int]]:
    """Search the non-media regions of `path` for removed values in one pass. Returns [(value, offset)]."""
    import re
    values = sorted({v for v in values if len(v) >= 8}, key=len, reverse=True)
    if not values:
        return []
    owner: dict[bytes, str] = {}
    for v in values:
        for needle in _variants(v):
            owner.setdefault(needle, v)
    # longest alternatives first so that a long value is not shadowed by a shorter one it contains
    pattern = re.compile(b"|".join(re.escape(n) for n in sorted(owner, key=len, reverse=True)))
    hits: dict[str, int] = {}
    with open(path, "rb") as f:
        size = f.seek(0, 2)
        if size == 0:
            return []
        regions, pos = [], 0
        for s0, e0 in sorted(exclude):
            if s0 > pos:
                regions.append((pos, s0))
            pos = max(pos, e0)
        if pos < size:
            regions.append((pos, size))
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            for s0, e0 in regions:
                step = 256 * 1024 * 1024
                cur = s0
                while cur < e0:                      # windowed so cancellation stays responsive
                    if cancel and cancel():
                        raise Cancelled("Operation cancelled")
                    end = min(e0, cur + step)
                    for m in pattern.finditer(mm, cur, min(e0, end + 65536)):
                        hits.setdefault(owner[m.group(0)], m.start())
                    cur = end
                if len(hits) == len(values):
                    break
    return sorted(hits.items(), key=lambda kv: kv[1])
