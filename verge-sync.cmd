@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem 已收敛到统一部署流（clash_platform.py），不再向仓库根目录写入 .tmp_* 临时备份。
set "TARGET=%~1"
set "TARGET=%TARGET:"=%"
if defined TARGET (
    call "%~dp0deploy-windows.cmd" --profile "%TARGET%"
) else (
    call "%~dp0deploy-windows.cmd"
)
exit /b %ERRORLEVEL%
