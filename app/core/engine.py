"""The processing engine: inspect -> apply to a temporary file -> re-inspect -> verify -> commit.

The original file is opened read-only and is never modified unless the caller passed
``overwrite_original=True`` *and* verification succeeded.
"""
from __future__ import annotations

import struct
import zlib
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.core import models as M
from app.core import output as O
from app.core.models import (Cancelled, Context, Inspection, MetaForgeError, Operation, ProcessReport,
                             UnsupportedOperation)
from app.formats import registry
from app.inspectors import exiftool, ffprobe
from app.security import audit
from app.utilities import tools
from app.verification import hashing, verify

_cache: dict[tuple[str, float, int], Inspection] = {}
_cache_lock = threading.Lock()
CACHE_MAX = 256


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def invalidate(path: str) -> None:
    with _cache_lock:
        for k in [k for k in _cache if k[0] == str(path)]:
            _cache.pop(k, None)


def inspect_file(path: str, ctx: Optional[Context] = None, use_cache: bool = True) -> Inspection:
    """Full inspection of one file: fields, structure, XMP packets, technical data and privacy audit."""
    ctx = ctx or Context()
    p = Path(path)
    if not p.is_file():
        raise MetaForgeError(f"File not found: {p.name}")
    st = p.stat()
    key = (str(p), st.st_mtime, st.st_size)
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit is not None:
            return hit
    if st.st_size == 0:
        raise M.MalformedFile("File is empty")
    adapter, real_ext, mismatch = registry.resolve(str(p))
    if adapter is None:
        raise UnsupportedOperation(f"Unsupported file type: {p.suffix or p.name}")
    insp = Inspection(path=str(p), format=registry.format_label(real_ext), kind=adapter.kind, adapter=adapter.name,
                      size=st.st_size, real_ext=real_ext)
    if mismatch:
        insp.warnings.append(f"The file extension '{p.suffix}' does not match the content, which is "
                             f"{registry.format_label(real_ext)}; it is processed as {registry.format_label(real_ext)}")
    try:
        adapter.inspect(str(p), insp, ctx)
        view = adapter.bitstream_view(str(p))
        if view is not None:
            from app.formats.base import bitstream_fields
            insp.fields += bitstream_fields(str(p), view, ctx.cancel)
    except (OSError, ValueError, IndexError, KeyError, OverflowError, MemoryError, struct.error, zlib.error) as exc:
        if isinstance(exc, MemoryError):
            raise MetaForgeError("Not enough memory to load this file's metadata structures") from None
        if isinstance(exc, OSError) and not isinstance(exc, MetaForgeError):
            raise MetaForgeError(f"Cannot read file: {exc}") from None
        raise M.MalformedFile(f"File structure is corrupt: {type(exc).__name__}: {exc}") from None
    # complementary inspectors
    if not insp.exiftool and exiftool.available():
        try:
            insp.exiftool = exiftool.read_tags(str(p), cancel=ctx.cancel)
        except tools.ToolError as exc:
            insp.warnings.append(f"ExifTool: {exc}")
    if exiftool.available():
        failure = exiftool.last_error(str(p))
        if failure and not insp.exiftool:
            insp.warnings.append(f"ExifTool could not read this file ({failure}); the fields it normally reports "
                                 "are missing from this view")
            insp.technical["exiftool_error"] = failure
    if adapter.kind == "video" and ffprobe.available():
        try:
            probe = ffprobe.probe(str(p), cancel=ctx.cancel)
            insp.technical["probe"] = ffprobe.technical_summary(probe)
            if probe.get("_returncode") or not probe.get("streams"):
                insp.technical["probe_error"] = probe.get("_stderr") or "no streams found"
        except tools.ToolError as exc:
            insp.technical["probe_error"] = str(exc)
    elif adapter.kind == "image":
        fp = hashing.pixel_fingerprint(str(p))
        if fp:
            insp.technical["image"] = {k: fp[k] for k in ("size", "mode", "frames", "has_transparency", "has_icc",
                                                          "format")}
    insp.findings = audit.audit(insp)
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[key] = insp
    return insp


def validate_operations(insp: Inspection, ops: list[Operation]) -> list[str]:
    """Static checks before touching anything. Returns human-readable problems."""
    problems = []
    fmap = insp.field_map()
    for op in ops:
        if op.action == M.ADD:
            if not op.name or not op.backend:
                problems.append("An added field needs a name")
            continue
        f = fmap.get(op.field_id)
        if f is None:
            problems.append(f"Unknown field: {op.field_id}")
        elif f.protected:
            problems.append(f"{f.name} is protected (structural) and cannot be changed")
        elif op.action == M.REMOVE and not f.removable:
            problems.append(f"{f.name} cannot be removed")
        elif op.action == M.EDIT and not f.editable:
            problems.append(f"{f.name} cannot be edited")
        elif op.action == M.REMOVE and f.rendering_critical and not op.explicit:
            problems.append(f"{f.name} affects how the media is displayed; it is only removed on explicit request")
        elif f.stream_level and not op.explicit:
            problems.append(f"{f.name} is stored inside or between the encoded media data; it is only changed on "
                            "explicit request")
    return problems


def process_file(path: str, ops: list[Operation], out_opts: Optional[O.OutputOptions] = None,
                 ctx: Optional[Context] = None, preset_name: str = "") -> ProcessReport:
    """Apply `ops` to a copy of `path`, verify the result and commit it. Never raises for expected errors."""
    ctx = ctx or Context()
    out_opts = out_opts or O.OutputOptions()
    report = ProcessReport(source=str(path), started=_now(), preset=preset_name)
    src = Path(path).resolve()
    tmp: Optional[Path] = None
    claimed: Optional[Path] = None
    claimed_tmp: Optional[Path] = None
    try:
        ctx.scratch.clear()
        adapter = registry.resolve(str(src))[0] if src.is_file() and src.stat().st_size else registry.adapter_for(str(src))
        if adapter is None:
            report.status = M.S_SKIPPED
            report.errors.append(f"Unsupported file type: {src.suffix}")
            return report
        ctx.report("Inspecting original")
        before = inspect_file(str(src), ctx)
        report.findings_before = len(before.findings)
        if not ops:
            report.status = M.S_SKIPPED
            report.notes.append("No changes were requested for this file; nothing was written")
            return report
        problems = validate_operations(before, ops)
        if problems:
            report.errors += problems
            report.status = M.S_FAILED
            return report
        if ctx.cancelled():
            raise Cancelled("Operation cancelled")
        dst = O.resolve_output(str(src), out_opts)
        if not out_opts.overwrite_original:
            dst = claimed = O.claim(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        O.check_space(dst.parent, before.size)
        tmp = claimed_tmp = O.temp_path_for(dst, before.real_ext)
        fs_times = O.get_fs_times(src)

        ctx.report("Applying changes")
        result = adapter.apply(str(src), str(tmp), ops, before, ctx)
        if any(op.field_id.startswith("bs:/") for op in ops) and tmp.exists():
            from app.formats.base import apply_bitstream
            view = adapter.bitstream_view(str(tmp))
            if view is None:
                result.problems.append("The bitstream fields of this file could not be located in the output")
            else:
                apply_bitstream(str(tmp), view, ops, result, ctx, adapter)
        report.strategy = result.strategy
        report.notes += result.notes
        report.errors += result.problems
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise MetaForgeError("No output was produced")
        if ctx.cancelled():
            raise Cancelled("Operation cancelled")

        ctx.report("Re-inspecting output")
        try:
            after = inspect_file(str(tmp), ctx, use_cache=False)
        except MetaForgeError as exc:
            report.add_check("Output container parses cleanly", False, str(exc))
            report.status = M.S_FAILED
            report.errors.append(f"Output failed re-inspection: {exc}")
            return report
        ctx.report("Verifying")
        verify.verify(str(src), str(tmp), before, after, ops, adapter, ctx, report, result.strategy, result.extra)
        if result.problems and report.status == M.S_SUCCESS:
            report.status = M.S_PARTIAL

        if report.status == M.S_FAILED and not out_opts.keep_failed_output:
            report.notes.append("Verification failed: the output was discarded and the original left untouched")
            return report
        if report.status == M.S_FAILED:
            dst = O.unique_path(src.with_name(f"{src.stem}_FAILED_VERIFICATION{src.suffix}"))
            O.commit(tmp, dst, src, O.OutputOptions(**{**out_opts.__dict__, "overwrite_original": False}))
            report.notes.append("Verification failed; the failed output was kept for analysis on request")
        elif report.status != M.S_SUCCESS and out_opts.overwrite_original:
            # never replace an original with a result that did not fully verify
            dst = O.unique_path(src.with_name(f"{src.stem}_unverified{src.suffix}"))
            report.notes.append("Result did not fully verify, so the original was NOT overwritten; "
                                "the result was saved next to it instead")
            safe_opts = O.OutputOptions(**{**out_opts.__dict__, "overwrite_original": False})
            O.commit(tmp, dst, src, safe_opts)
        else:
            backup = O.commit(tmp, dst, src, out_opts)
            if backup:
                report.notes.append(f"Backup of the original saved as {backup.name}")
        tmp = None
        if out_opts.custom_fs_time:
            from app.core import timeutil
            try:
                dt, _style = timeutil.parse(out_opts.custom_fs_time)
                stamp = (dt if dt.tzinfo else dt.astimezone()).timestamp()
                O.set_fs_times(dst, stamp, stamp, stamp)
                report.notes.append("Filesystem created / modified / accessed times set to the configured value")
            except (MetaForgeError, OSError, OverflowError, ValueError) as exc:
                report.notes.append(f"Filesystem timestamps could not be set: {exc}")
        elif out_opts.preserve_fs_times:
            # the result is already committed: a timestamp that cannot be set is a note, never a failed job
            try:
                O.set_fs_times(dst, *fs_times)
                report.notes.append("Filesystem timestamps copied from the original (separate from embedded dates)")
            except OSError as exc:
                report.notes.append(f"Filesystem timestamps could not be copied from the original: {exc}")
        report.output = str(dst)
        invalidate(str(dst))
        return report
    except Cancelled:
        report.status = M.S_CANCELLED
        report.notes.append("Cancelled; no output was kept and the original is untouched")
        return report
    except PermissionError as exc:
        report.status = M.S_FAILED
        report.errors.append(f"Permission denied or file locked by another program: {exc.filename or exc}")
        return report
    except MetaForgeError as exc:
        report.status = M.S_FAILED
        report.errors.append(str(exc))
        return report
    except OSError as exc:
        report.status = M.S_FAILED
        report.errors.append(f"File system error: {exc}")
        return report
    except Exception as exc:        # never let one file take down a batch
        report.status = M.S_FAILED
        report.errors.append(f"Unexpected error: {type(exc).__name__}: {exc}")
        return report
    finally:
        O.remove_quiet(tmp)
        O.release(claimed, claimed_tmp)
        report.finished = _now()


def operations_summary(insp: Inspection, ops: list[Operation]) -> list[dict]:
    """Preview rows (original -> proposed) for showing a plan before it is applied."""
    fmap = insp.field_map()
    rows = []
    for op in ops:
        f = fmap.get(op.field_id)
        rows.append({"action": op.action, "name": f.name if f else op.name, "group": f.group if f else op.backend,
                     "original": f.value if f else None,
                     "proposed": None if op.action == M.REMOVE else op.value})
    return rows
