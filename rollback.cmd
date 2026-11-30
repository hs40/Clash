@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PLATFORM=%~1"
set "BACKUP=%~2"
if not defined PLATFORM (
    set /p "PLATFORM=平台（windows 或 openclash）："
)
if not defined PLATFORM (
    echo 未提供平台，已取消。
    pause
    exit /b 2
)
set "PLATFORM=%PLATFORM:"=%"

if not defined BACKUP (
    echo.
    echo 最近 5 次可回滚备份（%PLATFORM%）：
    .venv\Scripts\python.exe scripts\clash_platform.py backups --platform "%PLATFORM%" --limit 5
    echo.
    set /p "CHOICE=直接回车选择最新备份，输入 1-5 选择对应序号，或粘贴完整备份路径："
    if "!CHOICE!"=="" (
        set "BACKUP=--latest"
    ) else (
        set "CHOICE=!CHOICE:"=!"
        if "!CHOICE!"=="1" set "PICK_IDX=1"
        if "!CHOICE!"=="2" set "PICK_IDX=2"
        if "!CHOICE!"=="3" set "PICK_IDX=3"
        if "!CHOICE!"=="4" set "PICK_IDX=4"
        if "!CHOICE!"=="5" set "PICK_IDX=5"
        if defined PICK_IDX (
            for /f "usebackq delims=" %%P in (`".venv\Scripts\python.exe" -c "import sys; sys.path.insert(0,'scripts'); import platform_state; items=platform_state.list_backups(sys.argv[1], limit=5); i=int(sys.argv[2])-1; print(items[i]['path'] if 0<=i<len(items) else '')" "%PLATFORM%" "!PICK_IDX!"`) do set "BACKUP=%%P"
        ) else (
            set "BACKUP=!CHOICE!"
        )
    )
)
if not defined BACKUP (
    echo 未找到有效备份，已取消。
    pause
    exit /b 2
)
set "BACKUP=%BACKUP:"=%"

if /I "%PLATFORM%"=="windows" (
    whoami /groups | findstr /C:"S-1-16-12288" /C:"S-1-16-16384" >nul 2>&1
    if errorlevel 1 (
        echo Requesting administrator privileges for Windows rollback...
        set "CLASH_SELF_PATH=%~f0"
        set "CLASH_RB_PLATFORM=%PLATFORM%"
        set "CLASH_RB_BACKUP=%BACKUP%"
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:CLASH_SELF_PATH -ArgumentList @($env:CLASH_RB_PLATFORM, $env:CLASH_RB_BACKUP) -Verb RunAs"
        exit /b
    )
) else (
    whoami /groups | findstr /C:"S-1-16-4096" >nul 2>&1
    if not errorlevel 1 (
        if defined CLASH_ELEVATED_RETRY (
            echo 错误：当前进程仍处于 Low 完整性级别（S-1-16-4096），无法访问 ssh-agent。
            echo 请先退出托盘后从资源管理器重新双击 clash-tray.cmd 或在普通终端执行回滚。
            pause
            exit /b 1
        )
        echo 检测到当前终端处于 Low 完整性级别，正在请求提权以访问 ssh-agent...
        set "CLASH_SELF_PATH=%~f0"
        set "CLASH_RB_PLATFORM=%PLATFORM%"
        set "CLASH_RB_BACKUP=%BACKUP%"
        set "CLASH_ELEVATED_RETRY=1"
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:CLASH_SELF_PATH -ArgumentList @($env:CLASH_RB_PLATFORM, $env:CLASH_RB_BACKUP) -Verb RunAs"
        exit /b
    )
)

if /I "%BACKUP%"=="--latest" (
    .venv\Scripts\python.exe scripts\clash_platform.py rollback --platform "%PLATFORM%" --latest
) else (
    .venv\Scripts\python.exe scripts\clash_platform.py rollback --platform "%PLATFORM%" --backup-dir "%BACKUP%"
)
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo 回滚未成功，退出码 %RC%；请查看上方信息。
pause
exit /b %RC%
