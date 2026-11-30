"""FFprobe / FFmpeg based technical inspection and media hashing (read-only helpers)."""
from __future__ import annotations

import json
from typing import Any, Optional

from app.utilities import tools

STREAM_KEYS = ["codec_type", "codec_name", "profile", "codec_tag_string", "width", "height", "pix_fmt",
               "r_frame_rate", "avg_frame_rate", "time_base", "nb_frames", "duration", "duration_ts", "start_pts",
               "sample_rate", "channels", "channel_layout", "sample_fmt", "bits_per_raw_sample",
               "color_range", "color_space", "color_transfer", "color_primaries", "field_order",
               "sample_aspect_ratio", "display_aspect_ratio", "level", "has_b_frames"]


def _in(path: str) -> str:
    return "file:" + tools.safe_path(path)


def available() -> bool:
    return tools.find_tool("ffprobe") is not None and tools.find_tool("ffmpeg") is not None


def probe(path: str, cancel=None) -> dict[str, Any]:
    exe = tools.require_tool("ffprobe")
    res = tools.run([exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                     "-show_chapters", _in(path)], timeout=300, cancel=cancel)
    try:
        data = json.loads(res.stdout.decode("utf-8", errors="replace") or "{}")
    except json.JSONDecodeError:
        data = {}
    data["_stderr"] = res.stderr.decode("utf-8", errors="replace").strip()
    data["_returncode"] = res.returncode
    return data


def technical_summary(p: dict[str, Any]) -> dict[str, Any]:
    """Comparable technical fingerprint: everything here must survive metadata editing."""
    streams = []
    for s in p.get("streams", []):
        d = {k: s.get(k) for k in STREAM_KEYS if s.get(k) is not None}
        rot = None
        for sd in s.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = sd.get("rotation")
        if rot is not None:
            d["rotation"] = rot
        if (s.get("disposition") or {}).get("attached_pic"):
            d["attached_pic"] = True          # cover art exposed as a stream: metadata, not media
        if s.get("id") is not None:
            d["id"] = s.get("id")
        streams.append(d)
    fmt = p.get("format", {})
    return {"format_name": fmt.get("format_name"), "nb_streams": fmt.get("nb_streams"),
            "duration": fmt.get("duration"), "start_time": fmt.get("start_time"),
            "chapters": len(p.get("chapters", [])), "streams": streams}


_TYPE_LETTER = {"video": "v", "audio": "a", "subtitle": "s", "data": "d", "attachment": "t"}


def parse_streamhash(text: str) -> dict[str, str]:
    """Parse the output of FFmpeg's streamhash muxer into {'index:type': hash}.

    Two layouts exist: the classic one (``0,v,SHA256=<hash>``) and the one introduced with
    FFmpeg 9 (commented header lines with ``#media_type N: video`` and rows ``N, <size>, <hash>``).
    """
    out: dict[str, str] = {}
    kinds: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#media_type"):
            idx, _, kind = line[len("#media_type"):].partition(":")
            kinds[idx.strip()] = _TYPE_LETTER.get(kind.strip(), kind.strip()[:1] or "?")
            continue
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 3:
            continue
        if "=" in parts[2]:                              # classic layout
            out[f"{parts[0]}:{parts[1]}"] = parts[2].split("=", 1)[1]
        elif parts[0].isdigit() and parts[1].isdigit():   # FFmpeg 9 layout
            out[f"{parts[0]}:{kinds.get(parts[0], '?')}"] = parts[2]
    return out


def stream_hashes(path: str, cancel=None) -> Optional[dict[str, str]]:
    """SHA-256 of every stream's encoded packets (stream copy; nothing is decoded)."""
    exe = tools.require_tool("ffmpeg")
    for mapping in (["-map", "0"], ["-map", "0:v?", "-map", "0:a?", "-map", "0:s?"]):
        res = tools.run([exe, "-v", "error", "-nostdin", "-i", _in(path), *mapping, "-c", "copy",
                         "-f", "streamhash", "-hash", "sha256", "-"], timeout=tools.LONG_TIMEOUT, cancel=cancel)
        out = parse_streamhash(res.stdout.decode("ascii", "replace"))
        if out:
            return out
    return None


def _decode_run(args: list[str], cancel=None):
    """Run a decoding command; if the selected build has no decoder for the file, try another installed build."""
    exe = tools.require_tool("ffmpeg")
    res = tools.run([exe, *args], timeout=tools.LONG_TIMEOUT, cancel=cancel)
    err = res.stderr.decode("utf-8", errors="replace").lower()
    if res.returncode != 0 and ("decoder" in err and ("not found" in err or "no decoder" in err)
                                or "decoding requested, but no decoder" in err):
        alt = tools.alternate_ffmpeg()
        if alt:
            res = tools.run([alt, *args], timeout=tools.LONG_TIMEOUT, cancel=cancel)
    return res


def decode_check(path: str, cancel=None) -> tuple[bool, str]:
    """Fully decode the file; returns (ok, error text)."""
    res = _decode_run(["-v", "error", "-nostdin", "-i", _in(path), "-map", "0:v?", "-map", "0:a?",
                       "-f", "null", "-"], cancel)
    err = res.stderr.decode("utf-8", errors="replace").strip()
    return res.returncode == 0 and not err, err[:2000]


def decoded_hash(path: str, cancel=None) -> Optional[str]:
    """SHA-256 of the decoded video frames (used for images that Pillow cannot open)."""
    res = _decode_run(["-v", "error", "-nostdin", "-noautorotate", "-i", _in(path), "-map", "0:V?", "-map", "0:v?",
                       "-f", "hash", "-hash", "sha256", "-"], cancel)
    txt = res.stdout.decode("ascii", "replace").strip()
    return txt.split("=", 1)[1] if res.returncode == 0 and "=" in txt else None


def decoded_video_hash(path: str, cancel=None) -> Optional[str]:
    """SHA-256 of all decoded frames of the real video streams (cover art excluded)."""
    res = _decode_run(["-v", "error", "-nostdin", "-noautorotate", "-i", _in(path), "-map", "0:V",
                       "-f", "hash", "-hash", "sha256", "-"], cancel)
    txt = res.stdout.decode("ascii", "replace").strip()
    return txt.split("=", 1)[1] if res.returncode == 0 and "=" in txt else None


def extract_frame(path: str, dst_png: str, max_side: int = 640, seek: float = 0.0) -> bool:
    exe = tools.find_tool("ffmpeg")
    if not exe:
        return False
    try:
        pre = ["-ss", f"{seek:.2f}"] if seek > 0 else []
        res = tools.run([exe, "-v", "error", "-nostdin", "-y", *pre, "-i", _in(path), "-map", "0:V:0?", "-frames:v", "1",
                         "-vf", f"scale='min({max_side},iw)':-2", tools.safe_path(dst_png)], timeout=60)
        return res.returncode == 0
    except tools.ToolError:
        return False
