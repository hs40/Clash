@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if exist ".venv\Scripts\pythonw.exe" (
    icacls ".venv\Scripts\pythonw.exe" 2>nul | findstr /C:"Low Mandatory Level" >nul 2>&1
    if not errorlevel 1 (
        icacls ".venv\Scripts\pythonw.exe" /setintegritylevel H >nul 2>&1
    )
    if exist ".venv\Scripts\python.exe" (
        icacls ".venv\Scripts\python.exe" 2>nul | findstr /C:"Low Mandatory Level" >nul 2>&1
        if not errorlevel 1 (
            icacls ".venv\Scripts\python.exe" /setintegritylevel H >nul 2>&1
        )
    )
    start "" ".venv\Scripts\pythonw.exe" "scripts\clash_tray_app.py"
) else (
    start "" pythonw.exe "scripts\clash_tray_app.py"
)
exit /b 0
