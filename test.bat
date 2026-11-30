@echo off
rem Runs the automated test-suite. Set METAFORGE_LARGE=1 to include the 5 GB large-file test.
cd /d "%~dp0"
".venv\Scripts\python.exe" -m pytest %*
pause
