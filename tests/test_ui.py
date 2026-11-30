"""Headless smoke test of the desktop interface (Qt offscreen platform)."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", os.environ.get("METAFORGE_QPA", "offscreen"))

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core import models as M  # noqa: E402
from app.core.models import EDIT, REMOVE  # noqa: E402

SHOTS = os.environ.get("METAFORGE_SCREENSHOTS")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def pump(app, cond, timeout=60.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def shot(win, name: str) -> None:
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        win.grab().save(str(Path(SHOTS) / f"{name}.png"))


def test_main_window_end_to_end(qapp, work, monkeypatch):
    from app.ui import theme
    from app.ui.main import MainWindow, NAV
    from app.ui import runner
    from app.ui.dialogs import ResultDialog, PlanDialog

    win = MainWindow()
    qapp.setStyleSheet(theme.stylesheet("dark"))
    win._build_nav()
    win.resize(1440, 900)
    from PySide6.QtCore import Qt
    win.setAttribute(Qt.WA_DontShowOnScreen, True)      # render without flashing a window on the desktop
    win.show()
    assert [n for n, _ in NAV] == ["Dashboard", "Inspect", "Deep Clean", "Selective Clean", "Metadata Editor",
                                   "Batch Processing", "Presets", "Processing History", "Settings", "About"]
    ae, jpg, png = work("ae"), work("jpeg"), work("png")
    st = win.state
    st.settings.values.update({"suffix": "_clean", "overwrite_original": False, "output_mode": "alongside"})
    st.add_paths([str(ae), str(jpg), str(png)])
    st.set_current(str(ae))
    assert pump(qapp, lambda: str(ae) in st.inspections), st.errors
    pump(qapp, lambda: False, 0.8)
    shot(win, "01_dashboard")

    # Inspect
    win.go("Inspect")
    insp_page = win.pages["Inspect"]
    assert insp_page.simple.fields and insp_page.tree.topLevelItemCount() >= 4
    assert "creatorAtom:fullPath" in insp_page.xmp.toPlainText()
    assert insp_page.audit.rowCount() >= 5
    shot(win, "02_inspect")
    insp_page.tabs.setCurrentIndex(1)
    pump(qapp, lambda: False, 0.2)
    shot(win, "03_inspect_forensic")
    insp_page.tabs.setCurrentIndex(2)
    pump(qapp, lambda: False, 0.2)
    shot(win, "04_inspect_xmp")

    # Deep Clean plan is pre-populated and optional switches work
    win.go("Deep Clean")
    deep = win.pages["Deep Clean"]
    assert deep.table.counts()[REMOVE] >= 3 and deep.run_btn.isEnabled()
    n_all = len(deep._ops())
    deep.opt_soft.setChecked(False)
    ops = {o.field_id for o in deep._ops()}
    assert "xmp:xmp:CreatorTool" not in ops and "box:/moov/trak[1]/mdia/hdlr#name" not in ops
    assert "xmp:creatorAtom:aeProjectLink" in ops or "xmp:creatorAtom:aeProjectLink/creatorAtom:fullPath" in ops
    deep.opt_soft.setChecked(True)
    assert len(deep._ops()) == n_all
    shot(win, "05_deep_clean")

    # Selective Clean: search, select one field, undo/redo, bulk
    win.go("Selective Clean")
    sel = win.pages["Selective Clean"]
    t = sel.table
    t.search.setText("fullPath")
    assert t.visible_ids() == ["xmp:creatorAtom:aeProjectLink/creatorAtom:fullPath"]
    assert t.set_action(t.visible_ids(), REMOVE) == 1
    t.search.setText("")
    assert t.counts()[REMOVE] == 1
    t.undo_stack.undo()
    assert t.counts()[REMOVE] == 0
    t.undo_stack.redo()
    assert t.counts()[REMOVE] == 1
    assert t.set_action(["box:/ftyp"], REMOVE) == 0            # protected fields cannot be selected
    t.bulk("remove_all")
    assert t.counts()[REMOVE] > 20
    t.bulk("keep_all")
    assert t.counts()[REMOVE] == 0
    t.set_category("identifier", REMOVE)
    assert {"xmp:xmpMM:DocumentID", "xmp:xmpMM:InstanceID"} <= set(t.pending)
    t.bulk("keep_all")
    t.set_action(["xmp:creatorAtom:aeProjectLink/creatorAtom:fullPath"], REMOVE)
    shot(win, "06_selective")

    # run the selection through the real pipeline (dialogs are auto-accepted)
    shown = []
    monkeypatch.setattr(ResultDialog, "exec", lambda self: shown.append(self) or 1)
    monkeypatch.setattr(PlanDialog, "exec", lambda self: 1)
    sel._run()
    assert pump(qapp, lambda: bool(shown), 120)
    rep = shown[0].reports[0]
    assert rep.status == M.S_SUCCESS and Path(rep.output).name == "ae_export_clean.mp4"
    shown[0].resize(1200, 760)
    shown[0].setAttribute(Qt.WA_DontShowOnScreen, True)
    shown[0].show()
    pump(qapp, lambda: False, 0.3)
    shot(shown[0], "07_results")
    shown[0].close()
    assert "removed" in t.rows["xmp:creatorAtom:aeProjectLink/creatorAtom:fullPath"][6].text()

    # Editor: edit a value, add a field, apply
    win.go("Metadata Editor")
    ed = win.pages["Metadata Editor"]
    ed.table.set_action(["xmp:xmp:CreatorTool"], EDIT, "Edited Tool 1.0")
    from app.core.models import ADD, Operation
    ed.adds.append(Operation(ADD, value="Berlin", name="photoshop:City", backend="xmp"))
    ed._refresh_adds()
    assert ed.run_btn.isEnabled() and len(ed._ops()) == 2
    shot(win, "08_editor")
    shown.clear()
    ed._run()
    assert pump(qapp, lambda: bool(shown), 120)
    rep = shown[0].reports[0]
    assert rep.status == M.S_SUCCESS and rep.output.endswith("_edited.mp4"), (rep.status, rep.errors)
    shown[0].close()

    # Batch page
    win.go("Batch Processing")
    b = win.pages["Batch Processing"]
    b.add_paths([str(jpg), str(png)])
    assert b.table.rowCount() == 2
    b.preset.setCurrentText("Full Deep Clean")
    b._start()
    assert pump(qapp, lambda: not b.queue.running and b.queue.summary()["done"] == 2, 180)
    pump(qapp, lambda: False, 0.3)
    assert b.queue.summary()[M.S_SUCCESS] == 2, [(j.status, j.report.errors) for j in b.queue.jobs]
    assert b.table.item(0, 4).text() == "success"
    shot(win, "09_batch")

    # Presets / history / settings / about render and theme switch works
    for name, fn in (("Presets", "10_presets"), ("Processing History", "11_history"), ("Settings", "12_settings"),
                     ("About", "13_about")):
        win.go(name)
        pump(qapp, lambda: False, 0.2)
        shot(win, fn)
    assert win.pages["Processing History"].table.rowCount() >= 4
    pp = win.pages["Presets"]
    assert pp.list.count() == 7
    win.apply_theme("light")
    win.go("Dashboard")
    pump(qapp, lambda: False, 0.3)
    shot(win, "14_dashboard_light")
    win.apply_theme("dark")
    win.close()
    QThreadPool.globalInstance().waitForDone(5000)


def test_timezone_dialog_logic(qapp):
    from app.ui.dialogs import TimezoneDialog
    d = TimezoneDialog("2026-01-15T10:22:31+01:00")
    d.target.setCurrentText("America/New_York")
    assert d._compute() == "2026-01-15T04:22:31-05:00"
    d.r_reinterpret.setChecked(True)
    assert d._compute() == "2026-01-15T10:22:31-05:00"
    d.r_shift.setChecked(True)
    d.shift.setText("-00:30:00")
    assert d._compute() == "2026-01-15T09:52:31+01:00"
    e = TimezoneDialog("2025:07:04 14:30:00")
    e.assume.setCurrentText("Europe/Berlin")
    e.target.setCurrentText("UTC")
    assert e._compute() == "2025:07:04 12:30:00"       # EXIF style: offset kept out of the value by default


def test_timezone_tool_applies_one_operation_to_many_fields(qapp):
    from app.ui.dialogs import TimezoneDialog
    d = TimezoneDialog("2025:07:04 14:30:00", count=3)
    d.r_shift.setChecked(True)
    d.shift.setText("+01:00:00")
    assert d.transform("2025:07:04 14:30:00") == "2025:07:04 15:30:00"
    assert d.transform("2026-01-01T23:30:00Z") == "2026-01-02T00:30:00Z"
    assert hasattr(d, "propagate")


def test_ffmpeg_build_can_be_chosen_in_settings(qapp, tmp_path, monkeypatch):
    """Both bundled builds are offered; choosing one switches the engine and is remembered."""
    from app.core import engine
    from app.ui.common import AppState
    from app.ui.pages_more import SettingsPage
    from app.utilities import tools

    monkeypatch.setenv("METAFORGE_DATA", str(tmp_path / "data"))
    builds = [str(d) for d in tools.ffmpeg_dirs()]
    if len(builds) < 2:
        pytest.skip("only one FFmpeg build is installed on this machine")
    before = tools.current_ffmpeg_dir()
    state = AppState()
    page = SettingsPage(state)
    try:
        offered = [page.ff_combo.itemData(i) for i in range(page.ff_combo.count())]
        assert offered[0] == "" and set(builds) <= set(offered)
        licences = {tools.describe_ffmpeg(b)["licence"].split("-")[0] for b in builds}
        assert {"LGPL", "GPL"} <= licences, licences
        for target in builds[:2]:
            page._ffmpeg_chosen(offered.index(target))
            assert Path(tools.current_ffmpeg_dir()).resolve() == Path(target).resolve()
            assert state.settings.get("ffmpeg_dir") == target and target in page.ff_info.text()
            assert "All components MetaForge needs are present" in page.ff_info.text()
            other = tools.alternate_ffmpeg()
            assert other and Path(other).parent.resolve() != Path(target).resolve()      # the decoder fallback
        assert not engine._cache
        shown = []
        monkeypatch.setattr("app.ui.pages_more.error", lambda *a, **k: shown.append(a[-1]))
        page._ffmpeg_apply(str(tmp_path))                          # a folder without FFmpeg is refused
        assert shown and state.settings.get("ffmpeg_dir") == builds[1]
        page._ffmpeg_chosen(0)                                     # back to automatic
        assert state.settings.get("ffmpeg_dir") == ""
    finally:
        tools.set_ffmpeg_dir(before if os.environ.get("METAFORGE_FFMPEG_DIR") else None)
        page.deleteLater()
