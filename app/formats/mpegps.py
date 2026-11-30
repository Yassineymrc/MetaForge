"""Native MPEG program stream adapter (MPG, VOB, MPEG-1 system streams).

A program stream has no tag structure: packs, system headers and PES packets only describe how the streams
are multiplexed. Its metadata lives inside the video elementary stream (MPEG user data: encoder identification)
and is edited in place by the bitstream engine. Nothing is re-multiplexed, so pack timing, navigation packs and
every stream stay byte-identical apart from the overwritten bytes.
"""
from __future__ import annotations

import hashlib
import os
import shutil

from app.containers import bitstream as BS
from app.core.models import (STRAT_NATIVE, ApplyResult, Cancelled, Context, Inspection, MetaField, Operation,
                             StructNode)
from app.formats.base import Adapter, BitstreamView
from app.inspectors import exiftool

_INDEX: dict[tuple[str, int, float], BS.PsIndex] = {}
PRIVATE_SUB = ((0x20, 0x3F, "DVD subpicture"), (0x80, 0x87, "AC-3 audio"), (0x88, 0x8F, "DTS audio"),
               (0xA0, 0xA7, "LPCM audio"), (0xC0, 0xCF, "E-AC-3 audio"))


def ps_index(path: str, cancel=None) -> BS.PsIndex:
    st = os.stat(path)
    key = (os.path.abspath(path), st.st_size, st.st_mtime)
    hit = _INDEX.get(key)
    if hit is None:
        if len(_INDEX) > 8:
            _INDEX.clear()
        hit = _INDEX[key] = BS.PsIndex(path, cancel)
    return hit


def stream_label(stream_id: int, sub_id) -> str:
    if 0xE0 <= stream_id <= 0xEF:
        return f"video stream {stream_id - 0xE0}"
    if 0xC0 <= stream_id <= 0xDF:
        return f"MPEG audio stream {stream_id - 0xC0}"
    if stream_id == 0xBD:
        for lo, hi, name in PRIVATE_SUB:
            if sub_id is not None and lo <= sub_id <= hi:
                return f"{name} {sub_id - lo} (private stream 1)"
        return "private stream 1"
    if stream_id == 0xBF:
        return "navigation data (private stream 2)"
    return f"stream 0x{stream_id:02X}"


class MpegPsAdapter(Adapter):
    name = "MPEG program stream MPG / VOB (native, in place)"
    kind = "video"
    extensions = (".mpg", ".mpeg", ".vob", ".m2p")
    capabilities = {"inspect": "packs, streams, MPEG user data", "remove": "encoder information (in place)",
                    "edit": "encoder information (same length)", "native": "yes (in place)", "lossless": "yes",
                    "verify": "whole-stream hash + decoded frames"}

    def inspect(self, path: str, insp: Inspection, ctx: Context) -> None:
        idx = ps_index(path, ctx.cancel)
        if exiftool.available():
            insp.exiftool = exiftool.read_tags(path, cancel=ctx.cancel)

        def info(key: str, name: str, value: str) -> None:
            insp.fields.append(MetaField(id=f"ps:/{key}", name=name, value=value, group="ProgramStream",
                                         category="technical", protected=True, removable=False, backend="ps",
                                         location="pack / PES headers", note="Multiplex structure (never modified)"))
        info("format", "ProgramStream:Format", "MPEG-2 program stream" if idx.mpeg2 else "MPEG-1 system stream")
        info("muxrate", "ProgramStream:MuxRate", f"{idx.mux_rate * 8 // 1000} kbit/s")
        for n, st in enumerate(sorted(idx.streams.values(), key=lambda s: s.first), 1):
            info(f"stream[{n}]", f"Stream{n}:Type", f"{stream_label(st.stream_id, st.sub_id)}, {st.packets} packets, "
                                                    f"{st.bytes} bytes")
        insp.structure = [StructNode(f"{idx.packs} packs, {idx.system_headers} system header(s)", idx.start,
                                     idx.end - idx.start, "multiplex, never rebuilt")]
        for off, size in idx.psm[:1]:
            insp.structure.append(StructNode("program stream map", off, size, f"{len(idx.psm)} occurrence(s)"))
        if idx.padding:
            insp.structure.append(StructNode("padding packets", None, idx.padding))
        if idx.end < idx.size:
            insp.structure.append(StructNode("trailing data", idx.end, idx.size - idx.end, "copied unchanged"))
        insp.warnings.append("A program stream has no tag structure. Its only metadata is stored inside the video "
                             "bitstream (encoder identification) and is listed in the Bitstream group when present.")

    def apply(self, src: str, dst: str, ops: list[Operation], insp: Inspection, ctx: Context) -> ApplyResult:
        # every change to this format is an in-place overwrite inside the video stream, done by the engine's
        # bitstream stage on the copy made here
        shutil.copyfile(src, dst)
        return ApplyResult(strategy=STRAT_NATIVE)

    def payload_hashes(self, path: str, ctx: Context, role: str = "before") -> dict[str, str]:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                if ctx.cancelled():
                    raise Cancelled("Operation cancelled")
                h.update(chunk)
        return {"program_stream": h.hexdigest()}

    def scan_exclusions(self, path: str) -> list[tuple[int, int]]:
        idx = ps_index(path)
        return [(idx.start, idx.end)]

    def bitstream_view(self, path: str):
        idx = ps_index(path)

        def make(mm, index=idx):
            return BS.PsSegmenter(mm, index)
        ranges = [(idx.start, idx.end)]
        return BitstreamView(ranges, make, BS.has_mpeg_video(path, ranges, make))

    def addable_fields(self):
        return []
