@echo off
rem One-click production build: tests, executable, portable ZIP, installer, checksums -> .\release
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" call setup.bat --no-pause
powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\build.ps1" %*
if errorlevel 1 (echo. & echo BUILD FAILED & pause & exit /b 1)
pause
