"""MetaForge desktop application entry point and main window."""
from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QListWidget, QListWidgetItem, QMainWindow, QStackedWidget,
                               QVBoxLayout, QWidget)

from app import APP_NAME, __version__
from app.core.output import cleanup_stale_temp
from app.ui import theme
from app.ui.common import AppState, label
from app.ui.pages_main import DashboardPage, InspectPage, WorkPage
from app.ui.pages_more import AboutPage, BatchPage, HistoryPage, PresetsPage, SettingsPage
from app.utilities import tools

NAV = [("Dashboard", "dashboard"), ("Inspect", "inspect"), ("Deep Clean", "clean"), ("Selective Clean", "select"),
       ("Metadata Editor", "edit"), ("Batch Processing", "batch"), ("Presets", "presets"),
       ("Processing History", "history"), ("Settings", "settings"), ("About", "about")]


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.state = AppState()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(theme.app_icon())
        self.resize(1400, 860)
        self.setMinimumSize(1000, 640)
        self.setAcceptDrops(True)

        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(214)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(0, 14, 0, 10)
        brand = label(f"  {APP_NAME}", "brand")
        sl.addWidget(brand)
        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setIconSize(QSize(18, 18))
        self.nav.setFocusPolicy(Qt.NoFocus)
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sl.addWidget(self.nav, 1)
        ver = label(f"   v{__version__} · offline", "muted")
        sl.addWidget(ver)

        self.stack = QStackedWidget()
        self.batch = BatchPage(self.state)
        self.pages = {
            "Dashboard": DashboardPage(self.state), "Inspect": InspectPage(self.state),
            "Deep Clean": WorkPage(self.state, "deep"), "Selective Clean": WorkPage(self.state, "select"),
            "Metadata Editor": WorkPage(self.state, "edit"), "Batch Processing": self.batch,
            "Presets": PresetsPage(self.state), "Processing History": HistoryPage(self.state),
            "Settings": SettingsPage(self.state), "About": AboutPage(self.state),
        }
        for name, _icon in NAV:
            self.stack.addWidget(self.pages[name])
        self._build_nav()
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)

        central = QWidget()
        cl = QHBoxLayout(central)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        cl.addWidget(side)
        cl.addWidget(self.stack, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready")
        self.state.status.connect(lambda m: self.statusBar().showMessage(m, 8000))
        self.state.inspected.connect(lambda p: self.statusBar().showMessage(f"Inspected {Path(p).name}", 4000))
        self.state.inspectFailed.connect(lambda p, m: self.statusBar().showMessage(f"{Path(p).name}: {m}", 10000))
        self.state.navigate.connect(self.go)
        self.state.themeChanged.connect(self.apply_theme)
        self.nav.setCurrentRow(0)
        missing = [n for n, p in tools.tool_status().items() if not p]
        if missing:
            self.statusBar().showMessage("Missing tools: " + ", ".join(missing) + " - some features are disabled. "
                                         "Run setup.bat.", 0)

    def _build_nav(self) -> None:
        row = self.nav.currentRow()
        self.nav.blockSignals(True)
        self.nav.clear()
        for name, icon_name in NAV:
            self.nav.addItem(QListWidgetItem(theme.icon(icon_name, theme.palette()["text"]), name))
        self.nav.blockSignals(False)
        self.nav.setCurrentRow(max(row, 0))

    def go(self, name: str) -> None:
        names = [n for n, _ in NAV]
        if name in names:
            self.nav.setCurrentRow(names.index(name))

    def apply_theme(self, name: str) -> None:
        QApplication.instance().setStyleSheet(theme.stylesheet(name))
        self._build_nav()
        for p in self.pages.values():
            t = getattr(p, "table", None)
            if hasattr(t, "repaint_all"):
                t.repaint_all()

    # ---- drag and drop anywhere on the window
    def dragEnterEvent(self, e: QDragEnterEvent) -> None:
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e: QDropEvent) -> None:
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if not paths:
            return
        if self.stack.currentWidget() is self.batch:
            self.batch.add_paths(paths)
        else:
            self.state.add_paths(paths)
            if not self.batch.queue.running:      # never touch temp files of a running batch
                for d in {str(Path(p).parent) for p in paths if Path(p).is_file()}:
                    cleanup_stale_temp(Path(d))
        e.acceptProposedAction()

    def closeEvent(self, e) -> None:
        if self.batch.queue.running:
            self.batch.queue.cancel_all()
            self.batch.queue.wait(15)
        super().closeEvent(e)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    if len(argv) >= 3 and argv[1] == "--selftest":
        from app.selftest import run_selftest
        return run_selftest(argv[2])
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setStyle("Fusion")
    win = MainWindow()
    app.setStyleSheet(theme.stylesheet(win.state.settings.get("theme")))
    win._build_nav()
    win.show()
    files = [a for a in argv[1:] if Path(a).exists()]
    if files:
        win.state.add_paths(files)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
