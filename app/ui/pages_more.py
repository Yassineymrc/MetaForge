"""Batch Processing, Presets, Processing History, Settings and About pages."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFormLayout, QInputDialog, QLineEdit, QListWidget,
                               QMenu, QPlainTextEdit, QProgressBar, QScrollArea, QSpinBox, QSplitter, QVBoxLayout,
                               QWidget)

from app import APP_NAME, __version__
from app.batch.queue import BatchQueue, Job, J_DONE, J_PENDING, J_RUNNING, collect_files
from app.core import engine
from app.core import models as M
from app.core.models import KEEP, EDIT, REMOVE, MetaForgeError
from app.formats import registry
from app.inspectors import exiftool
from app.presets.manager import Preset, plan
from app.security.audit import DISCLAIMER
from app.ui import theme
from app.ui.common import (AppState, button, card, confirm, error, hrow, human_size, label, pick_files, pick_folder)
from app.ui.dialogs import PlanDialog, ResultDialog, fill_row, mono_font, table
from app.utilities import tools
from app.verification import report as report_mod


# ================================================================================ Batch
class _JobBridge(QObject):
    updated = Signal(object)
    finished = Signal()


class BatchPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        self.state = state
        self.queue = BatchQueue(int(state.settings.get("workers")))
        self.bridge = _JobBridge(self)
        self.bridge.updated.connect(self._job_updated)
        self.bridge.finished.connect(self._finished)
        self.queue.on_update = self.bridge.updated.emit
        self.queue.on_finished = self.bridge.finished.emit
        self.rows: dict[str, int] = {}
        self.root = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.addWidget(label("Batch Processing", "h1"))
        lay.addWidget(label("Queue hundreds of images and videos, apply one preset to all of them (with optional "
                            "per-file overrides) and verify every result. One failed file never stops the batch.",
                            "muted", wrap=True))
        self.preset = QComboBox()
        self.subfolders = QCheckBox("Include subfolders")
        self.subfolders.setChecked(bool(state.settings.get("scan_subfolders")))
        self.subfolders.toggled.connect(lambda v: state.settings.set("scan_subfolders", v))
        self.workers = QSpinBox()
        self.workers.setRange(1, 16)
        self.workers.setValue(int(state.settings.get("workers")))
        self.workers.valueChanged.connect(lambda v: state.settings.set("workers", v))
        lay.addLayout(hrow(button("Add Files", self._add_files), button("Add Folder", self._add_folder),
                           button("Add open files", self._add_open, tip="Queue the files listed on the Dashboard"),
                           self.subfolders, None, label("Preset"), self.preset,
                           button("Preview on selected", self._preview), label("Workers"), self.workers))
        self.table = table(["File", "Type", "Size", "Preset", "Status", "Current operation", "Strategy",
                            "Media verification", "Details"])
        for c, w in enumerate((250, 60, 80, 150, 90, 200, 150, 190)):
            self.table.horizontalHeader().resizeSection(c, w)
        self.table.setSelectionMode(self.table.SelectionMode.ExtendedSelection)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.itemDoubleClicked.connect(lambda _i: self._show_selected())
        lay.addWidget(self.table, 1)
        self.current = label("", "muted")
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.counts = label("Queue is empty", "muted")
        lay.addWidget(self.current)
        lay.addWidget(self.progress)
        lay.addWidget(self.counts)
        self.b_start = button("Start", self._start, "primary")
        self.b_pause = button("Pause", self._pause)
        self.b_cancel = button("Cancel", self._cancel, "danger")
        lay.addLayout(hrow(self.b_start, self.b_pause, self.b_cancel, button("Retry failed", self._retry),
                           button("Remove selected", self._remove), button("Clear", self._clear), None,
                           button("Show results", self._show_all), button("Export report ...", self._export)))
        state.presetsChanged.connect(self._load_presets)
        self._load_presets()
        self._buttons()

    def _load_presets(self) -> None:
        cur = self.preset.currentText() or self.state.settings.get("default_preset")
        self.preset.clear()
        self.preset.addItems(self.state.presets.names())
        i = self.preset.findText(cur)
        self.preset.setCurrentIndex(max(i, 0))

    # ---- queue building
    def add_paths(self, paths: list[str]) -> None:
        if self.queue.running:
            error(self, "Batch", "Wait for the running batch to finish before adding files.")
            return
        found, skipped = collect_files(paths, recursive=self.subfolders.isChecked())
        dirs = [p for p in paths if Path(p).is_dir()]
        if dirs:
            self.root = dirs[0]
        for job in self.queue.add(found):
            p = Path(job.path)
            try:
                size = human_size(p.stat().st_size)
            except OSError:
                size = "?"
            r = fill_row(self.table, [p.name, registry.format_label(job.path), size, "", "pending", "", "", "", ""])
            self.table.item(r, 0).setData(Qt.UserRole, job.path)
            self.table.item(r, 0).setToolTip(job.path)
            self.rows[job.path] = r
        self.state.status.emit(f"Queued {len(found)} file(s)" + (f", skipped {len(skipped)} unsupported" if skipped else ""))
        self._counts()

    def _add_files(self) -> None:
        files = pick_files(self)
        if files:
            self.add_paths(files)

    def _add_folder(self) -> None:
        d = pick_folder(self, "Add a folder to the batch")
        if d:
            self.add_paths([d])

    def _add_open(self) -> None:
        self.root = self.state.structure_root
        self.add_paths(list(self.state.files))

    def _selected_jobs(self) -> list[Job]:
        paths = {self.table.item(i.row(), 0).data(Qt.UserRole) for i in self.table.selectionModel().selectedRows()}
        return [j for j in self.queue.jobs if j.path in paths]

    def _remove(self) -> None:
        if self.queue.running:
            return
        doomed = {j.path for j in self._selected_jobs()}
        self.queue.jobs = [j for j in self.queue.jobs if j.path not in doomed]
        self._rebuild()

    def _clear(self) -> None:
        if self.queue.running:
            return
        self.queue.jobs.clear()
        self._rebuild()

    def _rebuild(self) -> None:
        self.table.setRowCount(0)
        self.rows.clear()
        for job in self.queue.jobs:
            p = Path(job.path)
            r = fill_row(self.table, [p.name, registry.format_label(job.path), "", "", "", "", "", "", ""])
            self.table.item(r, 0).setData(Qt.UserRole, job.path)
            self.rows[job.path] = r
            self._paint(job)
        self._counts()

    def _menu(self, pos) -> None:
        jobs = self._selected_jobs()
        if not jobs:
            return
        menu = QMenu(self)
        sub = menu.addMenu("Use preset for selected file(s)")
        a = sub.addAction("(queue preset)")
        a.triggered.connect(lambda: self._override(jobs, None))
        for name in self.state.presets.names():
            act = sub.addAction(name)
            act.triggered.connect(lambda _=False, n=name: self._override(jobs, n))
        menu.addAction("Show result", self._show_selected)
        menu.addAction("Open on Selective Clean page", lambda: (self.state.set_current(jobs[0].path),
                                                                self.state.navigate.emit("Selective Clean")))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _override(self, jobs: list[Job], name: Optional[str]) -> None:
        for j in jobs:
            j.preset = self.state.presets.get(name) if name else None
            self._paint(j)

    def _preview(self) -> None:
        jobs = self._selected_jobs() or self.queue.jobs[:1]
        preset = self.state.presets.get(self.preset.currentText())
        if not jobs or preset is None:
            return
        try:
            insp = engine.inspect_file(jobs[0].path)
        except MetaForgeError as exc:
            error(self, "Preview", str(exc))
            return
        p = jobs[0].preset or preset
        PlanDialog(f"{p.name} on {Path(jobs[0].path).name}", engine.operations_summary(insp, plan(p, insp)),
                   p.description, self, confirm=False).exec()

    # ---- running
    def _start(self) -> None:
        if self.queue.running:
            return
        preset = self.state.presets.get(self.preset.currentText())
        if preset is None or not self.queue.jobs:
            return
        opts = self.state.output_options()
        opts.structure_root = self.root
        if opts.overwrite_original and not confirm(
                self, "Overwrite originals?", "The output settings say that ORIGINAL FILES ARE REPLACED after "
                "verification" + (" (a backup of each is kept)." if opts.backup_on_overwrite else " and NO backup is kept.")
                + f"\n\nThis applies to {len(self.queue.jobs)} file(s). Continue?"):
            return
        self.queue.preset = preset
        self.queue.out_opts = opts
        self.queue.workers = self.workers.value()
        self.queue.allow_remux = bool(self.state.settings.get("allow_remux"))
        self.queue.full_decode_check = bool(self.state.settings.get("full_decode_check"))
        self.queue.compact_tracks = bool(self.state.settings.get("compact_tracks"))
        self.queue.decode_check_limit = int(self.state.settings.get("decode_check_limit_mb")) * 1024 * 1024
        for j in self.queue.jobs:
            if j.state == J_DONE and j.status in (M.S_FAILED, M.S_CANCELLED):
                continue
            self._paint(j)
        self.queue.start()
        self._buttons()

    def _pause(self) -> None:
        if self.queue.paused:
            self.queue.resume()
        else:
            self.queue.pause()
        self._buttons()

    def _cancel(self) -> None:
        self.queue.cancel_all()
        self._buttons()

    def _retry(self) -> None:
        if self.queue.running:
            return
        n = self.queue.retry_failed()
        self._rebuild()
        if n:
            self._start()

    def _buttons(self) -> None:
        running = self.queue.running
        self.b_start.setEnabled(not running)
        self.b_pause.setEnabled(running)
        self.b_pause.setText("Resume" if self.queue.paused else "Pause")
        self.b_cancel.setEnabled(running)

    def _paint(self, job: Job) -> None:
        r = self.rows.get(job.path)
        if r is None or r >= self.table.rowCount():
            return
        status = job.status
        rep = job.report
        vals = {3: (job.preset.name + " (override)") if job.preset else (self.preset.currentText()),
                4: status,
                5: (job.stage + (f"  {job.fraction * 100:.0f}%" if job.fraction is not None else "")) if job.state == J_RUNNING else "",
                6: rep.strategy if rep and rep.output else "",
                7: M.MEDIA_VERDICT_TEXT.get(rep.media_verdict, "") if rep and rep.results else "",
                8: ("; ".join(rep.errors) or "; ".join(rep.notes[:2])) if rep else ""}
        for c, v in vals.items():
            it = self.table.item(r, c)
            it.setText(v)
            it.setToolTip(v)
        self.table.item(r, 4).setForeground(QBrush(QColor(theme.JOB_COLORS.get(status, "#8b949e"))))

    def _job_updated(self, job: Job) -> None:
        self._paint(job)
        if job.state == J_RUNNING:
            self.current.setText(f"{Path(job.path).name}: {job.stage}")
        if job.state == J_DONE and job.report is not None and job.report.status != M.S_CANCELLED:
            try:
                self.state.history.add(job.report, store_paths=bool(self.state.settings.get("history_store_paths")))
            except Exception:
                pass
        self._counts()

    def _counts(self) -> None:
        s = self.queue.summary()
        self.progress.setRange(0, max(s["total"], 1))
        self.progress.setValue(s["done"])
        self.counts.setText(f"{s['done']} of {s['total']} processed · {s['total'] - s['done']} remaining · "
                            f"{s[M.S_SUCCESS]} verified · {s[M.S_PARTIAL]} partial · {s[M.S_FAILED]} failed · "
                            f"{s[M.S_SKIPPED]} skipped · {s[M.S_CANCELLED]} cancelled")

    def _finished(self) -> None:
        self.current.setText("Batch finished" if self.queue.jobs else "")
        self._buttons()
        self._counts()
        self.state.historyChanged.emit()
        self.state.status.emit("Batch finished")

    def _show_selected(self) -> None:
        reps = [j.report for j in self._selected_jobs() if j.report is not None]
        if reps:
            ResultDialog(reps, self).exec()

    def _show_all(self) -> None:
        reps = self.queue.reports()
        if reps:
            ResultDialog(reps, self).exec()

    def _export(self) -> None:
        reps = self.queue.reports()
        if not reps:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export batch report", "metaforge_batch_report.html",
                                              "HTML (*.html);;JSON (*.json);;CSV (*.csv);;Text (*.txt)")
        if path:
            report_mod.export(reps, path)


# ============================================================================== Presets
class PresetsPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.addWidget(label("Presets", "h1"))
        lay.addWidget(label("Presets are explicit, ordered rules - no hidden heuristics. Every rule that matches a "
                            "field is applied in order and the last one wins. Built-in presets are read-only: "
                            "duplicate one to customise it.", "muted", wrap=True))
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._show)
        self.list.setMaximumWidth(280)
        self.title = label("", "h2")
        self.desc = QLineEdit()
        self.desc.setPlaceholderText("Description")
        self.rules = table(["#", "Matches", "Action", "Value"])
        self.rules.horizontalHeader().resizeSection(0, 36)
        self.rules.horizontalHeader().resizeSection(1, 480)
        self.json = QPlainTextEdit()
        self.json.setFont(mono_font())
        self.m_key = QComboBox()
        for text, key in (("Category is", "category"), ("Field name matches (wildcards)", "name"),
                          ("Type / group is", "group"), ("Value matches (regex)", "value_regex"),
                          ("Sensitivity is", "sensitivity"), ("Every field", "")):
            self.m_key.addItem(text, key)
        self.m_val = QLineEdit()
        self.m_val.setPlaceholderText("e.g. location  |  xmpMM:DocumentID  |  *History*  |  C:\\\\Users")
        self.m_act = QComboBox()
        self.m_act.addItems([REMOVE, KEEP, EDIT])
        self.m_new = QLineEdit()
        self.m_new.setPlaceholderText("new value (edit rules)")
        self.m_new.setMaximumWidth(180)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.title)
        rl.addWidget(self.desc)
        rl.addWidget(self.rules, 2)
        self.builder = QWidget()
        bl = hrow(label("Add rule:"), self.m_key, self.m_val, self.m_act, self.m_new, button("Add", self._add_rule))
        bl.setContentsMargins(0, 0, 0, 0)
        self.builder.setLayout(bl)
        rl.addWidget(self.builder)
        rl.addWidget(label("Rules as JSON (shareable)", "muted"))
        rl.addWidget(self.json, 2)
        self.b_save = button("Save changes", self._save, "primary")
        rl.addLayout(hrow(button("Preview on current file", self._preview),
                          button("Set as default", self._default), None, self.b_save))
        split = QSplitter()
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(self.list, 1)
        ll.addLayout(hrow(button("New", self._new), button("Duplicate", self._duplicate), button("Rename", self._rename)))
        ll.addLayout(hrow(button("Import", self._import), button("Export", self._export),
                          button("Delete", self._delete, "danger")))
        split.addWidget(left)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        lay.addWidget(split, 1)
        state.presetsChanged.connect(self.reload)
        self.reload()

    def reload(self) -> None:
        cur = self._name()
        self.list.blockSignals(True)
        self.list.clear()
        default = self.state.settings.get("default_preset")
        for p in self.state.presets.list():
            self.list.addItem(p.name + ("  (built-in)" if p.builtin else "") + ("  ★" if p.name == default else ""))
            self.list.item(self.list.count() - 1).setData(Qt.UserRole, p.name)
        self.list.blockSignals(False)
        names = self.state.presets.names()
        self.list.setCurrentRow(names.index(cur) if cur in names else 0)

    def _name(self) -> str:
        it = self.list.currentItem()
        return it.data(Qt.UserRole) if it else ""

    def _preset(self) -> Optional[Preset]:
        return self.state.presets.get(self._name())

    def _show(self, _row: int = 0) -> None:
        p = self._preset()
        if p is None:
            return
        self.title.setText(p.name + ("  -  built-in (read-only)" if p.builtin else ""))
        self.desc.setText(p.description)
        self.desc.setReadOnly(p.builtin)
        self.json.setPlainText(json.dumps({"rules": p.rules, "additions": p.additions}, indent=2))
        self.json.setReadOnly(p.builtin)
        self.builder.setEnabled(not p.builtin)
        self.b_save.setEnabled(not p.builtin)
        self._fill_rules(p.rules, p.additions)

    def _fill_rules(self, rules: list, additions: list) -> None:
        self.rules.setRowCount(0)
        if not rules and not additions:
            fill_row(self.rules, ["-", "No rules: every field is kept", "keep", ""])
        for i, r in enumerate(rules, 1):
            m = r.get("match") or {}
            desc = " AND ".join(f"{k} = {v}" for k, v in m.items()) or "every field"
            col = {"remove": "#f85149", "edit": "#58a6ff"}.get(r.get("action"))
            fill_row(self.rules, [i, desc + ("   [forces rendering-critical]" if r.get("force") else ""),
                                  r.get("action"), r.get("value", "")], col, 2)
        for a in additions:
            fill_row(self.rules, ["+", f"add {a.get('name')} [{a.get('backend')}]", "add", a.get("value", "")], "#58a6ff", 2)

    def _parse_json(self) -> Optional[Preset]:
        p = self._preset()
        if p is None:
            return None
        try:
            data = json.loads(self.json.toPlainText())
            return Preset.from_json({"metaforge_preset": 1, "name": p.name, "description": self.desc.text(),
                                     "rules": data.get("rules", []), "additions": data.get("additions", [])})
        except (json.JSONDecodeError, MetaForgeError, AttributeError) as exc:
            error(self, "Preset", f"The rules are not valid: {exc}")
            return None

    def _add_rule(self) -> None:
        q = self._parse_json()
        if q is None:
            return
        key, val = self.m_key.currentData(), self.m_val.text().strip()
        if key and not val:
            error(self, "Add rule", "Enter what the rule should match.")
            return
        rule: dict = {"match": {key: val} if key else {}, "action": self.m_act.currentText()}
        if rule["action"] == EDIT:
            rule["value"] = self.m_new.text()
        q.rules.append(rule)
        self.json.setPlainText(json.dumps({"rules": q.rules, "additions": q.additions}, indent=2))
        self._fill_rules(q.rules, q.additions)

    def _save(self) -> None:
        q = self._parse_json()
        if q is None:
            return
        try:
            self.state.presets.delete(q.name)
            self.state.presets.save(q)
        except MetaForgeError as exc:
            error(self, "Preset", str(exc))
            return
        self.state.presetsChanged.emit()
        self.state.status.emit(f"Preset '{q.name}' saved")

    def _ask(self, title: str, default: str = "") -> str:
        name, ok = QInputDialog.getText(self, title, "Preset name:", text=default)
        return name.strip() if ok else ""

    def _guard(self, fn) -> None:
        try:
            fn()
        except MetaForgeError as exc:
            error(self, "Presets", str(exc))
        self.state.presetsChanged.emit()

    def _new(self) -> None:
        name = self._ask("New preset", "My preset")
        if name:
            self._guard(lambda: self.state.presets.save(Preset(self.state.presets.unique_name(name),
                                                               "Starts with every field preserved.")))

    def _duplicate(self) -> None:
        if self._name():
            name = self._ask("Duplicate preset", self._name() + " copy")
            if name:
                self._guard(lambda: self.state.presets.duplicate(self._name(), name))

    def _rename(self) -> None:
        if self._name():
            name = self._ask("Rename preset", self._name())
            if name and name != self._name():
                self._guard(lambda: self.state.presets.rename(self._name(), name))

    def _delete(self) -> None:
        if self._name() and confirm(self, "Delete preset", f"Delete the preset '{self._name()}'?"):
            self._guard(lambda: self.state.presets.delete(self._name()))

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import preset", "", "MetaForge preset (*.json)")
        if path:
            self._guard(lambda: self.state.presets.import_file(path))

    def _export(self) -> None:
        if not self._name():
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export preset", self._name() + ".json", "MetaForge preset (*.json)")
        if path:
            self._guard(lambda: self.state.presets.export(self._name(), path))

    def _default(self) -> None:
        if self._name():
            self.state.settings.set("default_preset", self._name())
            self.state.presetsChanged.emit()

    def _preview(self) -> None:
        insp = self.state.inspection()
        q = self._parse_json() if not (self._preset() and self._preset().builtin) else self._preset()
        if insp is None or q is None:
            error(self, "Preview", "Open and select a file on the Dashboard first.")
            return
        PlanDialog(f"{q.name} on {Path(insp.path).name}", engine.operations_summary(insp, plan(q, insp)),
                   q.description, self, confirm=False).exec()


# ============================================================================== History
class HistoryPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.addWidget(label("Processing History", "h1"))
        lay.addWidget(label("Stored only on this computer. The history records outcomes (file, preset, status, "
                            "counts) and never metadata values.", "muted", wrap=True))
        self.table = table(["Finished", "File", "Output", "Preset", "Status", "Strategy", "Media", "Removed",
                            "Edited", "Preserved", "Problems"])
        for c, w in enumerate((160, 220, 220, 150, 80, 190, 170, 70, 60, 80)):
            self.table.horizontalHeader().resizeSection(c, w)
        lay.addWidget(self.table, 1)
        lay.addLayout(hrow(button("Refresh", self.reload), None, button("Clear all history", self._clear, "danger")))
        state.historyChanged.connect(self.reload)
        self.reload()

    def reload(self) -> None:
        self.table.setRowCount(0)
        for r in self.state.history.rows():
            row = fill_row(self.table, [r["finished"], Path(r["source"]).name, r["output"], r["preset"], r["status"],
                                        r["strategy"], M.MEDIA_VERDICT_TEXT.get(r["media_verdict"], r["media_verdict"]),
                                        r["removed"], r["edited"], r["preserved"], r["problems"]])
            self.table.item(row, 1).setToolTip(r["source"])
            self.table.item(row, 4).setForeground(QBrush(QColor(theme.JOB_COLORS.get(r["status"], "#8b949e"))))

    def _clear(self) -> None:
        if confirm(self, "Clear history", "Delete the entire local processing history?"):
            self.state.history.clear()
            self.reload()


# ============================================================================= Settings
class SettingsPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        self.state = state
        s = state.settings
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 16)
        outer.addWidget(label("Settings", "h1"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        inner = QWidget()
        inner.setObjectName("page")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 8, 0)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        def section(title: str) -> QFormLayout:
            c = card()
            v = QVBoxLayout(c)
            v.setContentsMargins(16, 12, 16, 14)
            v.addWidget(label(title, "h2"))
            f = QFormLayout()
            f.setLabelAlignment(Qt.AlignLeft)
            v.addLayout(f)
            lay.addWidget(c)
            return f

        def check(key: str, text: str, tip: str = "") -> QCheckBox:
            cb = QCheckBox(text)
            cb.setChecked(bool(s.get(key)))
            cb.setToolTip(tip)
            cb.toggled.connect(lambda v: s.set(key, v))
            return cb

        def line(key: str, placeholder: str = "") -> QLineEdit:
            le = QLineEdit(str(s.get(key)))
            le.setPlaceholderText(placeholder)
            le.editingFinished.connect(lambda: s.set(key, le.text()))
            return le

        f = section("Appearance")
        theme_cb = QComboBox()
        theme_cb.addItems(["dark", "light"])
        theme_cb.setCurrentText(s.get("theme"))
        theme_cb.currentTextChanged.connect(lambda v: (s.set("theme", v), state.themeChanged.emit(v)))
        f.addRow("Theme", theme_cb)

        f = section("Output")
        mode = QComboBox()
        mode.addItem("Save alongside the original file", "alongside")
        mode.addItem("Save to a selected directory", "directory")
        mode.setCurrentIndex(max(mode.findData(s.get("output_mode")), 0))
        mode.currentIndexChanged.connect(lambda _i: s.set("output_mode", mode.currentData()))
        f.addRow("Destination", mode)
        self.out_dir = line("output_dir", "Output directory")
        f.addRow("Directory", hrow(self.out_dir, button("Browse ...", self._browse)))
        f.addRow("", check("preserve_structure", "Preserve the original directory structure in the output directory"))
        suffix = QComboBox()
        suffix.setEditable(True)
        suffix.addItems(["_clean", "_edited", "_private", "_verified", ""])
        suffix.setCurrentText(s.get("suffix"))
        suffix.currentTextChanged.connect(lambda v: s.set("suffix", v))
        f.addRow("Filename suffix", suffix)
        f.addRow("Filename prefix", line("prefix", "optional"))
        f.addRow("", check("overwrite_original", "Overwrite original files (asks for confirmation every time)",
                           "Originals are only replaced after the result has been fully verified"))
        f.addRow("", check("backup_on_overwrite", "Keep a .backup copy when overwriting an original"))
        f.addRow("", check("preserve_fs_times", "Copy filesystem created / modified times from the original",
                           "Filesystem timestamps are independent from timestamps embedded in the file"))
        fs_time = line("custom_fs_time", "empty = leave as written, e.g. 2026-01-31T12:00:00+01:00")
        fs_time.setToolTip("Sets the filesystem created / modified / accessed time of every output file. "
                           "This is independent of the timestamps embedded in the file.")
        f.addRow("Set filesystem time to", fs_time)
        f.addRow("", check("keep_failed_output", "Keep outputs that failed verification (named *_FAILED_VERIFICATION)"))

        f = section("Processing")
        f.addRow("", check("allow_remux", "Allow the FFmpeg stream-copy remux engine",
                           "No built-in format needs it any more: every supported container is edited natively. The "
                           "engine stays available for adapters that are registered for it. Streams are copied, never "
                           "re-encoded, but the container layout is rebuilt."))
        f.addRow("", check("compact_tracks", "Removed tracks: cut their data out of the file (the file gets smaller)",
                           "When switched off, the data of a removed track is overwritten with zeros and the file "
                           "keeps its size and layout."))
        f.addRow("", check("full_decode_check", "Fully decode outputs to confirm they play (videos up to the size below)"))
        limit = QSpinBox()
        limit.setRange(1, 100000)
        limit.setSuffix(" MB")
        limit.setValue(int(s.get("decode_check_limit_mb")))
        limit.valueChanged.connect(lambda v: s.set("decode_check_limit_mb", v))
        f.addRow("Decode-check size limit", limit)
        f.addRow("", check("scan_subfolders", "Scan subfolders when a folder is added"))

        f = section("Privacy")
        f.addRow("", check("history_store_paths", "Store full file paths in the local history (otherwise names only)"))
        f.addRow("", label("MetaForge never connects to the network: no telemetry, no update checks, no uploads.",
                           "muted", wrap=True))
        f.addRow("Data folder", label(str(s.path.parent), "muted"))

        f = section("External tools")
        f.addRow("ExifTool", label(tools.find_tool("exiftool") or "NOT FOUND - run setup.bat or place it in the 'tools' folder",
                                   "muted", wrap=True))
        self.ff_combo = QComboBox()
        self.ff_info = label("", "muted", wrap=True)
        self.ff_combo.activated.connect(self._ffmpeg_chosen)
        f.addRow("FFmpeg build", hrow(self.ff_combo, button("Custom folder ...", self._ffmpeg_browse)))
        f.addRow("", self.ff_info)
        f.addRow("", label("MetaForge never encodes with FFmpeg: it reads, hashes and decodes for verification. If the "
                           "selected build has no decoder for a file, another installed build is tried automatically.",
                           "muted", wrap=True))
        self._ffmpeg_reload()
        lay.addStretch(1)

    def _ffmpeg_reload(self) -> None:
        chosen = self.state.settings.get("ffmpeg_dir") or ""
        self.ff_combo.blockSignals(True)
        self.ff_combo.clear()
        self.ff_combo.addItem("Automatic (bundled default)", "")
        dirs = [str(d) for d in tools.ffmpeg_dirs()]
        if chosen and chosen not in dirs:
            dirs.append(chosen)
        for d in dirs:
            info = tools.describe_ffmpeg(d)
            self.ff_combo.addItem(f"{info['version'] or 'not usable'}  ·  {info['licence']}  ·  {d}", d)
        self.ff_combo.setCurrentIndex(max(self.ff_combo.findData(chosen), 0))
        self.ff_combo.blockSignals(False)
        self._ffmpeg_info()

    def _ffmpeg_info(self) -> None:
        cur = tools.current_ffmpeg_dir()
        if not cur:
            self.ff_info.setText("No FFmpeg found: video verification and previews are disabled.")
            return
        info = tools.describe_ffmpeg(cur)
        text = (f"In use: {info['version']} ({info['licence']}, {'shared' if info['shared'] else 'static'} build) "
                f"from {cur}. ")
        text += "All components MetaForge needs are present." if info["ok"] else \
            "MISSING components: " + ", ".join(info["missing"]) + ". Choose another build."
        self.ff_info.setText(text)

    def _ffmpeg_apply(self, folder: str) -> None:
        if folder and not tools.set_ffmpeg_dir(folder):
            error(self, "FFmpeg", "That folder does not contain both ffmpeg.exe and ffprobe.exe.")
            tools.set_ffmpeg_dir(self.state.settings.get("ffmpeg_dir") or None)
            self._ffmpeg_reload()
            return
        if not folder:
            tools.set_ffmpeg_dir(None)
        self.state.settings.set("ffmpeg_dir", folder)
        engine._cache.clear()
        self._ffmpeg_reload()
        self.state.status.emit("FFmpeg build changed")

    def _ffmpeg_chosen(self, index: int) -> None:
        self._ffmpeg_apply(self.ff_combo.itemData(index) or "")

    def _ffmpeg_browse(self) -> None:
        d = pick_folder(self, "Choose the folder that contains ffmpeg.exe and ffprobe.exe")
        if d:
            self._ffmpeg_apply(d)

    def _browse(self) -> None:
        d = pick_folder(self, "Choose the output directory")
        if d:
            self.out_dir.setText(d)
            self.state.settings.set("output_dir", d)


# ================================================================================ About
class AboutPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.addWidget(label(f"{APP_NAME} {__version__}", "h1"))
        lay.addWidget(label("Local metadata inspection, cleaning and editing for images and video. Open source "
                            "(MIT licence for MetaForge's own code). Runs entirely offline.", "muted", wrap=True))
        t = table(["Format family", "Kind", "Formats", "Inspect", "Remove", "Edit", "Native container editing",
                   "Lossless", "Verification"])
        for c, w in enumerate((250, 60, 300, 90, 90, 120, 150, 150)):
            t.horizontalHeader().resizeSection(c, w)
        for row in registry.capability_matrix():
            fill_row(t, [row["adapter"], row["kind"], row["formats"], row["inspect"], row["remove"], row["edit"],
                         row["native"], row["lossless"], row["verify"]])
        lay.addWidget(label("Format capability matrix", "h2"))
        lay.addWidget(t, 1)
        et = exiftool.version() if exiftool.available() else "not found"
        lay.addWidget(label("Third-party components", "h2"))
        lay.addWidget(label(
            f"ExifTool {et} by Phil Harvey (Perl Artistic / GPL) · FFmpeg and FFprobe (GPL/LGPL, see "
            "THIRD_PARTY_NOTICES.md) · Qt for Python / PySide6 (LGPL-3.0) · lxml (BSD) · Pillow (MIT-CMU) · "
            "tzdata. These components keep their own licences; they are not MIT-licensed.", "muted", wrap=True))
        lay.addWidget(label(DISCLAIMER, "muted", wrap=True))
