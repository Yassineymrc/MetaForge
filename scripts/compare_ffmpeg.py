"""Compare two FFmpeg builds with respect to what MetaForge actually uses.

Usage: python scripts/compare_ffmpeg.py <folder A> <folder B> [--json out.json]

MetaForge never encodes. It needs: demuxers (to read), decoders (to prove the output still
decodes and to compare decoded frames), a few muxers (streamhash / hash / null for
verification; flv / ogg / vob only for the optional stream-copy remux fallback) and the
scale filter (previews). Encoders are irrelevant to the application itself.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REQUIRED = {
    "muxers": ["streamhash", "hash", "null", "flv", "ogg", "vob", "image2", "matroska", "mp4", "mov"],
    "demuxers": ["mov", "matroska", "avi", "asf", "mpegts", "mpeg", "mxf", "flv", "ogg", "image2", "gif", "h264",
                 "hevc", "png_pipe", "jpeg_pipe", "webp_pipe", "psd_pipe", "tiff_pipe"],
    "decoders": ["h264", "hevc", "av1", "vp8", "vp9", "mpeg2video", "mpeg4", "prores", "dnxhd", "mjpeg", "png",
                 "gif", "webp", "tiff", "psd", "aac", "ac3", "eac3", "mp3", "mp2", "opus", "vorbis", "flac",
                 "pcm_s16le", "pcm_s24le", "wmv2", "wmv3", "vc1", "wmav2", "theora", "flv", "alac", "dvvideo"],
    "filters": ["scale"],
    "bsfs": ["h264_mp4toannexb", "filter_units"],
}


def run(exe: Path, *args: str) -> str:
    kw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    res = subprocess.run([str(exe), "-hide_banner", *args], capture_output=True, **kw)
    return (res.stdout + res.stderr).decode("utf-8", "replace")


def names(text: str, kind: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        if kind in ("decoders", "encoders"):
            m = re.match(r"^ [VAS.][F.][S.][X.][B.][D.] +(\S+)", line)
        elif kind in ("muxers", "demuxers"):
            m = re.match(r"^ [D ][E ][d ]? +(\S+)", line)
            if m:
                out.update(m.group(1).split(","))
                continue
        elif kind == "filters":
            m = re.match(r"^ [T.][S.][C.]? +(\S+) ", line)
        else:
            m = re.match(r"^\s*(\S+)\s*$", line) if line.startswith(" ") or kind == "bsfs" else None
        if m and m.group(1) not in ("=", "------", "Bitstream", "filters:"):
            out.add(m.group(1))
    return out


def describe(folder: Path) -> dict:
    exe = folder / "ffmpeg.exe"
    conf = run(exe, "-buildconf")
    lic = ("non-free" if "--enable-nonfree" in conf else
           ("GPL-3.0-or-later" if "--enable-version3" in conf else "GPL-2.0-or-later") if "--enable-gpl" in conf else
           "LGPL-3.0-or-later" if "--enable-version3" in conf else "LGPL-2.1-or-later")
    info = {"folder": str(folder), "version": run(exe, "-version").splitlines()[0], "licence": lic,
            "shared": "--enable-shared" in conf,
            "size_mb": round(sum(f.stat().st_size for f in folder.iterdir() if f.suffix in (".exe", ".dll")) / 1048576, 1),
            "libraries": sorted(set(re.findall(r"--enable-(lib\w+)", conf)))}
    for kind in ("demuxers", "muxers", "decoders", "encoders", "bsfs", "filters"):
        info[kind] = sorted(names(run(exe, "-" + kind), kind))
    return info


def main() -> int:
    a, b = describe(Path(sys.argv[1])), describe(Path(sys.argv[2]))
    report = {"a": {k: a[k] for k in ("folder", "version", "licence", "shared", "size_mb")},
              "b": {k: b[k] for k in ("folder", "version", "licence", "shared", "size_mb")}, "kinds": {}, "missing_required": {}}
    for side in (a, b):
        print(f"{side['version']}\n   licence {side['licence']}, {'shared' if side['shared'] else 'static'}, {side['size_mb']} MB")
    print(f"external libraries only in A: {sorted(set(a['libraries']) - set(b['libraries']))}")
    print(f"external libraries only in B: {sorted(set(b['libraries']) - set(a['libraries']))}")
    for kind in ("demuxers", "decoders", "muxers", "bsfs", "filters", "encoders"):
        sa, sb = set(a[kind]), set(b[kind])
        only_a, only_b = sorted(sa - sb), sorted(sb - sa)
        report["kinds"][kind] = {"a": len(sa), "b": len(sb), "only_a": only_a, "only_b": only_b}
        print(f"{kind:9s} A={len(sa):4d} B={len(sb):4d}  only in A: {only_a[:24]}{' ...' if len(only_a) > 24 else ''}"
              f"  only in B: {only_b[:24]}{' ...' if len(only_b) > 24 else ''}")
    ok = True
    for kind, wanted in REQUIRED.items():
        for label, side in (("A", a), ("B", b)):
            missing = [w for w in wanted if w not in side[kind]]
            if missing:
                ok = False
                report["missing_required"].setdefault(label, {})[kind] = missing
                print(f"!! build {label} lacks required {kind}: {missing}")
    print("Everything MetaForge needs is present in both builds." if ok else "A required component is missing (see above).")
    if "--json" in sys.argv:
        Path(sys.argv[sys.argv.index("--json") + 1]).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
