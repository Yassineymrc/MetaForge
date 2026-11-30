"""Dialogs: verification results / comparison, add field, timezone tool, raw XMP editor, plan preview."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QFont, QFontDatabase
from PySide6.QtWidgets import (QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QCompleter, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout, QHeaderView, QLabel, QLineEdit,
                               QListWidget, QPlainTextEdit, QRadioButton, QSplitter, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from app.core import models as M
from app.core import timeutil
from app.core.models import ADD, MetaForgeError, Operation, ProcessReport
from app.ui import theme
from app.ui.common import button, error, hrow, label
from app.verification import report as report_mod
from app.xmp.packet import XmpPacket

FILTERS = [
    ("All fields", None),
    ("Changed fields", {M.V_REMOVED, M.V_EDITED, M.V_ADDED, M.V_WARNING, M.V_UNEXPECTED, M.V_FAILED}),
    ("Removed fields", {M.V_REMOVED}),
    ("Added fields", {M.V_ADDED}),
    ("Edited fields", {M.V_EDITED}),
    ("Preserved fields", {M.V_PRESERVED, M.V_PROTECTED}),
    ("Unexpected changes / warnings", {M.V_UNEXPECTED, M.V_WARNING}),
    ("Failed operations", {M.V_FAILED}),
]
STATUS_TEXT = {M.S_SUCCESS: "VERIFIED", M.S_PARTIAL: "PARTIALLY VERIFIED", M.S_FAILED: "FAILED",
               M.S_SKIPPED: "SKIPPED", M.S_CANCELLED: "CANCELLED"}


def mono_font() -> QFont:
    f = QFontDatabase.systemFont(QFontDatabase.FixedFont)
    f.setPointSize(10)
    return f


def table(headers: list[str]) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().setVisible(False)
    t.setAlternatingRowColors(True)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setShowGrid(False)
    t.horizontalHeader().setStretchLastSection(True)
    t.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    t.horizontalHeader().setHighlightSections(False)
    t.verticalHeader().setDefaultSectionSize(26)
    t.setWordWrap(False)
    return t


def fill_row(t: QTableWidget, values: list, color: Optional[str] = None, color_col: int = -1) -> int:
    r = t.rowCount()
    t.insertRow(r)
    for c, v in enumerate(values):
        text = "" if v is None else str(v)
        it = QTableWidgetItem(text if len(text) <= 300 else text[:300] + " ...")
        it.setToolTip(text[:3000])
        if color and (color_col < 0 or c == color_col):
            it.setForeground(QBrush(QColor(color)))
        t.setItem(r, c, it)
    return r


class ResultDialog(QDialog):
    """Before / after comparison with verification status for one or many processed files."""

    def __init__(self, reports: list[ProcessReport], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Verification results")
        self.resize(1180, 720)
        self.reports = reports
        self.files = QListWidget()
        for r in reports:
            self.files.addItem(f"{Path(r.source).name}   [{r.status}]")
            self.files.item(self.files.count() - 1).setForeground(
                QBrush(QColor(theme.JOB_COLORS.get(r.status, "#8b949e"))))
        self.files.currentRowChanged.connect(self._show)
        self.files.setMaximumWidth(280)
        self.files.setVisible(len(reports) > 1)

        self.headline = label("", "h1")
        self.meta = label("", "muted", wrap=True)
        self.checks = table(["Verification check", "Result", "Detail"])
        self.checks.setMaximumHeight(270)
        self.checks.setMinimumHeight(200)
        self.checks.horizontalHeader().resizeSection(0, 470)
        self.notes = label("", "muted", wrap=True)
        self.filter = QComboBox()
        for text, _ in FILTERS:
            self.filter.addItem(text)
        self.filter.setCurrentIndex(1)
        self.filter.currentIndexChanged.connect(self._fill_rows)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search")
        self.search.textChanged.connect(self._fill_rows)
        self.source = QComboBox()
        self.source.addItems(["Field comparison", "Independent ExifTool cross-check"])
        self.source.currentIndexChanged.connect(self._fill_rows)
        self.rows = table(["Field", "Category", "Namespace", "Action", "Original value", "Proposed value",
                           "Actual exported value", "Status", "Note"])
        for c, w in enumerate((230, 110, 110, 70, 190, 150, 190, 90)):
            self.rows.horizontalHeader().resizeSection(c, w)
        self.rows.setSortingEnabled(True)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.headline)
        rl.addWidget(self.meta)
        rl.addWidget(self.checks)
        rl.addWidget(self.notes)
        rl.addLayout(hrow(self.source, self.filter, self.search))
        rl.addWidget(self.rows, 1)
        self.b_restore = button("Restore original from backup", self._restore,
                                tip="Puts the untouched original back in place of the processed file")
        rl.addLayout(hrow(button("Export report ...", self._export), button("Open output folder", self._open),
                          self.b_restore, None, button("Close", self.accept, "primary")))
        split = QSplitter()
        split.addWidget(self.files)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        lay = QVBoxLayout(self)
        lay.addWidget(split)
        self.files.setCurrentRow(0)
        if len(reports) == 1:
            self._show(0)

    def _report(self) -> Optional[ProcessReport]:
        i = max(self.files.currentRow(), 0)
        return self.reports[i] if self.reports else None

    def _show(self, _row: int) -> None:
        r = self._report()
        if r is None:
            return
        color = theme.JOB_COLORS.get(r.status, "#8b949e")
        self.headline.setText(f"<span style='color:{color}'>{STATUS_TEXT.get(r.status, r.status)}</span>"
                              f" &nbsp; {Path(r.source).name}")
        c = r.counts()
        self.meta.setText(
            f"{r.strategy}  ·  {M.MEDIA_VERDICT_TEXT.get(r.media_verdict, r.media_verdict)}\n"
            f"Output: {r.output or '(no file written)'}\n"
            f"{c.get(M.V_REMOVED, 0)} removed · {c.get(M.V_EDITED, 0)} edited · {c.get(M.V_ADDED, 0)} added · "
            f"{c.get(M.V_PRESERVED, 0) + c.get(M.V_PROTECTED, 0)} preserved · {c.get(M.V_WARNING, 0)} warnings · "
            f"{c.get(M.V_UNEXPECTED, 0)} unexpected · {c.get(M.V_FAILED, 0)} failed  ·  "
            f"privacy findings {r.findings_before} → {r.findings_after}")
        self.checks.setRowCount(0)
        for chk in r.checks:
            ok = chk["ok"]
            text, col = ("PASS", "#3fb950") if ok else (("FAIL", "#f85149") if ok is False else ("N/A", "#d29922"))
            fill_row(self.checks, [chk["name"], text, chk["detail"]], col, 1)
        lines = [f"⚠ {e}" for e in r.errors] + [f"• {n}" for n in r.notes]
        self.notes.setText("\n".join(lines))
        self.notes.setVisible(bool(lines))
        self.b_restore.setVisible(self._backup(r) is not None)
        self._fill_rows()

    def _fill_rows(self) -> None:
        r = self._report()
        if r is None:
            return
        needle = self.search.text().strip().lower()
        self.rows.setSortingEnabled(False)
        self.rows.setRowCount(0)
        if self.source.currentIndex() == 1:
            for c in r.crosscheck:
                vals = [c["tag"], "", "ExifTool", c["change"], c["before"], "", c["after"], c["change"], ""]
                if needle and needle not in " ".join(str(v) for v in vals).lower():
                    continue
                fill_row(self.rows, vals, {"added": "#58a6ff", "removed": "#f85149", "changed": "#d29922"}[c["change"]], 7)
        else:
            wanted = FILTERS[self.filter.currentIndex()][1]
            for fr in r.results:
                if wanted is not None and fr.status not in wanted:
                    continue
                vals = [fr.name, fr.category, fr.namespace or fr.group, fr.action, fr.original, fr.proposed, fr.actual,
                        fr.status, fr.message]
                if needle and needle not in " ".join(str(v) for v in vals).lower():
                    continue
                fill_row(self.rows, vals, theme.STATUS_COLORS.get(fr.status), 7)
        self.rows.setSortingEnabled(True)

    @staticmethod
    def _backup(r: ProcessReport) -> Optional[Path]:
        for n in r.notes:
            if n.startswith("Backup of the original saved as ") and r.output:
                p = Path(r.output).with_name(n[len("Backup of the original saved as "):])
                return p if p.exists() else None
        return None

    def _restore(self) -> None:
        r = self._report()
        backup = self._backup(r) if r else None
        if backup is None:
            return
        import os
        try:
            os.replace(backup, r.output)
        except OSError as exc:
            error(self, "Restore failed", str(exc))
            return
        r.notes.append("The original file was restored from its backup; the processed version was discarded")
        self._show(0)

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export report", "metaforge_report.html",
                                              "HTML (*.html);;JSON (*.json);;CSV (*.csv);;Text (*.txt)")
        if path:
            try:
                report_mod.export(self.reports, path)
            except OSError as exc:
                error(self, "Export failed", str(exc))

    def _open(self) -> None:
        r = self._report()
        target = Path(r.output).parent if r and r.output else (Path(r.source).parent if r else None)
        if target and target.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


class AddFieldDialog(QDialog):
    def __init__(self, addable: list[tuple[str, str, str]], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add metadata field")
        self.resize(560, 220)
        self.addable = addable
        self.combo = QComboBox()
        for backend, name, text in addable:
            self.combo.addItem(text, (backend, name))
        self.combo.addItem("Custom XMP property (prefix:Name) ...", ("xmp", ""))
        self.combo.addItem("Custom ExifTool tag (Group:Tag) ...", ("exiftool", ""))
        self.combo.currentIndexChanged.connect(self._sync)
        self.name = QLineEdit()
        self.value = QLineEdit()
        self.hint = label("", "muted", wrap=True)
        form = QFormLayout()
        form.addRow("Field", self.combo)
        form.addRow("Name", self.name)
        form.addRow("Value", self.value)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.hint)
        lay.addWidget(bb)
        self._sync()
        self.op: Optional[Operation] = None

    def _sync(self) -> None:
        backend, name = self.combo.currentData()
        self.name.setText(name)
        # names that carry a parameter (chapter time, attachment file name, stream number, free keys) stay editable
        self.name.setReadOnly(bool(name) and backend not in ("mkv", "ogg", "flv"))
        self.hint.setText({"xmp": "Stored as an XMP property. No toolkit signature is added.",
                           "exiftool": "EXIF, GPS and IPTC tags are written by MetaForge's own engine (existing data "
                                       "never moves); other tags use ExifTool with an explicit Group:Tag assignment.",
                           "mkv": "Tag:NAME adds a tag. Chapter:HH:MM:SS.mmm creates a chapter (value = title). "
                                  "Attachment:<file name> attaches a file (value = its path).",
                           "ogg": "Stored as a comment in the comment header. Comment:KEY uses the first stream, "
                                  "Stream2:KEY a specific one.",
                           "flv": "Stored as a key of the onMetaData script tag (onMetaData:<key>).",
                           "box": "Stored as an iTunes-style item in moov/udta/meta/ilst.",
                           "chunk": "Stored as a PNG text chunk.",
                           "ffmeta": "Container tag; requires an FFmpeg stream-copy remux."}.get(backend, ""))

    def _accept(self) -> None:
        backend, _ = self.combo.currentData()
        name = self.name.text().strip()
        if not name or ":" not in name and backend in ("xmp", "exiftool"):
            error(self, "Add field", "Enter a name such as dc:title or IFD0:Artist.")
            return
        self.op = Operation(ADD, value=self.value.text(), name=name, backend=backend)
        self.accept()


class TimezoneDialog(QDialog):
    """Three clearly separated operations on a date value; never confuses display conversion with a time change."""

    def __init__(self, original: str, parent=None, count: int = 1):
        super().__init__(parent)
        self.count = count
        self.setWindowTitle("Date, time and timezone tool" + (f"  ({count} fields)" if count > 1 else ""))
        self.resize(640, 420)
        self.original = original.replace("0 (not set)", "")
        self.result: Optional[str] = None
        self.value = QLineEdit(self.original)
        self.value.textChanged.connect(self._preview)
        self.r_convert = QRadioButton("Convert display timezone  -  same moment, shown in another zone")
        self.r_reinterpret = QRadioButton("Change the timezone, keep the clock digits  -  the actual moment changes")
        self.r_shift = QRadioButton("Shift the timestamp by a duration  -  the actual moment changes")
        self.r_manual = QRadioButton("Just use the value typed above")
        self.r_convert.setChecked(True)
        grp = QButtonGroup(self)
        for r in (self.r_convert, self.r_reinterpret, self.r_shift, self.r_manual):
            grp.addButton(r)
            r.toggled.connect(self._preview)
        zones = timeutil.list_timezones()
        self.target = QComboBox()
        self.assume = QComboBox()
        for cb, default in ((self.target, "Europe/Berlin"), (self.assume, "UTC")):
            cb.setEditable(True)
            cb.addItems(zones)
            cb.setCurrentText(default)
            comp = QCompleter(zones, cb)
            comp.setCaseSensitivity(Qt.CaseInsensitive)
            comp.setFilterMode(Qt.MatchContains)
            cb.setCompleter(comp)
            cb.currentTextChanged.connect(self._preview)
        self.shift = QLineEdit("+01:00:00")
        self.shift.textChanged.connect(self._preview)
        self.keep_offset = QCheckBox("Write the UTC offset into the value (e.g. +02:00)")
        self.keep_offset.setChecked(":" not in self.original[:5])
        self.keep_offset.toggled.connect(self._preview)
        self.propagate = QCheckBox("Also write the matching explicit timezone field (EXIF OffsetTime, "
                                   "OffsetTimeOriginal, OffsetTimeDigitized)")
        self.preview = label("", "h2")
        self.preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.detail = label("", "muted", wrap=True)
        form = QFormLayout()
        form.addRow("Date / time", self.value)
        form.addRow("Target timezone (IANA)", self.target)
        form.addRow("If the value has no offset, read it as", self.assume)
        form.addRow("Shift (+/-HH:MM:SS)", self.shift)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        for r in (self.r_convert, self.r_reinterpret, self.r_shift, self.r_manual):
            lay.addWidget(r)
        lay.addLayout(form)
        lay.addWidget(self.keep_offset)
        lay.addWidget(self.propagate)
        if count > 1:
            lay.addWidget(label(f"The same operation is applied to each of the {count} selected date fields; the "
                                "value above is the first one, as a preview.", "muted", wrap=True))
        lay.addWidget(label("Result", "muted"))
        lay.addWidget(self.preview)
        lay.addWidget(self.detail)
        lay.addStretch(1)
        lay.addWidget(bb)
        self._preview()

    def transform(self, text: str) -> str:
        """Apply the chosen operation to any date value (used for every selected field)."""
        return self._compute(text)

    def _compute(self, text: Optional[str] = None) -> str:
        text = (self.value.text() if text is None else text).strip()
        if self.r_manual.isChecked():
            if self.count > 1:
                return self.value.text().strip()
            timeutil.parse(text)
            return text
        if self.r_convert.isChecked():
            out = timeutil.convert_display(text, self.target.currentText(), self.assume.currentText())
        elif self.r_reinterpret.isChecked():
            out = timeutil.reinterpret(text, self.target.currentText())
        else:
            s = self.shift.text().strip()
            sign = -1 if s.startswith("-") else 1
            parts = [int(p) for p in s.lstrip("+-").split(":")]
            while len(parts) < 3:
                parts.append(0)
            return timeutil.shift(text, sign * (parts[0] * 3600 + parts[1] * 60 + parts[2]))
        if not self.keep_offset.isChecked():
            dt, style = timeutil.parse(out)
            out = timeutil.fmt(dt.replace(tzinfo=None), style)
        return out

    def _preview(self) -> None:
        try:
            out = self._compute()
            self.preview.setText(out)
            try:
                utc = timeutil.to_utc(out, self.target.currentText())
                before = timeutil.to_utc(self.value.text(), self.assume.currentText())
                same = "unchanged" if utc == before else "CHANGED"
                off = timeutil.offset_for(out, self.target.currentText())
                self.detail.setText(f"Moment in UTC: {utc}  ({same}; was {before}).\n"
                                    f"Offset of {self.target.currentText()} at that date: {off} "
                                    "- use it for explicit timezone fields such as EXIF OffsetTimeOriginal.")
            except MetaForgeError:
                self.detail.setText("")
        except (MetaForgeError, ValueError) as exc:
            self.preview.setText("—")
            self.detail.setText(str(exc))

    def _accept(self) -> None:
        try:
            self.result = self._compute()
        except (MetaForgeError, ValueError) as exc:
            error(self, "Invalid date", str(exc))
            return
        self.accept()


class RawXmpDialog(QDialog):
    def __init__(self, xml: str, parent=None, read_only: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Raw XMP packet")
        self.resize(900, 680)
        self.edit = QPlainTextEdit(xml)
        self.edit.setFont(mono_font())
        self.edit.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.edit.setReadOnly(read_only)
        self.msg = label("XML is validated before it is accepted. DTDs and entities are refused.", "muted")
        self.xml: Optional[str] = None
        lay = QVBoxLayout(self)
        lay.addWidget(self.edit, 1)
        lay.addWidget(self.msg)
        buttons = [button("Validate", self._validate), None]
        if not read_only:
            buttons.append(button("Use this XML", self._accept, "primary"))
        buttons.append(button("Close", self.reject))
        lay.addLayout(hrow(*buttons))

    def _validate(self) -> bool:
        err = XmpPacket.validate(self.edit.toPlainText())
        self.msg.setText("Valid XMP packet." if err is None else f"Invalid: {err}")
        return err is None

    def _accept(self) -> None:
        if self._validate():
            self.xml = self.edit.toPlainText()
            self.accept()


class PlanDialog(QDialog):
    """Shows the proposed changes of a preset before anything is written."""

    def __init__(self, title: str, rows: list[dict], info: str = "", parent=None, confirm: bool = True):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(900, 560)
        t = table(["Action", "Field", "Type", "Original value", "Proposed value"])
        for c, w in enumerate((80, 300, 100, 220)):
            t.horizontalHeader().resizeSection(c, w)
        for r in rows:
            col = {"remove": "#f85149", "edit": "#58a6ff", "add": "#58a6ff"}.get(r["action"])
            fill_row(t, [r["action"], r["name"], r["group"], r["original"], r["proposed"]], col, 0)
        lay = QVBoxLayout(self)
        lay.addWidget(label(f"{len(rows)} proposed change(s)", "h2"))
        if info:
            lay.addWidget(label(info, "muted", wrap=True))
        lay.addWidget(t, 1)
        bb = QDialogButtonBox((QDialogButtonBox.Ok | QDialogButtonBox.Cancel) if confirm else QDialogButtonBox.Close)
        if confirm:
            bb.button(QDialogButtonBox.Ok).setText("Apply")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
