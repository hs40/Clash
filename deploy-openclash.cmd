@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "NODE_SOURCE=%~1"
if not defined NODE_SOURCE set "NODE_SOURCE=%CLASH_NODE_SOURCE%"
if not defined NODE_SOURCE (
    set "AUTO_NAME="
    set "AUTO_PATH="
    for /f "usebackq tokens=1,* delims=|" %%A in (`.venv\Scripts\python.exe -c "import sys; sys.path.insert(0,'scripts'); import platform_openclash; res=platform_openclash.detect_default_node_source(); print(res[1] + '|' + res[0]) if res else None"`) do (
        set "AUTO_PATH=%%A"
        set "AUTO_NAME=%%B"
    )
    if defined AUTO_PATH (
        echo 检测到本机 Clash Verge 当前订阅：!AUTO_NAME!
        echo 路径：!AUTO_PATH!
        set /p "NODE_SOURCE=直接回车使用此路径，或粘贴其他 FIB profile 路径："
        if not defined NODE_SOURCE set "NODE_SOURCE=!AUTO_PATH!"
    ) else (
        set /p "NODE_SOURCE=请输入节点来源 FIB profile 路径："
    )
)
if not defined NODE_SOURCE (
    echo 未提供节点来源，已取消。
    pause
    exit /b 2
)
set "NODE_SOURCE=%NODE_SOURCE:"=%"

.venv\Scripts\python.exe scripts\clash_platform.py deploy --platform openclash --apply --node-source "%NODE_SOURCE%"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo 部署未成功，退出码 %RC%；请查看上方报告。
pause
exit /b %RC%
