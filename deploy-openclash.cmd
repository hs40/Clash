@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "NODE_SOURCE=%~1"
if not defined NODE_SOURCE set "NODE_SOURCE=%CLASH_NODE_SOURCE%"

whoami /groups | findstr /C:"S-1-16-4096" >nul 2>&1
if not errorlevel 1 (
    if defined CLASH_ELEVATED_RETRY (
        echo 错误：当前进程仍处于 Low 完整性级别（S-1-16-4096），无法访问 ssh-agent。
        echo 原因：本机可能关闭了 UAC（EnableLUA=0）或 .venv\Scripts\pythonw.exe 带有 Low Mandatory Label。
        echo 解决：请先退出托盘，右键从资源管理器重新双击 clash-tray.cmd 或在普通终端运行本脚本。
        pause
        exit /b 1
    )
    echo 检测到当前终端处于 Low 完整性级别，无法访问 ssh-agent；正在请求提权...
    set "CLASH_SELF_PATH=%~f0"
    set "CLASH_ELEVATED_RETRY=1"
    if defined NODE_SOURCE (
        set "CLASH_OC_NODE_SOURCE=%NODE_SOURCE%"
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:CLASH_SELF_PATH -ArgumentList @($env:CLASH_OC_NODE_SOURCE) -Verb RunAs"
    ) else (
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:CLASH_SELF_PATH -Verb RunAs"
    )
    exit /b
)

if defined NODE_SOURCE (
    set "NODE_SOURCE=%NODE_SOURCE:"=%"
    echo 节点来源（显式指定）：%NODE_SOURCE%
    .venv\Scripts\python.exe scripts\clash_platform.py deploy --platform openclash --apply --node-source "%NODE_SOURCE%"
) else (
    echo 节点来源：保留 OpenClash 设备当前配置中的原有节点（不修改订阅节点）
    .venv\Scripts\python.exe scripts\clash_platform.py deploy --platform openclash --apply
)
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo 部署未成功，退出码 %RC%；请查看上方报告。
pause
exit /b %RC%
