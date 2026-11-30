"""Batch queue, cancellation, interruption recovery, history and offline operation."""
from __future__ import annotations

import shutil
import socket
import time
from pathlib import Path

import pytest

from app.batch.queue import BatchQueue, collect_files
from app.core import engine
from app.core import models as M
from app.core.models import Context, Operation, REMOVE
from app.core.output import OutputOptions, cleanup_stale_temp, temp_path_for
from app.models.history import History
from app.presets.manager import BUILTINS, plan
from tests.conftest import sha

PRESET = {p.name: p for p in BUILTINS}


def _folder(lib, tmp_path, keys) -> Path:
    d = tmp_path / "in"
    (d / "sub" / "deeper").mkdir(parents=True)
    for i, k in enumerate(keys):
        target = d if i % 2 == 0 else d / "sub" / "deeper"
        shutil.copyfile(lib[k], target / lib[k].name)
    return d


# ---- 16. mixed image + video batch -----------------------------------------------------------------
def test_16_mixed_batch_with_folder_structure(lib, tmp_path):
    d = _folder(lib, tmp_path, ["ae", "jpeg", "png", "webp", "ffmpeg_mp4", "mov", "gif", "tiff"])
    (d / "readme.txt").write_text("not media")
    (d / "broken.mp4").write_bytes(b"\x00\x00\x00\x08junk" * 50)
    files, skipped = collect_files([str(d)], recursive=True)
    assert len(files) == 9 and [Path(s).name for s in skipped] == ["readme.txt"]
    assert len(collect_files([str(d)], recursive=False)[0]) == 5
    originals = {f: sha(f) for f in files}

    q = BatchQueue(workers=3)
    q.preset = PRESET["Full Deep Clean"]
    q.out_opts = OutputOptions(mode="directory", directory=str(tmp_path / "out"), structure_root=str(d), suffix="")
    seen = []
    q.on_update = lambda job: seen.append((Path(job.path).name, job.state))
    q.add(files)
    q.start()
    assert q.wait(300)
    s = q.summary()
    assert s["total"] == 9 and s["done"] == 9
    assert s[M.S_FAILED] == 1, [(j.path, j.status, j.report.errors) for j in q.jobs]     # only the broken file
    assert s[M.S_SUCCESS] == 8, [(Path(j.path).name, j.status, j.report.errors, j.report.checks) for j in q.jobs]
    broken = next(j for j in q.jobs if j.path.endswith("broken.mp4"))
    assert broken.report.errors and not broken.report.output
    assert (tmp_path / "out" / "ae_export.mp4").exists()
    assert (tmp_path / "out" / "sub" / "deeper" / "camera.jpg").exists()       # directory structure preserved
    assert all(sha(f) == h for f, h in originals.items())                       # originals untouched
    assert ("ae_export.mp4", "running") in seen and ("ae_export.mp4", "done") in seen
    assert len(q.reports()) == 9

    # retry only re-queues failures
    assert q.retry_failed() == 1
    q.start()
    assert q.wait(120) and q.summary()[M.S_FAILED] == 1


def test_16b_per_file_override(lib, tmp_path):
    d = _folder(lib, tmp_path, ["ae", "jpeg"])
    files, _ = collect_files([str(d)])
    q = BatchQueue(workers=1)
    q.preset = PRESET["Original Preservation"]
    jobs = q.add(files)
    ae = next(j for j in jobs if j.path.endswith(".mp4"))
    ae.preset = PRESET["After Effects Privacy"]
    q.start()
    assert q.wait(120)
    by = {Path(j.path).suffix: j for j in q.jobs}
    assert by[".mp4"].status == M.S_SUCCESS and by[".mp4"].report.preset == "After Effects Privacy"
    assert by[".jpg"].status == M.S_SKIPPED and not by[".jpg"].report.output      # nothing to do, nothing written


# ---- 17. cancellation ---------------------------------------------------------------------------------
def test_17_cancellation_leaves_no_partial_output(lib, tmp_path):
    d = tmp_path / "in"
    d.mkdir()
    for i in range(12):
        shutil.copyfile(lib["ae_fast"], d / f"clip_{i:02d}.mp4")
    files, _ = collect_files([str(d)])
    originals = {f: sha(f) for f in files}
    q = BatchQueue(workers=2)
    q.preset = PRESET["Full Deep Clean"]
    q.add(files)
    q.start()
    deadline = time.time() + 60
    while q.summary()["done"] < 2 and time.time() < deadline:
        time.sleep(0.05)
    q.cancel_all()
    assert q.wait(120)
    s = q.summary()
    assert s["done"] == 12 and s[M.S_CANCELLED] >= 1 and s[M.S_SUCCESS] >= 2
    assert not list(d.glob(".*mftmp*"))
    outputs = list(d.glob("*_clean.mp4"))
    assert len(outputs) == s[M.S_SUCCESS]
    for j in q.jobs:
        if j.status == M.S_CANCELLED:
            assert not j.report.output
    assert all(sha(f) == h for f, h in originals.items())


def test_17b_pause_and_resume(lib, tmp_path):
    d = tmp_path / "in"
    d.mkdir()
    for i in range(6):
        shutil.copyfile(lib["png"], d / f"img_{i}.png")
    q = BatchQueue(workers=1)
    q.preset = PRESET["Full Deep Clean"]
    q.add(collect_files([str(d)])[0])
    q.pause()
    q.start()
    time.sleep(0.6)
    assert q.paused and q.summary()["done"] == 0
    q.resume()
    assert q.wait(120) and q.summary()[M.S_SUCCESS] == 6


def test_17c_cancel_during_single_file(work):
    src = work("ae_fast")
    calls = {"n": 0}

    def cancel():
        calls["n"] += 1
        return calls["n"] > 3
    r = engine.process_file(str(src), plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))),
                            OutputOptions(), Context(cancel=cancel))
    assert r.status == M.S_CANCELLED and not r.output
    assert not list(src.parent.glob("*_clean*")) and not list(src.parent.glob(".*mftmp*"))


# ---- 18. interrupted operations ------------------------------------------------------------------------
def test_18_recovery_after_interruption(work):
    src = work("ae")
    h = sha(src)
    # simulate a crash that left a half-written temporary file behind
    stale = temp_path_for(src.with_name("ae_export_clean.mp4"))
    stale.write_bytes(src.read_bytes()[:1000])
    assert cleanup_stale_temp(src.parent) == 1
    r = engine.process_file(str(src), plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))))
    assert r.status == M.S_SUCCESS and sha(src) == h
    assert Path(r.output).name == "ae_export_clean.mp4"


def test_18b_locked_destination_and_missing_source(work, tmp_path):
    src = work("jpeg")
    r = engine.process_file(str(tmp_path / "does_not_exist.jpg"), [Operation(REMOVE, "x")])
    assert r.status == M.S_FAILED and r.errors
    blocker = tmp_path / "out"
    blocker.write_text("a file where a folder is expected")
    r = engine.process_file(str(src), plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src))),
                            OutputOptions(mode="directory", directory=str(blocker)))
    assert r.status == M.S_FAILED and r.errors and src.exists()


# ---- 24. offline --------------------------------------------------------------------------------------
def test_24_processing_makes_no_network_calls(work, monkeypatch):
    def deny(*a, **k):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    for key in ("ae", "jpeg", "png"):
        src = work(key)
        r = engine.process_file(str(src), plan(PRESET["Full Deep Clean"], engine.inspect_file(str(src), use_cache=False)))
        assert r.status == M.S_SUCCESS


# ---- history ----------------------------------------------------------------------------------------
def test_history_stores_outcomes_not_metadata(work, tmp_path):
    src = work("ae")
    r = engine.process_file(str(src), plan(PRESET["After Effects Privacy"], engine.inspect_file(str(src))))
    h = History(tmp_path / "h.sqlite3")
    h.add(r)
    h.add(r, store_paths=False)
    rows = h.rows()
    assert len(rows) == 2 and rows[0]["source"] == "ae_export.mp4" and rows[1]["status"] == "success"
    blob = (tmp_path / "h.sqlite3").read_bytes()
    assert b"JaneDoe" not in blob and b"xmp.did" not in blob
    h.clear()
    assert h.rows() == []
