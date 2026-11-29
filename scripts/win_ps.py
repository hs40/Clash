"""Windows PowerShell 安全执行、JSON 列表解析与进程完整性检测。"""

import json
import os
import subprocess

from yaml_io import PlatformError

DEFAULT_PS_TIMEOUT = 30.0

INTEGRITY_SIDS = {
    "S-1-16-16384": "system",
    "S-1-16-12288": "high",
    "S-1-16-8192": "medium",
    "S-1-16-4096": "low",
}

# PowerShell 将 ASCII 单引号和这 4 个 Unicode 单引号都视为单引号字符串定界符。
_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def ps_quote(value):
    """对 PowerShell 单引号字符串做安全转义（含 Unicode 单引号定界符）。"""
    text = str(value)
    for ch in _PS_SINGLE_QUOTES:
        if ch in text:
            text = text.replace(ch, ch + ch)
    return "'%s'" % text


def hidden_subprocess_kwargs():
    """在 Windows 上抑制控制台子进程创建可见窗口，避免后台刷新抢占焦点。"""
    if os.name != "nt":
        return {}
    kwargs = {}
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if create_no_window:
        kwargs["creationflags"] = create_no_window
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    startf_use_showwindow = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    if startupinfo_cls is not None and startf_use_showwindow:
        si = startupinfo_cls()
        si.dwFlags |= startf_use_showwindow
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    return kwargs


def default_powershell(script, timeout=DEFAULT_PS_TIMEOUT, error_cls=PlatformError):
    """以无配置文件、非交互模式执行 PowerShell 并强制超时。"""
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **hidden_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise error_cls("powershell 执行超时（%.1fs）" % timeout) from exc
    except OSError as exc:
        raise error_cls("无法启动 powershell.exe：%s" % exc) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise error_cls(detail or "powershell 退出码 %d" % completed.returncode)
    return (completed.stdout or "").strip()


def run_powershell(script, runner=None, timeout=DEFAULT_PS_TIMEOUT, error_cls=PlatformError):
    """执行 PowerShell 脚本；允许测试注入 runner。"""
    try:
        if runner is not None:
            return runner(script)
        return default_powershell(script, timeout=timeout, error_cls=error_cls)
    except error_cls:
        raise
    except Exception as exc:
        raise error_cls("powershell 执行失败：%s" % exc) from exc


def parse_json_list(output, error_cls=PlatformError):
    """解析 ConvertTo-Json 输出（PowerShell 单对象时返回 dict，空时返回空串）。"""
    if not output:
        return []
    try:
        data = json.loads(output.lstrip("\ufeff"))
    except ValueError as exc:
        raise error_cls("命令输出不是 JSON：%s" % str(output)[:200]) from exc
    if isinstance(data, dict):
        return [data]
    if not isinstance(data, list):
        raise error_cls("命令输出格式错误：%s" % str(output)[:200])
    return data


def parse_integrity(text):
    """从 whoami /groups 输出识别完整性级别；SID 不随系统语言变化。"""
    for sid, level in INTEGRITY_SIDS.items():
        if sid in (text or ""):
            return level
    return "unknown"


def integrity_level(runner=None, timeout=10.0, error_cls=PlatformError):
    """返回当前 Python 进程的 Windows 完整性级别。"""
    run = runner or subprocess.run
    try:
        if runner is not None:
            completed = run(
                ["whoami", "/groups"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        else:
            completed = run(
                ["whoami", "/groups"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **hidden_subprocess_kwargs(),
            )
    except subprocess.TimeoutExpired as exc:
        raise error_cls("读取进程完整性级别超时") from exc
    except OSError as exc:
        raise error_cls("无法读取进程完整性级别：%s" % exc) from exc
    if completed.returncode != 0:
        raise error_cls("无法读取进程完整性级别：whoami 退出码 %s" % completed.returncode)
    return parse_integrity(completed.stdout)
