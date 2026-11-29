@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "NODE_SOURCE=%~1"
if not defined NODE_SOURCE set "NODE_SOURCE=%CLASH_NODE_SOURCE%"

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
