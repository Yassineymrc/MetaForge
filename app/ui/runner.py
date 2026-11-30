"""Runs one processing job in the background with a cancellable progress dialog, then shows the results."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QMessageBox, QProgressDialog

from app.core import engine
from app.core import models as M
from app.core.models import Operation, ProcessReport
from app.formats import registry
from app.formats.generic import RemuxAdapter
from app.ui.common import AppState, confirm, run_async
from app.ui.dialogs import ResultDialog


class _Bridge(QObject):
    progress = Signal(str, object)


def run_processing(parent, state: AppState, path: str, ops: list[Operation], preset_name: str = "",
                   on_finished: Optional[Callable[[ProcessReport], None]] = None, suffix: Optional[str] = None) -> None:
    if not ops:
        QMessageBox.information(parent, "Nothing to do", "No changes are selected for this file.")
        return
    out_opts = state.output_options()
    if suffix is not None and not out_opts.overwrite_original:
        out_opts.suffix = suffix
    allow_remux = bool(state.settings.get("allow_remux"))
    adapter = registry.adapter_for(path)
    if isinstance(adapter, RemuxAdapter) and not allow_remux:
        if not confirm(parent, "FFmpeg remux required",
                       "This container has no in-place metadata writer. The change requires an FFmpeg stream-copy "
                       "remux: video and audio are copied bit-for-bit (never re-encoded), but the container is "
                       "rebuilt, so its layout and muxer identification can differ from the original.\n\n"
                       "Allow a lossless remux for this file?"):
            return
        allow_remux = True
    if out_opts.overwrite_original:
        if not confirm(parent, "Overwrite the original file?",
                       f"'{Path(path).name}' will be REPLACED by the processed version after it has been verified."
                       + ("\nA backup copy will be kept next to it." if out_opts.backup_on_overwrite else
                          "\nNo backup will be kept.") + "\n\nContinue?"):
            return

    dlg = QProgressDialog("Preparing ...", "Cancel", 0, 0, parent)
    dlg.setWindowTitle(f"Processing {Path(path).name}")
    dlg.setWindowModality(Qt.WindowModal)
    dlg.setMinimumDuration(0)
    dlg.setMinimumWidth(460)
    dlg.setAutoClose(False)
    dlg.setAutoReset(False)
    cancelled = {"v": False}
    dlg.canceled.connect(lambda: cancelled.__setitem__("v", True))
    bridge = _Bridge(parent)

    def show_progress(stage: str, fraction) -> None:
        dlg.setLabelText(stage)
        if fraction is None:
            dlg.setRange(0, 0)
        else:
            dlg.setRange(0, 1000)
            dlg.setValue(int(fraction * 1000))
    bridge.progress.connect(show_progress)
    ctx = state.context(cancel=lambda: cancelled["v"], progress=lambda s, f=None: bridge.progress.emit(s, f))
    ctx.allow_remux = allow_remux

    def work() -> ProcessReport:
        return engine.process_file(path, ops, out_opts, ctx, preset_name=preset_name)

    def done(report: ProcessReport) -> None:
        dlg.close()
        bridge.deleteLater()
        if report.status != M.S_CANCELLED:
            try:
                state.history.add(report, store_paths=bool(state.settings.get("history_store_paths")))
                state.historyChanged.emit()
            except Exception as exc:        # the result itself is unaffected; say that it was not recorded
                state.status.emit(f"The result could not be written to the processing history: {exc}")
        if on_finished:
            on_finished(report)
        state.status.emit(f"{Path(path).name}: {report.status}")
        ResultDialog([report], parent).exec()

    def failed(msg: str) -> None:
        dlg.close()
        QMessageBox.critical(parent, "Processing failed", msg)

    run_async(work, on_done=done, on_error=failed)
    dlg.show()
