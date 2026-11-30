"""Headless self-test used to validate a packaged build: ``MetaForge.exe --selftest result.json``.

Generates tiny synthetic media in a temporary folder, runs the real pipeline on them and
writes a JSON summary. Exit code 0 means every available check passed.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

from app import __version__


def run_selftest(out_path: str) -> int:
    from app.core import engine
    from app.core import models as M
    from app.core.output import OutputOptions
    from app.inspectors import exiftool, ffprobe
    from app.presets.manager import BUILTINS, plan
    from app.utilities import tools

    result: dict = {"version": __version__, "frozen": bool(getattr(sys, "frozen", False)),
                    "tools": tools.tool_status(), "exiftool_version": exiftool.version() if exiftool.available() else None,
                    "ffmpeg_builds": [], "cases": [], "brotli": None, "ok": False}
    try:                            # the Brotli decoder for compressed JPEG XL metadata boxes must be bundled
        import brotli
        sample = b"MetaForge self-test " * 64
        if brotli.decompress(brotli.compress(sample)) == sample:
            result["brotli"] = getattr(brotli, "__version__", "available")
    except Exception as exc:        # noqa: BLE001 - reported, and fails the self-test below
        result["brotli_error"] = f"{type(exc).__name__}: {exc}"
    for folder in tools.ffmpeg_dirs():
        info = tools.describe_ffmpeg(str(folder))
        result["ffmpeg_builds"].append({k: info[k] for k in ("folder", "version", "licence", "shared", "missing", "ok")})
    tmp = Path(tempfile.mkdtemp(prefix="mf_selftest_"))
    preset = next(p for p in BUILTINS if p.name == "Full Deep Clean")
    try:
        from PIL import Image, PngImagePlugin
        png = tmp / "selftest.png"
        info = PngImagePlugin.PngInfo()
        info.add_text("Author", "Self Test User")
        info.add_text("Comment", r"C:\Users\selftest\secret\project.psd")
        Image.new("RGBA", (32, 32), (10, 120, 200, 128)).save(png, "PNG", pnginfo=info)
        files = [png]
        jpg = tmp / "selftest.jpg"
        Image.new("RGB", (32, 32), (200, 120, 10)).save(jpg, "JPEG", comment=b"made by Self Test User")
        files.append(jpg)
        if ffprobe.available():
            mp4 = tmp / "selftest.mp4"
            res = tools.run([tools.require_tool("ffmpeg"), "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
                             "testsrc=size=160x120:rate=10:duration=1", "-pix_fmt", "yuv420p",
                             "-metadata", "title=Self test title", "-metadata", "artist=Self Test User", str(mp4)],
                            timeout=120)
            if res.returncode == 0 and mp4.exists():
                files.append(mp4)
            else:
                result["cases"].append({"file": "selftest.mp4", "status": "generation failed",
                                        "detail": res.stderr.decode("utf-8", "replace")[:300]})
            for name in ("selftest.mkv", "selftest.avi"):      # native Matroska and AVI editors
                out = tmp / name
                res = tools.run([tools.require_tool("ffmpeg"), "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
                                 "testsrc=size=160x120:rate=10:duration=1", "-c:v", "mpeg4",
                                 "-metadata", "title=Self test title", "-metadata", "artist=Self Test User", str(out)],
                                timeout=120)
                if res.returncode == 0 and out.exists():
                    files.append(out)
        for f in files:
            insp = engine.inspect_file(str(f))
            ops = plan(preset, insp)
            rep = engine.process_file(str(f), ops, OutputOptions())
            leaked = False
            if rep.output:
                data = Path(rep.output).read_bytes()
                leaked = b"Self Test User" in data or b"selftest\\secret" in data
            result["cases"].append({"file": f.name, "fields": len(insp.fields), "operations": len(ops),
                                    "status": rep.status, "media": rep.media_verdict, "strategy": rep.strategy,
                                    "leak_found": leaked, "errors": rep.errors,
                                    "failed_checks": [c for c in rep.checks if c["ok"] is False]})
        result["ok"] = bool(result["cases"]) and bool(result["brotli"]) and all(
            c.get("status") == M.S_SUCCESS and not c.get("leak_found") for c in result["cases"])
    except Exception as exc:        # the self-test must always produce a report
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    Path(out_path).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["ok"] else 1
