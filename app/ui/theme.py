"""Application theme (dark by default, optional light) and inline SVG icons."""
from __future__ import annotations

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from app.core import models as M

DARK = {"bg": "#0f1115", "panel": "#161920", "panel2": "#1c2029", "border": "#272c38", "text": "#e6e9ef",
        "muted": "#8b93a3", "accent": "#4f8cff", "accent_text": "#ffffff", "hover": "#222733",
        "select": "#243352", "input": "#12151b"}
LIGHT = {"bg": "#f5f6f8", "panel": "#ffffff", "panel2": "#eef0f4", "border": "#d9dde5", "text": "#1b1f27",
         "muted": "#667085", "accent": "#2f6fed", "accent_text": "#ffffff", "hover": "#e9edf5",
         "select": "#d6e4ff", "input": "#ffffff"}

STATUS_COLORS = {M.V_PRESERVED: "#3fb950", M.V_REMOVED: "#f85149", M.V_EDITED: "#58a6ff", M.V_ADDED: "#58a6ff",
                 M.V_WARNING: "#d29922", M.V_UNEXPECTED: "#e3791c", M.V_FAILED: "#f85149", M.V_PROTECTED: "#8b949e"}
JOB_COLORS = {M.S_SUCCESS: "#3fb950", M.S_PARTIAL: "#d29922", M.S_FAILED: "#f85149", M.S_SKIPPED: "#8b949e",
              M.S_CANCELLED: "#8b949e", "running": "#58a6ff", "pending": "#8b949e"}
SENS_COLORS = {"high": "#f85149", "medium": "#d29922", "low": "#8b949e", "none": "#5c6370"}

_current = dict(DARK)


def palette() -> dict:
    return _current


def stylesheet(name: str = "dark") -> str:
    global _current
    c = dict(LIGHT if name == "light" else DARK)
    _current = c
    return f"""
* {{ font-family: "Segoe UI Variable Text", "Segoe UI", "Inter", Arial; font-size: 10pt; color: {c['text']}; }}
QMainWindow, QDialog, QWidget#page {{ background: {c['bg']}; }}
QWidget#sidebar {{ background: {c['panel']}; border-right: 1px solid {c['border']}; }}
QLabel#brand {{ font-size: 15pt; font-weight: 600; padding: 4px 6px; }}
QLabel#h1 {{ font-size: 16pt; font-weight: 600; }}
QLabel#h2 {{ font-size: 11pt; font-weight: 600; }}
QLabel#muted, QLabel[muted="true"] {{ color: {c['muted']}; }}
QListWidget#nav {{ background: transparent; border: none; outline: none; }}
QListWidget#nav::item {{ padding: 8px 12px; border-radius: 6px; margin: 1px 8px; color: {c['muted']}; }}
QListWidget#nav::item:hover {{ background: {c['hover']}; color: {c['text']}; }}
QListWidget#nav::item:selected {{ background: {c['select']}; color: {c['text']}; }}
QFrame#card {{ background: {c['panel']}; border: 1px solid {c['border']}; border-radius: 8px; }}
QFrame#drop {{ background: {c['panel']}; border: 1px dashed {c['muted']}; border-radius: 10px; }}
QFrame#drop[active="true"] {{ border: 1px dashed {c['accent']}; background: {c['select']}; }}
QPushButton {{ background: {c['panel2']}; border: 1px solid {c['border']}; border-radius: 6px; padding: 6px 12px; }}
QPushButton:hover {{ background: {c['hover']}; }}
QPushButton:disabled {{ color: {c['muted']}; }}
QPushButton#primary {{ background: {c['accent']}; border: 1px solid {c['accent']}; color: {c['accent_text']}; font-weight: 600; }}
QPushButton#primary:disabled {{ background: {c['panel2']}; border: 1px solid {c['border']}; color: {c['muted']}; }}
QPushButton#danger {{ border: 1px solid #f85149; color: #f85149; }}
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit {{ background: {c['input']}; border: 1px solid {c['border']};
    border-radius: 6px; padding: 5px 8px; selection-background-color: {c['accent']}; selection-color: #ffffff; }}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus, QSpinBox:focus {{ border: 1px solid {c['accent']}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {c['panel']}; border: 1px solid {c['border']}; selection-background-color: {c['select']}; }}
QTreeView, QTableView, QTableWidget, QTreeWidget, QListWidget {{ background: {c['panel']}; alternate-background-color: {c['panel2']};
    border: 1px solid {c['border']}; border-radius: 8px; gridline-color: {c['border']}; outline: none; }}
QTreeView::item, QTableView::item, QTreeWidget::item, QTableWidget::item {{ padding: 3px 4px; }}
QTreeView::item:selected, QTableView::item:selected, QTreeWidget::item:selected, QTableWidget::item:selected,
QListWidget::item:selected {{ background: {c['select']}; color: {c['text']}; }}
QHeaderView::section {{ background: {c['panel2']}; border: none; border-right: 1px solid {c['border']};
    border-bottom: 1px solid {c['border']}; padding: 6px 8px; font-weight: 600; }}
QTabWidget::pane {{ border: none; }}
QTabBar::tab {{ padding: 7px 14px; color: {c['muted']}; border-bottom: 2px solid transparent; background: transparent; }}
QTabBar::tab:selected {{ color: {c['text']}; border-bottom: 2px solid {c['accent']}; }}
QProgressBar {{ background: {c['panel2']}; border: none; border-radius: 4px; height: 8px; text-align: center; }}
QProgressBar::chunk {{ background: {c['accent']}; border-radius: 4px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {c['border']}; border-radius: 4px; min-height: 24px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {c['border']}; border-radius: 4px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {c['muted']}; border-radius: 3px; background: {c['input']}; }}
QCheckBox::indicator:checked {{ background: {c['accent']}; border: 1px solid {c['accent']}; }}
QToolTip {{ background: {c['panel2']}; color: {c['text']}; border: 1px solid {c['border']}; padding: 4px; }}
QMenu {{ background: {c['panel']}; border: 1px solid {c['border']}; padding: 4px; }}
QMenu::item {{ padding: 5px 22px; border-radius: 4px; }}
QMenu::item:selected {{ background: {c['select']}; }}
QSplitter::handle {{ background: {c['bg']}; }}
QStatusBar {{ background: {c['panel']}; border-top: 1px solid {c['border']}; color: {c['muted']}; }}
"""


# Minimal stroke icons (24x24 viewBox).
_ICONS = {
    "dashboard": '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/>'
                 '<rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    "inspect": '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
    "clean": '<path d="M12 3l1.9 4.6L18.5 9l-4.6 1.4L12 15l-1.9-4.6L5.5 9l4.6-1.4z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>',
    "select": '<path d="M4 6h16M4 12h10M4 18h7"/><path d="M16 17l2 2 4-4"/>',
    "edit": '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>',
    "batch": '<rect x="3" y="4" width="18" height="4" rx="1.5"/><rect x="3" y="10" width="18" height="4" rx="1.5"/>'
             '<rect x="3" y="16" width="18" height="4" rx="1.5"/>',
    "presets": '<path d="M6 3h12v18l-6-4-6 4z"/>',
    "history": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M4.9 19.1L7 17M17 7l2.1-2.1"/>',
    "about": '<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>',
    "file": '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/>',
    "folder": '<path d="M3 6h6l2 2h10v11H3z"/>',
}


def icon(name: str, color: str | None = None, size: int = 20) -> QIcon:
    color = color or _current["muted"]
    body = _ICONS.get(name, _ICONS["file"])
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{color}" '
           f'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">{body}</svg>')
    out = QIcon()
    for scale in (1, 2):
        pm = QPixmap(QSize(size * scale, size * scale))
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        QSvgRenderer(QByteArray(svg.encode())).render(p)
        p.end()
        pm.setDevicePixelRatio(scale)
        out.addPixmap(pm)
    return out


def app_icon() -> QIcon:
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#4f8cff"/>'
           '<path d="M14 46V18l18 16 18-16v28" fill="none" stroke="#fff" stroke-width="6" stroke-linecap="round" '
           'stroke-linejoin="round"/><circle cx="32" cy="48" r="3.5" fill="#fff"/></svg>')
    out = QIcon()
    for s in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(s, s)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        QSvgRenderer(QByteArray(svg.encode())).render(p)
        p.end()
        out.addPixmap(pm)
    return out


def qcolor(hex_color: str) -> QColor:
    return QColor(hex_color)
