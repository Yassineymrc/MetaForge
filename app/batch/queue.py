"""Batch processing queue with worker threads, pause / resume / cancel / retry.

Pure Python (no Qt) so it can be tested headlessly; the UI subscribes through callbacks.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from app.core import engine
from app.core import models as M
from app.core.models import Context, Operation, ProcessReport
from app.core.output import OutputOptions
from app.formats import registry
from app.presets.manager import Preset, plan

J_PENDING, J_RUNNING, J_DONE = "pending", "running", "done"


@dataclass
class Job:
    path: str
    preset: Optional[Preset] = None            # per-file override; None = queue preset
    operations: Optional[list[Operation]] = None  # explicit per-file operations override everything
    state: str = J_PENDING
    stage: str = ""
    fraction: Optional[float] = None
    report: Optional[ProcessReport] = None
    cancel: bool = False

    @property
    def status(self) -> str:
        if self.state != J_DONE or self.report is None:
            return self.state
        return self.report.status


def collect_files(paths: list[str], recursive: bool = True) -> tuple[list[str], list[str]]:
    """Expand files/folders into (supported files, skipped unsupported files)."""
    found: list[str] = []
    skipped: list[str] = []
    seen: set[str] = set()

    def add(p: Path) -> None:
        s = str(p)
        if s in seen or p.name.startswith(".") and ".mftmp" in p.name:
            return
        seen.add(s)
        (found if registry.is_supported(s) else skipped).append(s)

    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            it = p.rglob("*") if recursive else p.glob("*")
            for f in sorted(it):
                if f.is_file():
                    add(f)
        elif p.is_file():
            add(p)
    return found, skipped


class BatchQueue:
    def __init__(self, workers: int = 2):
        self.jobs: list[Job] = []
        self.workers = max(1, min(int(workers), max(1, (os.cpu_count() or 2))))
        self.preset: Optional[Preset] = None
        self.out_opts = OutputOptions()
        self.allow_remux = False
        self.full_decode_check = True
        self.compact_tracks = True
        self.decode_check_limit = 300 * 1024 * 1024
        self.on_update: Optional[Callable[[Job], None]] = None
        self.on_finished: Optional[Callable[[], None]] = None
        self._lock = threading.Lock()
        self._resume = threading.Event()
        self._resume.set()
        self._stop = False
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------------ control
    def add(self, paths: list[str]) -> list[Job]:
        new = []
        with self._lock:
            existing = {j.path for j in self.jobs}
            for p in paths:
                if p not in existing:
                    j = Job(p)
                    self.jobs.append(j)
                    new.append(j)
        return new

    def clear(self) -> None:
        with self._lock:
            if not self.running:
                self.jobs.clear()

    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    @property
    def paused(self) -> bool:
        return not self._resume.is_set()

    def start(self) -> None:
        if self.running:
            return
        self._stop = False
        self._threads = [threading.Thread(target=self._worker, name=f"mf-worker-{i}", daemon=True)
                         for i in range(self.workers)]
        for t in self._threads:
            t.start()
        threading.Thread(target=self._watch, daemon=True).start()

    def pause(self) -> None:
        self._resume.clear()

    def resume(self) -> None:
        self._resume.set()

    def cancel_all(self) -> None:
        """Cancel pending jobs and interrupt running ones (no partial output is kept)."""
        self._stop = True
        with self._lock:
            for j in self.jobs:
                if j.state in (J_PENDING, J_RUNNING):
                    j.cancel = True
        self._resume.set()

    def retry_failed(self) -> int:
        n = 0
        with self._lock:
            for j in self.jobs:
                if j.state == J_DONE and j.status in (M.S_FAILED, M.S_CANCELLED):
                    j.state, j.report, j.cancel, j.stage, j.fraction = J_PENDING, None, False, "", None
                    n += 1
        return n

    def wait(self, timeout: Optional[float] = None) -> bool:
        end = None if timeout is None else time.monotonic() + timeout
        for t in self._threads:
            t.join(None if end is None else max(0.0, end - time.monotonic()))
        return not self.running

    # ------------------------------------------------------------------ workers
    def _next(self) -> Optional[Job]:
        with self._lock:
            for j in self.jobs:
                if j.state == J_PENDING:
                    if j.cancel or self._stop:
                        j.state = J_DONE
                        j.report = ProcessReport(source=j.path, status=M.S_CANCELLED,
                                                 notes=["Cancelled before processing started"])
                        self._emit(j)
                        continue
                    j.state = J_RUNNING
                    return j
        return None

    def _emit(self, job: Job) -> None:
        if self.on_update:
            try:
                self.on_update(job)
            except Exception:
                pass

    def _worker(self) -> None:
        while True:
            self._resume.wait()
            job = self._next()
            if job is None:
                return
            self._run(job)

    def _run(self, job: Job) -> None:
        def progress(stage: str, fraction: Optional[float] = None) -> None:
            job.stage, job.fraction = stage, fraction
            self._emit(job)

        ctx = Context(cancel=lambda: job.cancel, progress=progress, allow_remux=self.allow_remux,
                      full_decode_check=self.full_decode_check, decode_check_limit=self.decode_check_limit,
                      compact_tracks=self.compact_tracks)
        self._emit(job)
        try:
            preset = job.preset or self.preset
            if job.operations is not None:
                ops, pname = job.operations, "Per-file selection"
            elif preset is not None:
                insp = engine.inspect_file(job.path, ctx)
                ops, pname = plan(preset, insp), preset.name
            else:
                ops, pname = [], ""
            job.report = engine.process_file(job.path, ops, self.out_opts, ctx, preset_name=pname)
        except M.Cancelled:
            job.report = ProcessReport(source=job.path, status=M.S_CANCELLED, notes=["Cancelled"])
        except M.MetaForgeError as exc:
            job.report = ProcessReport(source=job.path, status=M.S_FAILED, errors=[str(exc)])
        except Exception as exc:
            job.report = ProcessReport(source=job.path, status=M.S_FAILED,
                                       errors=[f"Unexpected error: {type(exc).__name__}: {exc}"])
        job.state, job.stage, job.fraction = J_DONE, "", None
        self._emit(job)

    def _watch(self) -> None:
        for t in self._threads:
            t.join()
        if self.on_finished:
            try:
                self.on_finished()
            except Exception:
                pass

    # ------------------------------------------------------------------ summary
    def summary(self) -> dict[str, int]:
        out = {"total": len(self.jobs), "done": 0, M.S_SUCCESS: 0, M.S_PARTIAL: 0, M.S_FAILED: 0,
               M.S_SKIPPED: 0, M.S_CANCELLED: 0, J_PENDING: 0, J_RUNNING: 0}
        for j in self.jobs:
            if j.state == J_DONE:
                out["done"] += 1
                out[j.status] = out.get(j.status, 0) + 1
            else:
                out[j.state] += 1
        return out

    def reports(self) -> list[ProcessReport]:
        return [j.report for j in self.jobs if j.report is not None]
