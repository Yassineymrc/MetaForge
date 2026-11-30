"""Output path resolution, safe temporary files, transactional replacement and filesystem timestamps."""
from __future__ import annotations

import threading
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.models import MetaForgeError

RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


@dataclass
class OutputOptions:
    mode: str = "alongside"               # alongside | directory
    directory: str = ""
    preserve_structure: bool = True
    structure_root: str = ""              # common root of a batch import
    suffix: str = "_clean"
    prefix: str = ""
    overwrite_original: bool = False      # explicit permission only
    backup_on_overwrite: bool = True
    preserve_fs_times: bool = False
    custom_fs_time: str = ""              # ISO date/time applied to created / modified / accessed when set
    keep_failed_output: bool = False

    @classmethod
    def from_settings(cls, s) -> "OutputOptions":
        return cls(mode=s.get("output_mode"), directory=s.get("output_dir"),
                   preserve_structure=s.get("preserve_structure"), suffix=s.get("suffix"), prefix=s.get("prefix"),
                   overwrite_original=s.get("overwrite_original"), backup_on_overwrite=s.get("backup_on_overwrite"),
                   preserve_fs_times=s.get("preserve_fs_times"), keep_failed_output=s.get("keep_failed_output"),
                   custom_fs_time=s.get("custom_fs_time") or "")


def _clean_affix(text: str) -> str:
    return "".join(c for c in text if c not in '<>:"/\\|?*' and ord(c) >= 32)


_claims: set[str] = set()
_claim_lock = threading.Lock()


def _taken(p: Path) -> bool:
    return p.exists() or os.path.normcase(str(p)) in _claims


def unique_path(p: Path) -> Path:
    if not _taken(p):
        return p
    for i in range(2, 100000):
        cand = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not _taken(cand):
            return cand
    raise MetaForgeError(f"Could not find a free file name for {p.name}")


def claim(p: Path) -> Path:
    """Reserve a free name derived from `p` for this job: parallel jobs in the same process never pick the
    same destination or temporary file. Release it with `release` when the job is over."""
    with _claim_lock:
        free = unique_path(p)
        _claims.add(os.path.normcase(str(free)))
        return free


def release(*paths: Optional[Path]) -> None:
    with _claim_lock:
        for p in paths:
            if p is not None:
                _claims.discard(os.path.normcase(str(p)))


def resolve_output(src: str, opts: OutputOptions) -> Path:
    """Final destination for the processed copy of `src` (never the source itself unless overwriting)."""
    s = Path(src).resolve()
    if opts.overwrite_original:
        return s
    prefix, suffix = _clean_affix(opts.prefix), _clean_affix(opts.suffix)
    name = f"{prefix}{s.stem}{suffix}{s.suffix}"
    if opts.mode == "directory" and opts.directory:
        base = Path(opts.directory).resolve()
        if opts.preserve_structure and opts.structure_root:
            try:
                rel = s.parent.relative_to(Path(opts.structure_root).resolve())
                if ".." not in rel.parts:
                    base = base / rel
            except ValueError:
                pass
        dst = base / name
    else:
        dst = s.parent / name
    if dst.stem.lower() in RESERVED:
        dst = dst.with_name("_" + dst.name)
    if dst == s:                    # no affix and same folder: never clobber the original silently
        dst = s.with_name(f"{s.stem}_clean{s.suffix}")
    return unique_path(dst)


def temp_path_for(dst: Path, real_ext: str = "") -> Path:
    """Temporary file in the destination folder. Its extension matches the real content type, because the
    external tools decide how to treat a file from its extension."""
    return claim(dst.with_name(f".{dst.stem}.mftmp{real_ext or dst.suffix}"))


def check_space(dst_dir: Path, needed: int) -> None:
    try:
        free = shutil.disk_usage(dst_dir).free
    except OSError:
        return
    if free < needed + 16 * 1024 * 1024:
        raise MetaForgeError(f"Not enough free disk space in {dst_dir} (need about {needed // (1024 * 1024)} MB)")


def remove_quiet(p: Optional[Path]) -> None:
    if p is None:
        return
    try:
        os.unlink(p)
    except OSError:
        pass


def cleanup_stale_temp(directory: Path) -> int:
    """Delete leftover temporary files from an interrupted run. Returns how many were removed."""
    n = 0
    try:
        for f in directory.glob(".*.mftmp*"):
            if f.is_file():
                remove_quiet(f)
                n += 1
    except OSError:
        pass
    return n


def commit(tmp: Path, dst: Path, src: Path, opts: OutputOptions) -> Optional[Path]:
    """Atomically move the verified temp file into place. Returns the backup path, if one was made."""
    backup = None
    if opts.overwrite_original and dst == src:
        if opts.backup_on_overwrite:
            backup = unique_path(src.with_name(f"{src.stem}.backup{src.suffix}"))
            shutil.copy2(src, backup)
    os.replace(tmp, dst)
    return backup


def get_fs_times(path: Path) -> tuple[float, float, float]:
    st = path.stat()
    return st.st_atime, st.st_mtime, getattr(st, "st_birthtime", st.st_ctime)


def set_fs_times(path: Path, atime: float, mtime: float, ctime: Optional[float] = None) -> None:
    """Set access/modify times and, on Windows, the creation time (kept separate from embedded dates)."""
    os.utime(path, (atime, mtime))
    if ctime is None or os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        handle = k32.CreateFileW(str(path), 0x0100, 0x7, None, 3, 0x02000000, None)
        if handle in (None, wintypes.HANDLE(-1).value):
            return
        ft = int(ctime * 10_000_000) + 116444736000000000
        ctime_ft = wintypes.FILETIME(ft & 0xFFFFFFFF, ft >> 32)
        k32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), wintypes.LPVOID, wintypes.LPVOID]
        k32.SetFileTime(handle, ctypes.byref(ctime_ft), None, None)
        k32.CloseHandle(handle)
    except Exception:
        pass
