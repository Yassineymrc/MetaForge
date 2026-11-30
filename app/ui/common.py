"""Shared UI infrastructure: application state, background tasks, small widgets."""
from __future__ import annotations

import traceback
from collections import deque
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

from app.batch.queue import collect_files
from app.core import engine
from app.core.models import Context, Inspection, MetaForgeError
from app.core.output import OutputOptions
from app.core.settings import Settings
from app.formats import registry
from app.models.history import History
from app.presets.manager import PresetManager


# ----------------------------------------------------------------------------- tasks
class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(str, object)


class Task(QRunnable):
    def __init__(self, fn: Callable, *args, **kwargs):
        super().__init__()
        self.fn, self.args, self.kwargs = fn, args, kwargs
        self.signals = _Signals()
        self.cancelled = False
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            result = self.fn(*self.args, **self.kwargs)
        except MetaForgeError as exc:
            self.signals.failed.emit(str(exc))
        except Exception as exc:      # shown to the user instead of crashing the UI
            traceback.print_exc()
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.signals.done.emit(result)


# keep recent tasks referenced until their queued signals have certainly been delivered
_live: "deque[Task]" = deque(maxlen=128)


def run_async(fn: Callable, *args, on_done: Optional[Callable] = None, on_error: Optional[Callable] = None,
              **kwargs) -> Task:
    task = Task(fn, *args, **kwargs)
    if on_done:
        task.signals.done.connect(on_done)
    if on_error:
        task.signals.failed.connect(on_error)
    _live.append(task)
    QThreadPool.globalInstance().start(task)
    return task


def os_environ_has_ffmpeg() -> bool:
    import os
    return bool(os.environ.get("METAFORGE_FFMPEG_DIR"))


# ----------------------------------------------------------------------------- state
class AppState(QObject):
    filesChanged = Signal()
    currentChanged = Signal(str)
    inspected = Signal(str)
    inspectFailed = Signal(str, str)
    status = Signal(str)
    navigate = Signal(str)
    themeChanged = Signal(str)
    presetsChanged = Signal()
    historyChanged = Signal()

    def __init__(self):
        super().__init__()
        self.settings = Settings()
        from app.utilities import tools
        if not os_environ_has_ffmpeg():
            tools.set_ffmpeg_dir(self.settings.get("ffmpeg_dir") or None)
        self.presets = PresetManager()
        self.history = History()
        self.files: list[str] = []
        self.current: Optional[str] = None
        self.inspections: dict[str, Inspection] = {}
        self.errors: dict[str, str] = {}
        self.structure_root = ""

    # -- files
    def add_paths(self, paths: list[str]) -> None:
        found, skipped = collect_files(paths, recursive=bool(self.settings.get("scan_subfolders")))
        new = [f for f in found if f not in self.files]
        self.files += new
        dirs = [p for p in paths if Path(p).is_dir()]
        if dirs:
            self.structure_root = dirs[0]
        for f in new[:5]:
            self.settings.add_recent(f)
        msg = f"Added {len(new)} file(s)"
        if skipped:
            msg += f", skipped {len(skipped)} unsupported"
        self.status.emit(msg)
        self.filesChanged.emit()
        if new and (self.current is None or len(new) == 1):
            self.set_current(new[0])
        for f in new[:60]:                  # fill in field / finding counts in the background
            if f != self.current:
                self.ensure_inspection(f, quiet=True)

    def remove_file(self, path: str) -> None:
        if path in self.files:
            self.files.remove(path)
            self.inspections.pop(path, None)
            if self.current == path:
                self.current = self.files[0] if self.files else None
                self.currentChanged.emit(self.current or "")
            self.filesChanged.emit()

    def clear_files(self) -> None:
        self.files.clear()
        self.inspections.clear()
        self.current = None
        self.filesChanged.emit()
        self.currentChanged.emit("")

    def set_current(self, path: Optional[str]) -> None:
        if path and path not in self.files:
            self.files.append(path)
            self.filesChanged.emit()
        self.current = path
        self.currentChanged.emit(path or "")
        if path:
            self.ensure_inspection(path)

    def ensure_inspection(self, path: str, force: bool = False, quiet: bool = False) -> None:
        if not force and path in self.inspections:
            self.inspected.emit(path)
            return

        def work() -> Inspection:
            return engine.inspect_file(path, Context(), use_cache=not force)

        def done(insp: Inspection) -> None:
            self.inspections[path] = insp
            self.errors.pop(path, None)
            self.inspected.emit(path)

        def failed(msg: str) -> None:
            self.errors[path] = msg
            self.inspections.pop(path, None)
            self.inspectFailed.emit(path, msg)

        if not quiet:
            self.status.emit(f"Inspecting {Path(path).name} ...")
        run_async(work, on_done=done, on_error=failed)

    def inspection(self, path: Optional[str] = None) -> Optional[Inspection]:
        return self.inspections.get(path or self.current or "")

    # -- options
    def output_options(self) -> OutputOptions:
        o = OutputOptions.from_settings(self.settings)
        o.structure_root = self.structure_root
        return o

    def context(self, **kw) -> Context:
        return Context(allow_remux=bool(self.settings.get("allow_remux")),
                       full_decode_check=bool(self.settings.get("full_decode_check")),
                       compact_tracks=bool(self.settings.get("compact_tracks")),
                       decode_check_limit=int(self.settings.get("decode_check_limit_mb")) * 1024 * 1024, **kw)


# --------------------------------------------------------------------------- widgets
def label(text: str = "", name: str = "", wrap: bool = False) -> QLabel:
    lb = QLabel(text)
    if name:
        lb.setObjectName(name)
    lb.setWordWrap(wrap)
    if name == "muted":
        lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lb


def button(text: str, slot: Optional[Callable] = None, name: str = "", tip: str = "") -> QPushButton:
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    if tip:
        b.setToolTip(tip)
    if slot:
        b.clicked.connect(lambda _=False: slot())
    b.setCursor(Qt.PointingHandCursor)
    return b


def card() -> QFrame:
    f = QFrame()
    f.setObjectName("card")
    return f


def hrow(*widgets, spacing: int = 8, stretch_last: bool = False) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(spacing)
    for w in widgets:
        if w is None:
            row.addStretch(1)
        elif isinstance(w, QWidget):
            row.addWidget(w)
        else:
            row.addLayout(w)
    return row


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def pick_files(parent) -> list[str]:
    files, _ = QFileDialog.getOpenFileNames(parent, "Add media files", "", registry.file_dialog_filter())
    return files


def pick_folder(parent, title: str = "Choose a folder") -> str:
    return QFileDialog.getExistingDirectory(parent, title)


def error(parent, title: str, text: str) -> None:
    QMessageBox.warning(parent, title, text)


def confirm(parent, title: str, text: str) -> bool:
    return QMessageBox.question(parent, title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes


def make_preview(path: str, max_side: int = 420) -> Optional[QImage]:
    """Small preview image (runs in a worker thread). Returns None when no preview is possible."""
    import os
    import tempfile
    adapter = registry.adapter_for(path)
    if adapter is None:
        return None
    if adapter.kind == "image":
        try:
            from PIL import Image
            with Image.open(path) as im:
                im.thumbnail((max_side, max_side))
                rgba = im.convert("RGBA")
                return QImage(rgba.tobytes("raw", "RGBA"), rgba.width, rgba.height, QImage.Format_RGBA8888).copy()
        except Exception:
            pass            # not a Pillow format: fall through to FFmpeg and embedded previews
    from app.inspectors import exiftool, ffprobe
    fd, tmp = tempfile.mkstemp(suffix=".png", prefix="mf_prev_")
    os.close(fd)
    try:
        seeks = (1.0, 0.0) if adapter.kind == "video" else (0.0,)
        for seek in seeks:
            if ffprobe.extract_frame(path, tmp, max_side, seek=seek):
                img = QImage(tmp)
                if not img.isNull():
                    return img.copy()
        if adapter.kind == "image" and exiftool.available():        # RAW files: use the embedded preview
            for tag in ("-PreviewImage", "-JpgFromRaw", "-OtherImage", "-ThumbnailImage"):
                try:
                    data = exiftool._run(["-b", tag, tools_safe(path)], timeout=60).stdout
                except Exception:
                    data = b""
                img = QImage.fromData(data) if data else QImage()
                if not img.isNull():
                    return img.scaled(max_side, max_side, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return None


def tools_safe(path: str) -> str:
    from app.utilities import tools
    return tools.safe_path(path)


class FileBar(QWidget):
    """Header row shown on the single-file pages: current file selector and quick actions."""

    def __init__(self, state: AppState, title: str, subtitle: str = ""):
        super().__init__()
        from PySide6.QtWidgets import QComboBox
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(label(title, "h1"))
        if subtitle:
            lay.addWidget(label(subtitle, "muted", wrap=True))
        self.combo = QComboBox()
        self.combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.combo.setMinimumWidth(240)
        self.combo.activated.connect(self._picked)
        self.info = label("", "muted")
        lay.addLayout(hrow(self.combo, button("Add files", self._add), button("Re-inspect", self._refresh,
                                                                               tip="Read the file again from disk")))
        lay.addWidget(self.info)
        state.filesChanged.connect(self.reload)
        state.currentChanged.connect(lambda _p: self.reload())
        state.inspected.connect(lambda _p: self._update_info())
        state.inspectFailed.connect(lambda _p, _m: self._update_info())
        self.reload()

    def reload(self) -> None:
        self.combo.blockSignals(True)
        self.combo.clear()
        for f in self.state.files:
            self.combo.addItem(Path(f).name, f)
            self.combo.setItemData(self.combo.count() - 1, f, Qt.ToolTipRole)
        if self.state.current in self.state.files:
            self.combo.setCurrentIndex(self.state.files.index(self.state.current))
        self.combo.blockSignals(False)
        self._update_info()

    def _update_info(self) -> None:
        cur = self.state.current
        if not cur:
            self.info.setText("No file selected. Add files here or drop them anywhere on the window.")
            return
        insp = self.state.inspection()
        if cur in self.state.errors:
            self.info.setText(f"Cannot inspect this file: {self.state.errors[cur]}")
        elif insp is None:
            self.info.setText("Inspecting ...")
        else:
            high = sum(1 for f in insp.findings if f.severity == "high")
            self.info.setText(f"{insp.format} · {human_size(insp.size)} · {len(insp.fields)} fields · "
                              f"{len(insp.findings)} privacy finding(s), {high} high · {insp.adapter}")

    def _picked(self, idx: int) -> None:
        self.state.set_current(self.combo.itemData(idx))

    def _add(self) -> None:
        files = pick_files(self)
        if files:
            self.state.add_paths(files)
            self.state.set_current(files[0])

    def _refresh(self) -> None:
        if self.state.current:
            engine.invalidate(self.state.current)
            self.state.ensure_inspection(self.state.current, force=True)
