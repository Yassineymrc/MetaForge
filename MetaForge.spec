# PyInstaller build specification (one-folder build; see scripts/build.ps1).
# A one-folder layout is used on purpose: it starts instantly, lets the LGPL Qt libraries be
# replaced by the user, and keeps ExifTool / FFmpeg as separate, unmodified programs.
from PyInstaller.utils.hooks import collect_data_files

datas = collect_data_files("tzdata")

a = Analysis(
    ["metaforge.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=["tzdata", "lxml._elementpath", "lxml.etree", "brotli", "_brotli"],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "PySide6.QtNetwork", "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets",
              "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtDBus",
              "PySide6.QtPdf", "PySide6.QtMultimedia", "pytest", "numpy"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MetaForge",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon="assets/icon.ico",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="MetaForge")
