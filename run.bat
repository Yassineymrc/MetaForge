@echo off
rem One-click launch from source (no console window stays open).
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo MetaForge is not set up yet. Running setup.bat first ...
    call setup.bat --no-pause
)
start "" ".venv\Scripts\pythonw.exe" -m app %*
