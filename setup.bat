@echo off
rem One-click development setup: virtual environment, Python packages, external tools.
setlocal
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
%PY% --version >nul 2>nul || (echo Python 3.11 or newer is required: https://www.python.org/downloads/ & pause & exit /b 1)
if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment ...
    %PY% -m venv .venv || (echo Could not create the virtual environment. & pause & exit /b 1)
)
echo Installing Python packages ...
".venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
".venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt -r requirements-dev.txt || (echo Package installation failed. & pause & exit /b 1)
echo Collecting ExifTool and FFmpeg ...
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\fetch_tools.ps1"
if errorlevel 1 (
    echo.
    echo Some tools are not installed on this computer.
    choice /M "Download them now from exiftool.org and the FFmpeg-Builds project"
    if not errorlevel 2 powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\fetch_tools.ps1" -Download
)
echo.
echo Setup finished. Start MetaForge with run.bat
if not "%1"=="--no-pause" pause
