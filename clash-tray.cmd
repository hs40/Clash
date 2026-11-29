@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "scripts\clash_tray_app.py"
) else (
    start "" pythonw.exe "scripts\clash_tray_app.py"
)
exit /b 0
