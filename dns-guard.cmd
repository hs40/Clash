@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "ACTION=--apply"
if /I "%~1"=="check" set "ACTION=--check"
if /I "%~1"=="--check" set "ACTION=--check"
if /I "%~1"=="remove" set "ACTION=--remove"
if /I "%~1"=="--remove" set "ACTION=--remove"

if /I not "%ACTION%"=="--check" (
  whoami /groups | findstr /C:"S-1-16-12288" /C:"S-1-16-16384" >nul 2>&1
  if errorlevel 1 (
    echo Requesting administrator privileges...
    set "CLASH_SELF_PATH=%~f0"
    set "CLASH_DNS_ACTION=%ACTION%"
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:CLASH_SELF_PATH -ArgumentList $env:CLASH_DNS_ACTION -Verb RunAs"
    exit /b
  )
)

set "PYTHON=.venv\Scripts\python.exe"
if exist ".venv\pyvenv.cfg" (
  for /f "usebackq tokens=1,* delims== " %%A in (".venv\pyvenv.cfg") do (
    if /I "%%A"=="home" set "PYHOME=%%B"
  )
)
if defined PYHOME if exist "%PYHOME%\python.exe" set "PYTHON=%PYHOME%\python.exe"
"%PYTHON%" "scripts\dns_guard.py" %ACTION%
set "CODE=%ERRORLEVEL%"
echo.
echo Exit code: %CODE%
pause
exit /b %CODE%
