"""Searchable, groupable metadata table used by the Inspect, Selective Clean and Editor pages."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QModelIndex, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import (QAction, QBrush, QColor, QGuiApplication, QKeySequence, QShortcut, QStandardItem,
                           QStandardItemModel, QUndoCommand, QUndoStack)
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QHeaderView, QLineEdit, QMenu, QMessageBox,
                               QStyledItemDelegate, QTreeView, QVBoxLayout, QWidget)

from app.core import classify
from app.core import models as M
from app.core.models import EDIT, KEEP, REMOVE, Inspection, MetaField, Operation, ProcessReport
from app.ui import theme
from app.ui.common import hrow

COLS = ["Metadata field", "Current value", "Category", "Editable", "Action", "New value", "Verification"]
C_NAME, C_VALUE, C_CAT, C_EDITABLE, C_ACTION, C_NEW, C_STATUS = range(7)
FID = Qt.UserRole + 1
ACTION_LABEL = {KEEP: "Keep", REMOVE: "Remove", EDIT: "Edit"}


class _Proxy(QSortFilterProxyModel):
    def __init__(self, table: "FieldTable"):
        super().__init__()
        self.table = table
        self.setRecursiveFilteringEnabled(True)
        self.setSortCaseSensitivity(Qt.CaseInsensitive)
        self.text = ""
        self.group = ""
        self.sens = ""
        self.action = ""
        self.category = ""

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:
        if not parent.isValid():
            return False                      # group rows appear only when a child matches
        idx = self.sourceModel().index(row, 0, parent)
        f = self.table.fields.get(idx.data(FID))
        if f is None:
            return False
        if self.group and f.group != self.group:
            return False
        if self.sens and f.sensitivity != self.sens:
            return False
        if self.category and f.category != self.category:
            return False
        if self.action:
            act = self.table.pending.get(f.id, (KEEP,))[0]
            if self.action == "protected":
                if not f.protected:
                    return False
            elif self.action == "changed":
                if act == KEEP:
                    return False
            elif act != self.action or (self.action == KEEP and f.protected):
                return False
        if self.text:
            t = self.text
            if t not in f.name.lower() and t not in (f.value or "").lower() and t not in f.namespace.lower():
                new = self.table.pending.get(f.id, (KEEP, ""))[1] or ""
                if t not in new.lower():
                    return False
        return True

    def lessThan(self, a: QModelIndex, b: QModelIndex) -> bool:
        if not a.parent().isValid():          # keep groups in discovery order
            return a.row() < b.row() if self.sortOrder() == Qt.AscendingOrder else a.row() > b.row()
        return super().lessThan(a, b)


class _Delegate(QStyledItemDelegate):
    def __init__(self, table: "FieldTable"):
        super().__init__(table)
        self.table = table

    def createEditor(self, parent, option, index):
        fid = index.sibling(index.row(), 0).data(FID)
        f = self.table.fields.get(fid)
        if f is None or f.protected or self.table.mode == "view":
            return None
        if index.column() == C_ACTION:
            cb = QComboBox(parent)
            cb.addItem("Keep", KEEP)
            if f.removable:
                cb.addItem("Remove", REMOVE)
            if f.editable and self.table.mode == "edit":
                cb.addItem("Edit", EDIT)
            cb.addItem("Reset to original", "reset")
            cb.activated.connect(lambda _i, e=cb: self.commitData.emit(e))
            return cb
        if index.column() == C_NEW and f.editable and self.table.mode == "edit" and f.datatype != "xml":
            return QLineEdit(parent)
        return None

    def setEditorData(self, editor, index):
        fid = index.sibling(index.row(), 0).data(FID)
        act, val, _ = self.table.pending.get(fid, (KEEP, "", False))
        if isinstance(editor, QComboBox):
            i = editor.findData(act)
            editor.setCurrentIndex(max(i, 0))
        else:
            editor.setText(val if act == EDIT else self.table.fields[fid].value)

    def setModelData(self, editor, model, index):
        fid = index.sibling(index.row(), 0).data(FID)
        if isinstance(editor, QComboBox):
            act = editor.currentData()
            if act == "reset":
                act = KEEP
            if act == EDIT:
                cur = self.table.pending.get(fid, (KEEP, "", False))
                self.table.set_action([fid], EDIT, cur[1] if cur[0] == EDIT else self.table.fields[fid].value)
            else:
                self.table.set_action([fid], act)
        else:
            text = editor.text()
            if text == self.table.fields[fid].value:
                self.table.set_action([fid], KEEP)
            else:
                self.table.set_action([fid], EDIT, text)


class _Change(QUndoCommand):
    def __init__(self, table: "FieldTable", before: dict, after: dict, text: str):
        super().__init__(text)
        self.table, self.before, self.after = table, before, after

    def _apply(self, state: dict) -> None:
        for fid, val in state.items():
            if val is None:
                self.table.pending.pop(fid, None)
            else:
                self.table.pending[fid] = val
        self.table.refresh_rows(list(state))

    def redo(self) -> None:
        self._apply(self.after)

    def undo(self) -> None:
        self._apply(self.before)


class FieldTable(QWidget):
    changed = Signal()

    def __init__(self, mode: str = "view"):
        super().__init__()
        self.mode = mode                         # view | select | edit
        self.fields: dict[str, MetaField] = {}
        self.pending: dict[str, tuple] = {}      # fid -> (action, value, explicit)
        self.rows: dict[str, list[QStandardItem]] = {}
        self.undo_stack = QUndoStack(self)
        self.model = QStandardItemModel(0, len(COLS))
        self.model.setHorizontalHeaderLabels(COLS)
        self.proxy = _Proxy(self)
        self.proxy.setSourceModel(self.model)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search fields and values  (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.cb_group = QComboBox()
        self.cb_cat = QComboBox()
        self.cb_sens = QComboBox()
        self.cb_action = QComboBox()
        for cb, items in ((self.cb_sens, [("Any sensitivity", ""), ("High", "high"), ("Medium", "medium"),
                                          ("Low", "low"), ("None", "none")]),
                          (self.cb_action, [("Any action", ""), ("Changed", "changed"), ("Keep", KEEP),
                                            ("Remove", REMOVE), ("Edit", EDIT), ("Protected", "protected")])):
            for text, data in items:
                cb.addItem(text, data)
        for cb, width in ((self.cb_group, 150), (self.cb_cat, 190), (self.cb_sens, 140), (self.cb_action, 120)):
            cb.setMinimumWidth(width)
            cb.currentIndexChanged.connect(self._filter)

        self.view = QTreeView()
        self.view.setModel(self.proxy)
        self.view.setAlternatingRowColors(True)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setUniformRowHeights(True)
        self.view.setSortingEnabled(True)
        self.view.sortByColumn(-1, Qt.AscendingOrder)
        self.view.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.view.setItemDelegate(_Delegate(self))
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._menu)
        self.view.setTextElideMode(Qt.ElideRight)
        hdr = self.view.header()
        hdr.setStretchLastSection(True)
        hdr.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for col, w in ((C_NAME, 300), (C_VALUE, 300), (C_CAT, 150), (C_EDITABLE, 120), (C_ACTION, 90), (C_NEW, 200)):
            hdr.resizeSection(col, w)
        if mode == "view":
            for col in (C_ACTION, C_NEW, C_STATUS):
                self.view.setColumnHidden(col, True)
            self.cb_action.hide()
        elif mode == "select":
            self.view.setColumnHidden(C_NEW, True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(hrow(self.search, self.cb_group, self.cb_cat, self.cb_sens, self.cb_action))
        lay.addWidget(self.view, 1)

        QShortcut(QKeySequence.Find, self, activated=lambda: (self.search.setFocus(), self.search.selectAll()))
        QShortcut(QKeySequence.Copy, self.view, activated=self.copy_values, context=Qt.WidgetShortcut)
        if mode != "view":
            QShortcut(QKeySequence(Qt.Key_Delete), self.view, activated=lambda: self.act_on_selection(REMOVE),
                      context=Qt.WidgetShortcut)
            QShortcut(QKeySequence("K"), self.view, activated=lambda: self.act_on_selection(KEEP),
                      context=Qt.WidgetShortcut)
            QShortcut(QKeySequence.Undo, self, activated=self.undo_stack.undo)
            QShortcut(QKeySequence.Redo, self, activated=self.undo_stack.redo)

    # ----------------------------------------------------------------- loading
    def set_inspection(self, insp: Optional[Inspection], hide_info: bool = False) -> None:
        self.model.removeRows(0, self.model.rowCount())
        self.fields.clear()
        self.rows.clear()
        self.pending.clear()
        self.undo_stack.clear()
        for cb, first in ((self.cb_group, "All types"), (self.cb_cat, "All categories")):
            cb.blockSignals(True)
            cb.clear()
            cb.addItem(first, "")
        if insp is not None:
            groups: dict[str, QStandardItem] = {}
            cats: set[str] = set()
            for f in insp.fields:
                if hide_info and f.backend == "exiftool" and f.group in ("File", "Composite", "ExifTool"):
                    continue
                self.fields[f.id] = f
                cats.add(f.category)
                parent = groups.get(f.group)
                if parent is None:
                    parent = QStandardItem(f.group or "Other")
                    parent.setEditable(False)
                    font = parent.font()
                    font.setBold(True)
                    parent.setFont(font)
                    filler = [QStandardItem("") for _ in range(len(COLS) - 1)]
                    for it in filler:
                        it.setEditable(False)
                    self.model.appendRow([parent] + filler)
                    groups[f.group] = parent
                    self.cb_group.addItem(f.group or "Other", f.group)
                items = [QStandardItem("") for _ in COLS]
                items[C_NAME].setData(f.id, FID)
                for i, it in enumerate(items):
                    it.setEditable(i in (C_ACTION, C_NEW))
                parent.appendRow(items)
                self.rows[f.id] = items
                self._paint(f.id)
            for name, item in groups.items():
                item.setText(f"{name or 'Other'}  ({item.rowCount()})")
            for c in sorted(cats):
                self.cb_cat.addItem(classify.CATEGORY_LABELS.get(c, c), c)
        for cb in (self.cb_group, self.cb_cat):
            cb.blockSignals(False)
        self._filter()
        self.view.expandAll()
        self.changed.emit()

    def _paint(self, fid: str) -> None:
        f = self.fields[fid]
        it = self.rows[fid]
        pal = theme.palette()
        act, val, _ = self.pending.get(fid, (KEEP, "", False))
        value = f.value if len(f.value) <= 400 else f.value[:400] + " ..."
        it[C_NAME].setText(f.name)
        it[C_VALUE].setText(value.replace("\n", " "))
        tip = f"{f.name}\n\n{f.value[:3000]}\n\nLocation: {f.location or '-'}"
        if f.namespace:
            tip += f"\nNamespace: {f.namespace}"
        if f.offset is not None:
            tip += f"\nOffset: {f.offset}  Size: {f.size}"
        if f.note:
            tip += f"\n\n{f.note}"
        it[C_NAME].setToolTip(tip)
        it[C_VALUE].setToolTip(tip)
        it[C_CAT].setText(classify.CATEGORY_LABELS.get(f.category, f.category))
        it[C_CAT].setToolTip(f"Privacy sensitivity: {f.sensitivity}")
        it[C_CAT].setForeground(QBrush(QColor(theme.SENS_COLORS.get(f.sensitivity, pal["muted"]))
                                       if f.sensitivity in ("high", "medium") else QColor(pal["text"])))
        if f.protected:
            it[C_EDITABLE].setText("Protected")
            it[C_ACTION].setText("Protected")
        else:
            caps = [c for c, ok in (("Edit", f.editable), ("Remove", f.removable)) if ok]
            it[C_EDITABLE].setText(" · ".join(caps) if caps else "No")
            it[C_ACTION].setText(ACTION_LABEL.get(act, act))
        it[C_NEW].setText(val if act == EDIT and f.datatype != "xml" else ("(raw XML)" if act == EDIT else ""))
        color = {REMOVE: theme.STATUS_COLORS[M.V_REMOVED], EDIT: theme.STATUS_COLORS[M.V_EDITED]}.get(act)
        muted = QColor(pal["muted"])
        for col in (C_NAME, C_VALUE, C_EDITABLE):
            it[col].setForeground(QBrush(muted if f.protected else QColor(pal["text"])))
        it[C_ACTION].setForeground(QBrush(QColor(color) if color else muted))
        font = it[C_VALUE].font()
        font.setStrikeOut(act == REMOVE)
        it[C_VALUE].setFont(font)
        if f.rendering_critical:
            it[C_EDITABLE].setToolTip("Rendering-critical: removing this can change how the media looks")
        elif f.stream_level:
            it[C_EDITABLE].setText(it[C_EDITABLE].text() + " (advanced)")
            it[C_EDITABLE].setToolTip("Stored inside the encoded stream: changed in place, only on explicit request")

    def refresh_rows(self, fids: list[str]) -> None:
        for fid in fids:
            if fid in self.rows:
                self._paint(fid)
        if self.proxy.action:
            self.proxy.invalidate()
        self.changed.emit()

    def repaint_all(self) -> None:
        for fid in self.rows:
            self._paint(fid)

    # ---------------------------------------------------------------- filtering
    def _filter(self) -> None:
        self.proxy.text = self.search.text().strip().lower()
        self.proxy.group = self.cb_group.currentData() or ""
        self.proxy.category = self.cb_cat.currentData() or ""
        self.proxy.sens = self.cb_sens.currentData() or ""
        self.proxy.action = self.cb_action.currentData() or ""
        self.proxy.invalidate()
        self.view.expandAll()

    def visible_ids(self) -> list[str]:
        out = []
        for r in range(self.proxy.rowCount()):
            g = self.proxy.index(r, 0)
            for c in range(self.proxy.rowCount(g)):
                out.append(self.proxy.index(c, 0, g).data(FID))
        return [x for x in out if x]

    def selected_ids(self) -> list[str]:
        out: list[str] = []
        for idx in self.view.selectionModel().selectedRows(0):
            fid = idx.data(FID)
            if fid:
                out.append(fid)
            else:                              # a group row: all of its visible children
                for c in range(self.proxy.rowCount(idx)):
                    out.append(self.proxy.index(c, 0, idx).data(FID))
        return list(dict.fromkeys(x for x in out if x))

    # ------------------------------------------------------------------ actions
    def set_action(self, fids: list[str], action: str, value: str = "", explicit: Optional[bool] = None,
                   text: str = "", confirm_rendering: bool = True) -> int:
        """Set the pending action of several fields (undoable). Returns how many were changed."""
        before, after = {}, {}
        critical = []
        for fid in fids:
            f = self.fields.get(fid)
            if f is None or f.protected:
                continue
            if action == REMOVE and not f.removable:
                continue
            if action == EDIT and (not f.editable or self.mode != "edit"):
                continue
            if (action == REMOVE and f.rendering_critical) or (action != KEEP and f.stream_level):
                critical.append(fid)
            new = None if action == KEEP else (action, value if action == EDIT else "",
                                               bool(explicit) or f.rendering_critical or f.stream_level)
            old = self.pending.get(fid)
            if old != new:
                before[fid], after[fid] = old, new
        if critical and confirm_rendering:
            names = "\n".join("  - " + self.fields[c].name for c in critical[:8])
            ok = QMessageBox.question(
                self, "Advanced fields",
                "These fields need an explicit decision:\n\n"
                " - rendering-critical data (colour profile, orientation, gamma ...): removing it can visibly "
                "change the picture\n"
                " - bitstream-level data (encoder information inside the video stream): it is overwritten in "
                "place, which changes the encoded bytes but not the decoded picture\n\n"
                f"{names}\n\nApply the change to them?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes
            if not ok:
                for c in critical:
                    before.pop(c, None)
                    after.pop(c, None)
        if after:
            self.undo_stack.push(_Change(self, before, after, text or f"{ACTION_LABEL.get(action, action)} "
                                                                       f"{len(after)} field(s)"))
        return len(after)

    def act_on_selection(self, action: str) -> None:
        self.set_action(self.selected_ids(), action)

    def bulk(self, what: str) -> None:
        ids = self.visible_ids()
        if what == "keep_all":
            self.set_action(list(self.pending), KEEP, text="Keep all")
        elif what == "remove_all":
            safe = [i for i in ids if not (self.fields[i].rendering_critical or self.fields[i].stream_level)]
            self.set_action(safe, REMOVE, text="Remove all removable")
        elif what == "invert":
            before, after = {}, {}
            for fid in ids:
                f = self.fields[fid]
                if f.protected or not f.removable or f.rendering_critical or f.stream_level:
                    continue
                old = self.pending.get(fid)
                new = None if old and old[0] == REMOVE else (REMOVE, "", False)
                if old and old[0] == EDIT:
                    continue
                before[fid], after[fid] = old, new
            if after:
                self.undo_stack.push(_Change(self, before, after, "Invert selection"))

    def set_category(self, category: str, action: str) -> None:
        ids = [fid for fid, f in self.fields.items() if f.category == category
               and not (f.rendering_critical or f.stream_level)]
        self.set_action(ids, action, text=f"{ACTION_LABEL[action]} category")

    def apply_plan(self, ops: list[Operation], text: str = "Apply preset") -> None:
        before = {fid: v for fid, v in self.pending.items()}
        after: dict = {fid: None for fid in self.pending}
        for op in ops:
            if op.field_id in self.fields and op.action in (REMOVE, EDIT):
                if op.action == EDIT and self.mode != "edit":
                    continue
                after[op.field_id] = (op.action, op.value, op.explicit)
                before.setdefault(op.field_id, None)
        self.undo_stack.push(_Change(self, before, after, text))

    def operations(self) -> list[Operation]:
        return [Operation(act, fid, val, explicit=exp) for fid, (act, val, exp) in self.pending.items()]

    def counts(self) -> dict[str, int]:
        out = {REMOVE: 0, EDIT: 0}
        for act, _v, _e in self.pending.values():
            out[act] = out.get(act, 0) + 1
        return out

    def set_results(self, report: Optional[ProcessReport]) -> None:
        for items in self.rows.values():
            items[C_STATUS].setText("")
        if report is None:
            return
        for r in report.results:
            items = self.rows.get(r.field_id)
            if items:
                items[C_STATUS].setText(r.status + (f" - {r.message}" if r.message else ""))
                items[C_STATUS].setForeground(QBrush(QColor(theme.STATUS_COLORS.get(r.status, "#8b949e"))))

    # -------------------------------------------------------------------- menus
    def copy_values(self) -> None:
        ids = self.selected_ids()
        text = "\n".join(f"{self.fields[i].name}\t{self.fields[i].value}" for i in ids) if len(ids) != 1 \
            else self.fields[ids[0]].value
        QGuiApplication.clipboard().setText(text)

    def _menu(self, pos) -> None:
        ids = self.selected_ids()
        if not ids:
            return
        menu = QMenu(self)
        if self.mode != "view":
            for text, act in (("Keep", KEEP), ("Remove", REMOVE)):
                a = QAction(f"{text}  ({len(ids)})", menu)
                a.triggered.connect(lambda _=False, x=act: self.set_action(ids, x))
                menu.addAction(a)
            a = QAction("Reset to original", menu)
            a.triggered.connect(lambda: self.set_action(ids, KEEP))
            menu.addAction(a)
            f0 = self.fields[ids[0]]
            label_cat = classify.CATEGORY_LABELS.get(f0.category, f0.category)
            sub = menu.addMenu(f"Category: {label_cat}")
            a = sub.addAction("Remove entire category")
            a.triggered.connect(lambda: self.set_category(f0.category, REMOVE))
            a = sub.addAction("Keep entire category")
            a.triggered.connect(lambda: self.set_category(f0.category, KEEP))
            menu.addSeparator()
        a = QAction("Copy value", menu)
        a.triggered.connect(self.copy_values)
        menu.addAction(a)
        a = QAction("Copy field name", menu)
        a.triggered.connect(lambda: QGuiApplication.clipboard().setText("\n".join(self.fields[i].name for i in ids)))
        menu.addAction(a)
        menu.exec(self.view.viewport().mapToGlobal(pos))
