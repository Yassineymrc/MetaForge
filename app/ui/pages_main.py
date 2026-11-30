"""Dashboard, Deep Inspector and the three single-file work pages (Deep Clean, Selective Clean, Editor)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFrame, QInputDialog, QLabel, QListWidget,
                               QListWidgetItem, QPlainTextEdit, QSizePolicy, QSplitter, QTabWidget, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from app.core import classify, engine
from app.core.models import ADD, EDIT, KEEP, REMOVE, Context, Inspection, MetaForgeError, Operation, StructNode
from app.formats import registry
from app.presets.manager import plan, preset_from_operations, prune_redundant
from app.security.audit import DISCLAIMER
from app.ui import theme
from app.ui.common import (AppState, FileBar, button, card, error, hrow, human_size, label, make_preview,
                           pick_files, pick_folder, run_async)
from app.ui.dialogs import (AddFieldDialog, PlanDialog, RawXmpDialog, TimezoneDialog, fill_row, mono_font, table)
from app.ui.field_table import FieldTable
from app.ui.runner import run_processing
from app.verification import report as report_mod


def page(*, margins=(22, 18, 22, 16)) -> tuple[QWidget, QVBoxLayout]:
    w = QWidget()
    w.setObjectName("page")
    lay = QVBoxLayout(w)
    lay.setContentsMargins(*margins)
    lay.setSpacing(10)
    return w, lay


# ============================================================================ Dashboard
class DashboardPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.setSpacing(12)
        lay.addWidget(label("Dashboard", "h1"))

        drop = QFrame()
        drop.setObjectName("drop")
        dl = QVBoxLayout(drop)
        dl.setContentsMargins(18, 16, 18, 16)
        t = label("Drop images and videos here", "h2")
        t.setAlignment(Qt.AlignCenter)
        s = label("or anywhere on the window. Everything is processed locally; originals are never modified by default.",
                  "muted")
        s.setAlignment(Qt.AlignCenter)
        dl.addWidget(t)
        dl.addWidget(s)
        dl.addLayout(hrow(None, button("Add Files", self._add_files, "primary"), button("Add Folder", self._add_folder),
                          button("Clear list", state.clear_files), None))
        self.drop = drop
        lay.addWidget(drop)

        self.files = table(["File", "Type", "Size", "Metadata fields", "Privacy findings", "Location"])
        for c, w in enumerate((280, 70, 90, 120, 130)):
            self.files.horizontalHeader().resizeSection(c, w)
        self.files.itemSelectionChanged.connect(self._selected)
        self.files.itemDoubleClicked.connect(lambda _i: state.navigate.emit("Inspect"))

        side = card()
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 12, 14, 12)
        self.preview = QLabel("No file selected")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumHeight(190)
        self.preview.setObjectName("muted")
        self.info = label("", "", wrap=True)
        self.info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.findings = QListWidget()
        self.findings.setMaximumHeight(150)
        self.preset = QComboBox()
        sl.addWidget(self.preview)
        sl.addWidget(self.info)
        sl.addWidget(label("Privacy findings", "h2"))
        sl.addWidget(self.findings)
        sl.addWidget(label("Quick processing", "h2"))
        sl.addLayout(hrow(self.preset, button("Preview", self._preview_plan), button("Apply", self._quick, "primary")))
        sl.addLayout(hrow(button("Inspect", lambda: state.navigate.emit("Inspect")),
                          button("Selective Clean", lambda: state.navigate.emit("Selective Clean")),
                          button("Edit", lambda: state.navigate.emit("Metadata Editor"))))
        sl.addStretch(1)
        side.setMinimumWidth(360)
        side.setMaximumWidth(460)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.addWidget(label("Open files", "h2"))
        ll.addWidget(self.files, 3)
        ll.addWidget(label("Recent files", "h2"))
        self.recent = QListWidget()
        self.recent.setMaximumHeight(120)
        self.recent.itemDoubleClicked.connect(lambda it: state.add_paths([it.data(Qt.UserRole)]))
        ll.addWidget(self.recent, 1)
        split = QSplitter()
        split.addWidget(left)
        split.addWidget(side)
        split.setStretchFactor(0, 1)
        lay.addWidget(split, 1)

        state.filesChanged.connect(self.reload)
        state.inspected.connect(self._on_inspected)
        state.inspectFailed.connect(lambda p, m: self._on_inspected(p))
        state.currentChanged.connect(lambda _p: self._show_current())
        state.presetsChanged.connect(self._load_presets)
        self._load_presets()
        self.reload()

    def _load_presets(self) -> None:
        self.preset.clear()
        self.preset.addItems(self.state.presets.names())
        i = self.preset.findText(self.state.settings.get("default_preset"))
        self.preset.setCurrentIndex(max(i, 0))

    def _add_files(self) -> None:
        files = pick_files(self)
        if files:
            self.state.add_paths(files)

    def _add_folder(self) -> None:
        d = pick_folder(self, "Add a folder of media files")
        if d:
            self.state.add_paths([d])

    def reload(self) -> None:
        self.files.blockSignals(True)
        self.files.setRowCount(0)
        for f in self.state.files:
            p = Path(f)
            insp = self.state.inspections.get(f)
            try:
                size = human_size(p.stat().st_size)
            except OSError:
                size = "?"
            r = fill_row(self.files, [p.name, registry.format_label(f), size,
                                      len(insp.fields) if insp else "", len(insp.findings) if insp else "",
                                      str(p.parent)])
            self.files.item(r, 0).setData(Qt.UserRole, f)
            if f in self.state.errors:
                self.files.item(r, 3).setText("unreadable")
                self.files.item(r, 3).setToolTip(self.state.errors[f])
        if self.state.current in self.state.files:
            self.files.selectRow(self.state.files.index(self.state.current))
        self.files.blockSignals(False)
        self.recent.clear()
        for f in self.state.settings.get("recent_files"):
            if Path(f).exists():
                it = QListWidgetItem(Path(f).name)
                it.setToolTip(f)
                it.setData(Qt.UserRole, f)
                self.recent.addItem(it)
        self._show_current()

    def _selected(self) -> None:
        rows = self.files.selectionModel().selectedRows()
        if rows:
            path = self.files.item(rows[0].row(), 0).data(Qt.UserRole)
            if path != self.state.current:
                self.state.set_current(path)

    def _on_inspected(self, path: str) -> None:
        if path in self.state.files:
            row = self.state.files.index(path)
            insp = self.state.inspections.get(path)
            if row < self.files.rowCount():
                if insp:
                    self.files.item(row, 3).setText(str(len(insp.fields)))
                    self.files.item(row, 4).setText(str(len(insp.findings)))
                    high = sum(1 for f in insp.findings if f.severity == "high")
                    if high:
                        self.files.item(row, 4).setForeground(QBrush(QColor(theme.SENS_COLORS["high"])))
                elif path in self.state.errors:
                    self.files.item(row, 3).setText("unreadable")
        if path == self.state.current:
            self._show_current()

    def _show_current(self) -> None:
        cur = self.state.current
        self.findings.clear()
        if not cur:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("No file selected")
            self.info.setText("")
            return
        insp = self.state.inspection()
        if cur in self.state.errors:
            self.info.setText(f"<b>{Path(cur).name}</b><br>Cannot inspect: {self.state.errors[cur]}")
        elif insp is None:
            self.info.setText(f"<b>{Path(cur).name}</b><br>Inspecting ...")
        else:
            tech = ""
            probe = insp.technical.get("probe")
            if probe:
                parts = []
                for s in probe.get("streams", []):
                    if s.get("codec_type") == "video":
                        parts.append(f"{s.get('codec_name')} {s.get('width')}x{s.get('height')} @ {s.get('avg_frame_rate')}")
                    elif s.get("codec_type") == "audio":
                        parts.append(f"{s.get('codec_name')} {s.get('sample_rate')} Hz {s.get('channels')} ch")
                tech = "<br>" + " · ".join(parts) + f" · {float(probe.get('duration') or 0):.2f} s"
            img = insp.technical.get("image")
            if img:
                tech = (f"<br>{img['size'][0]}x{img['size'][1]} · {img['mode']} · {img['frames']} frame(s)"
                        + (" · transparency" if img["has_transparency"] else "") + (" · ICC profile" if img["has_icc"] else ""))
            self.info.setText(f"<b>{Path(cur).name}</b><br>{insp.format} · {human_size(insp.size)} · "
                              f"{len(insp.fields)} metadata fields{tech}")
            for f in insp.findings[:60]:
                it = QListWidgetItem(f"{f.kind}: {f.excerpt}")
                it.setToolTip(f"{f.field_name}\n{f.location}\n{f.explanation} ({f.confidence})")
                it.setForeground(QBrush(QColor(theme.SENS_COLORS.get(f.severity, "#8b949e"))))
                self.findings.addItem(it)
            if not insp.findings:
                self.findings.addItem("No privacy findings in metadata")
            for p in insp.provenance:
                self.findings.addItem("Content Credentials: " + p)
        path = cur

        def done(img) -> None:
            if path != self.state.current:
                return
            if img is None:
                self.preview.setPixmap(QPixmap())
                self.preview.setText("No preview available")
            else:
                pm = QPixmap.fromImage(img).scaled(380, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self.preview.setPixmap(pm)
        run_async(make_preview, cur, on_done=done, on_error=lambda _m: None)

    def _plan(self):
        insp = self.state.inspection()
        preset = self.state.presets.get(self.preset.currentText())
        if insp is None or preset is None:
            return None, None, []
        return insp, preset, plan(preset, insp)

    def _preview_plan(self) -> None:
        insp, preset, ops = self._plan()
        if insp is None:
            return
        PlanDialog(f"{preset.name} - proposed changes", engine.operations_summary(insp, ops),
                   preset.description, self, confirm=False).exec()

    def _quick(self) -> None:
        insp, preset, ops = self._plan()
        if insp is None:
            error(self, "Quick processing", "Select an inspected file first.")
            return
        dlg = PlanDialog(f"{preset.name} - proposed changes", engine.operations_summary(insp, ops),
                         preset.description, self)
        if ops and dlg.exec():
            run_processing(self, self.state, insp.path, ops, preset.name)
        elif not ops:
            dlg.exec()


# ============================================================================ Inspector
class InspectPage(QWidget):
    def __init__(self, state: AppState):
        super().__init__()
        self.setObjectName("page")
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.addWidget(FileBar(state, "Deep Inspector", "Read-only investigation with several complementary "
                                                         "inspection methods. Nothing on this page modifies a file."))
        self.tabs = QTabWidget()
        self.simple = FieldTable("view")
        self.forensic_fields = table(["Field", "Value", "Container location", "Offset", "Size", "Namespace / group",
                                      "Backend"])
        for c, w in enumerate((260, 260, 240, 90, 80, 220)):
            self.forensic_fields.horizontalHeader().resizeSection(c, w)
        self.forensic_fields.setSortingEnabled(True)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Structure", "Offset", "Size", "Detail"])
        self.tree.setAlternatingRowColors(True)
        self.tree.header().resizeSection(0, 300)
        forensic = QSplitter(Qt.Vertical)
        forensic.addWidget(self.tree)
        forensic.addWidget(self.forensic_fields)
        self.xmp_pick = QComboBox()
        self.xmp_pick.currentIndexChanged.connect(self._show_xmp)
        self.xmp = QPlainTextEdit()
        self.xmp.setReadOnly(True)
        self.xmp.setFont(mono_font())
        self.xmp.setLineWrapMode(QPlainTextEdit.NoWrap)
        xw, xl = page(margins=(0, 8, 0, 0))
        xl.addLayout(hrow(label("Packet"), self.xmp_pick, None))
        xl.addWidget(self.xmp, 1)
        self.et = table(["ExifTool tag (group:tag)", "Value"])
        self.et.horizontalHeader().resizeSection(0, 380)
        self.et.setSortingEnabled(True)
        self.audit = table(["Severity", "Finding", "Confidence", "Excerpt", "Field", "Location", "Why"])
        for c, w in enumerate((80, 170, 100, 260, 260, 220)):
            self.audit.horizontalHeader().resizeSection(c, w)
        aw, al = page(margins=(0, 8, 0, 0))
        al.addWidget(self.audit, 1)
        al.addWidget(label(DISCLAIMER, "muted", wrap=True))
        self.tech = QPlainTextEdit()
        self.tech.setReadOnly(True)
        self.tech.setFont(mono_font())
        for w, name in ((self.simple, "Simplified view"), (forensic, "Forensic view"), (xw, "Raw XMP"),
                        (self.et, "ExifTool view"), (aw, "Privacy audit"), (self.tech, "Technical")):
            self.tabs.addTab(w, name)
        lay.addWidget(self.tabs, 1)
        lay.addLayout(hrow(None, button("Export inspection (JSON) ...", self._export)))
        state.inspected.connect(self._load)
        state.currentChanged.connect(lambda _p: self._load(state.current or ""))
        state.inspectFailed.connect(lambda p, m: self._load(p))

    def _load(self, path: str) -> None:
        if path != (self.state.current or ""):
            return
        insp = self.state.inspection()
        self.simple.set_inspection(insp, hide_info=True)
        self.tree.clear()
        self.forensic_fields.setSortingEnabled(False)
        self.forensic_fields.setRowCount(0)
        self.et.setSortingEnabled(False)
        self.et.setRowCount(0)
        self.audit.setRowCount(0)
        self.xmp_pick.blockSignals(True)
        self.xmp_pick.clear()
        self.xmp.setPlainText("")
        self.tech.setPlainText("")
        if insp is not None:
            def add(node: StructNode, parent) -> None:
                it = QTreeWidgetItem(parent, [node.label, "" if node.offset is None else str(node.offset),
                                              "" if node.size is None else str(node.size), node.detail])
                for ch in node.children:
                    add(ch, it)
            for n in insp.structure:
                add(n, self.tree.invisibleRootItem())
            self.tree.expandToDepth(1)
            for f in insp.fields:
                fill_row(self.forensic_fields, [f.name, f.value, f.location, "" if f.offset is None else f.offset,
                                                "" if f.size is None else f.size, f.namespace or f.group, f.backend])
            for k, v in insp.exiftool.items():
                fill_row(self.et, [k, v])
            for f in insp.findings:
                fill_row(self.audit, [f.severity, f.kind, f.confidence, f.excerpt, f.field_name, f.location,
                                      f.explanation], theme.SENS_COLORS.get(f.severity), 0)
            for loc, _xml in insp.xmp_packets:
                self.xmp_pick.addItem(loc)
            tech = dict(insp.technical)
            tech["warnings"] = insp.warnings
            tech["provenance"] = insp.provenance
            self.tech.setPlainText(json.dumps(tech, indent=2, ensure_ascii=False))
        self.xmp_pick.blockSignals(False)
        self.forensic_fields.setSortingEnabled(True)
        self.et.setSortingEnabled(True)
        self._show_xmp()
        self.tabs.setTabText(4, f"Privacy audit ({len(insp.findings) if insp else 0})")

    def _show_xmp(self) -> None:
        insp = self.state.inspection()
        i = self.xmp_pick.currentIndex()
        if insp and 0 <= i < len(insp.xmp_packets):
            self.xmp.setPlainText(insp.xmp_packets[i][1])
        else:
            self.xmp.setPlainText("No XMP packet in this file." if insp else "")

    def _export(self) -> None:
        insp = self.state.inspection()
        if insp is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export inspection", Path(insp.path).stem + "_inspection.json",
                                              "JSON (*.json)")
        if path:
            Path(path).write_text(report_mod.inspection_to_json(insp), encoding="utf-8")


# ======================================================================= work pages
class WorkPage(QWidget):
    """Deep Clean / Selective Clean / Metadata Editor share this page; `mode` selects the behaviour."""
    TITLES = {
        "deep": ("Deep Clean", "Removes every non-essential metadata field that can safely be removed. Structural "
                               "fields and rendering-critical data (ICC profile, orientation) are kept."),
        "select": ("Selective Clean", "Choose exactly which fields to remove. Everything you do not select is "
                                      "preserved byte-for-byte where the container allows it."),
        "edit": ("Metadata Editor", "Edit, add or remove individual fields. Double-click 'New value' to edit; "
                                    "Ctrl+Z / Ctrl+Y undo and redo pending changes."),
    }

    def __init__(self, state: AppState, mode: str):
        super().__init__()
        self.setObjectName("page")
        self.state, self.mode = state, mode
        self.adds: list[Operation] = []
        title, sub = self.TITLES[mode]
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 16)
        lay.addWidget(FileBar(state, title, sub))
        self.table = FieldTable("edit" if mode == "edit" else "select")
        self.table.changed.connect(self._summary)
        self.summary = label("", "muted", wrap=True)
        self.preset = QComboBox()

        tools = []
        if mode == "deep":
            self.opt_time = QCheckBox("Remove creation / modification timestamps")
            self.opt_soft = QCheckBox("Remove software, encoder and handler identification")
            for cb in (self.opt_time, self.opt_soft):
                cb.setChecked(True)
                cb.toggled.connect(self._replan)
            tools = [self.opt_time, self.opt_soft, None]
        else:
            tools = [button("Keep all", lambda: self.table.bulk("keep_all")),
                     button("Remove all removable", lambda: self.table.bulk("remove_all"),
                            tip="Marks every visible, removable, non rendering-critical field"),
                     button("Invert selection", lambda: self.table.bulk("invert")),
                     label("Preset"), self.preset, button("Apply preset", self._apply_preset), None]
        lay.addLayout(hrow(*tools))
        if mode == "edit":
            lay.addLayout(hrow(button("Add field ...", self._add_field),
                               button("Date / timezone tool ...", self._tz_tool,
                                      tip="Select one or more date fields first"),
                               button("Raw XMP editor ...", self._raw_xmp),
                               button("Import metadata from file ...", self._import_from),
                               button("Undo", self.table.undo_stack.undo), button("Redo", self.table.undo_stack.redo),
                               None))
            self.add_list = QListWidget()
            self.add_list.setMaximumHeight(84)
            self.add_list.setToolTip("Fields that will be added. Double-click to discard one.")
            self.add_list.itemDoubleClicked.connect(self._drop_add)
            self.add_list.hide()
        lay.addWidget(self.table, 1)
        if mode == "edit":
            lay.addWidget(self.add_list)
        lay.addWidget(self.summary)
        self.run_btn = button({"deep": "Run Deep Clean", "select": "Clean selected fields",
                               "edit": "Apply changes"}[mode], self._run, "primary")
        lay.addLayout(hrow(button("Save selection as preset ...", self._save_preset),
                           button("Export configuration ...", self._export_config), None, self.run_btn))
        state.inspected.connect(self._load)
        state.currentChanged.connect(lambda _p: self._load(state.current or ""))
        state.inspectFailed.connect(lambda p, m: self._load(p))
        state.presetsChanged.connect(self._load_presets)
        self._load_presets()

    def _load_presets(self) -> None:
        self.preset.clear()
        self.preset.addItems(self.state.presets.names())

    def _load(self, path: str) -> None:
        if path != (self.state.current or ""):
            return
        insp = self.state.inspection()
        self.adds.clear()
        if self.mode == "edit":
            self._refresh_adds()
        self.table.set_inspection(insp, hide_info=True)
        if self.mode == "deep":
            self._replan()
        self._summary()

    def _replan(self) -> None:
        insp = self.state.inspection()
        preset = self.state.presets.get("Full Deep Clean")
        if insp is None or preset is None:
            return
        ops = plan(preset, insp)
        fmap = insp.field_map()
        keep_packet = False
        if not self.opt_time.isChecked():
            ops = [o for o in ops if fmap[o.field_id].category != "timestamp"]
            keep_packet = True
        if not self.opt_soft.isChecked():
            ops = [o for o in ops if fmap[o.field_id].category != "software"]
            keep_packet = True
        if keep_packet:
            # whole-packet removal would defeat the exclusion: expand it into per-property removals
            packets = [o for o in ops if o.field_id.endswith("-packet")]
            for pk in packets:
                key = pk.field_id[:-7]
                excluded = {"timestamp"} if not self.opt_time.isChecked() else set()
                excluded |= {"software"} if not self.opt_soft.isChecked() else set()
                kept = [f for f in insp.fields if f.id.startswith(key + ":") and f.category in excluded
                        and f.datatype != "container"]
                if kept:
                    ops.remove(pk)
                    keep_ids = {f.id for f in kept}
                    for f in insp.fields:
                        if f.id.startswith(key + ":") and f.id not in keep_ids and f.removable \
                                and not any(k.startswith(f.id + "/") or k.startswith(f.id + "[") for k in keep_ids):
                            ops.append(Operation(REMOVE, f.id))
            ops = prune_redundant(ops, insp)
        self.table.apply_plan(ops, "Deep Clean plan")

    def _summary(self) -> None:
        insp = self.state.inspection()
        if insp is None:
            self.summary.setText("")
            self.run_btn.setEnabled(False)
            return
        c = self.table.counts()
        protected = sum(1 for f in self.table.fields.values() if f.protected)
        critical = sum(1 for f in self.table.fields.values() if f.rendering_critical
                       and f.id not in self.table.pending)
        n = c.get(REMOVE, 0) + c.get(EDIT, 0) + len(self.adds)
        text = (f"{c.get(REMOVE, 0)} to remove · {c.get(EDIT, 0)} to edit · {len(self.adds)} to add · "
                f"{protected} protected / structural (cannot be removed) · {critical} rendering-critical kept")
        if insp.provenance and n:
            text += "\n⚠ This file carries signed Content Credentials (C2PA). Any change invalidates the signature."
        if insp.warnings:
            text += "\n" + " · ".join(insp.warnings[:2])
        self.summary.setText(text)
        self.run_btn.setEnabled(n > 0)

    def _ops(self) -> list[Operation]:
        insp = self.state.inspection()
        ops = self.table.operations() + list(self.adds)
        return prune_redundant(ops, insp) if insp else ops

    def _apply_preset(self) -> None:
        insp = self.state.inspection()
        preset = self.state.presets.get(self.preset.currentText())
        if insp is None or preset is None:
            return
        ops = plan(preset, insp)
        dlg = PlanDialog(f"{preset.name} - proposed changes", engine.operations_summary(insp, ops),
                         preset.description + "\nApplying replaces the current selection; nothing is written yet.", self)
        if dlg.exec():
            self.table.apply_plan(ops, f"Preset: {preset.name}")
            if self.mode == "edit":
                self.adds = [o for o in ops if o.action == ADD]
                self._refresh_adds()

    def _run(self) -> None:
        insp = self.state.inspection()
        if insp is None:
            return
        suffix = {"deep": None, "select": None, "edit": "_edited"}[self.mode]
        if self.mode == "edit" and self.state.settings.get("suffix") != "_clean":
            suffix = None
        path = insp.path

        def finished(report) -> None:
            if path == self.state.current:
                self.table.set_results(report)
        run_processing(self, self.state, path, self._ops(),
                       "Full Deep Clean" if self.mode == "deep" else "Manual selection", finished, suffix)

    # ---- editor tools
    def _refresh_adds(self) -> None:
        self.add_list.clear()
        for op in self.adds:
            self.add_list.addItem(f"ADD  {op.name} = {op.value}   [{op.backend}]")
        self.add_list.setVisible(bool(self.adds))
        self._summary()

    def _drop_add(self, item) -> None:
        row = self.add_list.row(item)
        if 0 <= row < len(self.adds):
            self.adds.pop(row)
            self._refresh_adds()

    def _add_field(self) -> None:
        insp = self.state.inspection()
        adapter = registry.adapter_for(insp.path) if insp else None
        if adapter is None:
            return
        dlg = AddFieldDialog(adapter.addable_fields(), self)
        if dlg.exec() and dlg.op:
            self.adds.append(dlg.op)
            self._refresh_adds()

    OFFSET_FIELDS = {"ModifyDate": "OffsetTime", "DateTimeOriginal": "OffsetTimeOriginal",
                     "CreateDate": "OffsetTimeDigitized"}

    def _tz_tool(self) -> None:
        from app.core import timeutil
        ids = [i for i in self.table.selected_ids() if self.table.fields[i].editable
               and self.table.fields[i].datatype != "xml"]
        if not ids:
            error(self, "Date / timezone tool", "Select one or more editable date or time fields in the table first.")
            return

        def current(fid: str) -> str:
            cur = self.table.pending.get(fid, (KEEP, "", False))
            return cur[1] if cur[0] == EDIT else self.table.fields[fid].value
        dlg = TimezoneDialog(current(ids[0]), self, count=len(ids))
        if not dlg.exec():
            return
        done, skipped = 0, 0
        for fid in ids:
            f = self.table.fields[fid]
            try:
                new = dlg.transform(current(fid))
            except (MetaForgeError, ValueError):
                skipped += 1
                continue
            done += self.table.set_action([fid], EDIT, new, text="Date / timezone tool")
            tag = f.name.split(":")[-1]
            if dlg.propagate.isChecked() and f.backend == "exiftool" and tag in self.OFFSET_FIELDS:
                try:
                    offset = timeutil.offset_for(new, dlg.target.currentText())
                except MetaForgeError:
                    continue
                target = f"et:ExifIFD:{self.OFFSET_FIELDS[tag]}"
                if target in self.table.fields:
                    self.table.set_action([target], EDIT, offset, text="Timezone offset")
                else:
                    self.adds = [o for o in self.adds if o.name != f"ExifIFD:{self.OFFSET_FIELDS[tag]}"]
                    self.adds.append(Operation(ADD, value=offset, name=f"ExifIFD:{self.OFFSET_FIELDS[tag]}",
                                               backend="exiftool"))
        self._refresh_adds()
        self.state.status.emit(f"Date / timezone tool: {done} field(s) changed" +
                               (f", {skipped} skipped (not a date)" if skipped else ""))

    def _raw_xmp(self) -> None:
        insp = self.state.inspection()
        if insp is None:
            return
        f = self.table.fields.get("xmp-packet")
        if f is None or not insp.xmp_packets:
            error(self, "Raw XMP", "This file has no XMP packet. Use 'Add field' to create one.")
            return
        cur = self.table.pending.get("xmp-packet", (KEEP, "", False))
        dlg = RawXmpDialog(cur[1] if cur[0] == EDIT else insp.xmp_packets[0][1], self, read_only=not f.editable)
        if dlg.exec() and dlg.xml is not None:
            self.table.set_action(["xmp-packet"], EDIT, dlg.xml)

    def _import_from(self) -> None:
        insp = self.state.inspection()
        if insp is None:
            return
        files = pick_files(self)
        if not files:
            return
        try:
            other = engine.inspect_file(files[0], Context())
        except MetaForgeError as exc:
            error(self, "Import metadata", str(exc))
            return
        mine = insp.field_map()
        edits = 0
        for f in other.fields:
            if f.protected or f.datatype in ("container", "binary", "xml"):
                continue
            target = mine.get(f.id)
            if target is not None:
                if target.editable and target.value != f.value:
                    edits += self.table.set_action([f.id], EDIT, f.value, text="Import metadata")
            elif f.backend == "xmp" and "/" not in f.name and "[" not in f.name and f.name != "x:xmptk":
                self.adds.append(Operation(ADD, value=f.value, name=f.name, backend="xmp"))
            elif f.backend == "xmp" and f.name.endswith("[1]") and "/" not in f.name:
                self.adds.append(Operation(ADD, value=f.value, name=f.name[:-3], backend="xmp"))
            elif f.backend == "exiftool" and f.writable and insp.adapter != registry.ADAPTERS[0].name:
                self.adds.append(Operation(ADD, value=f.value, name=f.name, backend="exiftool"))
        self._refresh_adds()
        self.state.status.emit(f"Imported from {Path(files[0]).name}: {edits} edit(s), {len(self.adds)} addition(s) pending")

    # ---- presets from a selection
    def _selection_preset(self, name: str):
        insp = self.state.inspection()
        return preset_from_operations(name, self._ops(), insp, "Created from a manual selection") if insp else None

    def _save_preset(self) -> None:
        name, ok = QInputDialog.getText(self, "Save selection as preset", "Preset name:")
        if not ok or not name.strip():
            return
        try:
            p = self._selection_preset(self.state.presets.unique_name(name.strip()))
            if p:
                self.state.presets.save(p)
                self.state.presetsChanged.emit()
                self.state.status.emit(f"Preset '{p.name}' saved")
        except MetaForgeError as exc:
            error(self, "Save preset", str(exc))

    def _export_config(self) -> None:
        p = self._selection_preset("Exported configuration")
        if p is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export metadata configuration", "metaforge_config.json",
                                              "JSON (*.json)")
        if path:
            Path(path).write_text(json.dumps(p.to_json(), indent=2), encoding="utf-8")
