"""F8 桌面 GUI / 托盘常驻程序的纯逻辑控制层（零 Tk/Win32 强依赖，便于全离线单测）。"""

import argparse
import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import win_ps
from yaml_io import REPO_ROOT, PlatformError

if __name__ != "__main__" or "--set-autostart" not in sys.argv:
    import explain as explain_mod
    import platform_openclash
    import platform_overview
    import platform_state
    import platform_windows
    import verge_apply
    from platform_ssh import DEFAULT_HOST, DEFAULT_PORT, DEFAULT_USER, SshRunner
else:
    explain_mod = None
    platform_openclash = None
    platform_overview = None
    platform_state = None
    platform_windows = None
    verge_apply = None
    DEFAULT_HOST = "192.168.2.10"
    DEFAULT_PORT = 22
    DEFAULT_USER = "root"
    SshRunner = None

AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "ClashPlatformTray"
POLL_INTERVAL_SECONDS = 60


def _default_ssh():
    return SshRunner(
        host=os.environ.get("CLASH_SSH_HOST", DEFAULT_HOST),
        user=os.environ.get("CLASH_SSH_USER", DEFAULT_USER),
        port=int(os.environ.get("CLASH_SSH_PORT", str(DEFAULT_PORT))),
        known_hosts=os.environ.get("CLASH_SSH_KNOWN_HOSTS") or None,
    )


def autostart_target(root=REPO_ROOT, pythonw=None):
    """返回开机自启目标可执行文件与入口脚本路径。"""
    root = Path(root)
    if pythonw is None:
        candidate = root / ".venv" / "Scripts" / "pythonw.exe"
        pythonw = candidate if candidate.is_file() else Path(sys.executable)
    app_script = root / "scripts" / "clash_tray_app.py"
    return Path(pythonw), app_script


def autostart_command(root=REPO_ROOT, pythonw=None):
    """构造写入 HKCU Run 的无黑框 pythonw.exe 启动命令。"""
    exe, app_script = autostart_target(root=root, pythonw=pythonw)
    return '"%s" "%s"' % (exe, app_script)


def startup_shortcut_path():
    """返回当前用户 Windows 启动文件夹中的快捷方式路径。"""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    return (
        Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / ("%s.lnk" % AUTOSTART_VALUE_NAME)
    )


def _create_startup_shortcut(shortcut_path, target_exe, arguments, working_dir, ps_runner=None):
    shortcut_path = Path(shortcut_path)
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$ws = New-Object -ComObject WScript.Shell; "
        "$sc = $ws.CreateShortcut(%s); "
        "$sc.TargetPath = %s; "
        "$sc.Arguments = %s; "
        "$sc.WorkingDirectory = %s; "
        "$sc.WindowStyle = 1; "
        "$sc.Save()"
        % (
            win_ps.ps_quote(str(shortcut_path)),
            win_ps.ps_quote(str(target_exe)),
            win_ps.ps_quote(str(arguments)),
            win_ps.ps_quote(str(working_dir)),
        )
    )
    win_ps.run_powershell(script, runner=ps_runner)


def build_elevated_autostart_args(enabled, root=REPO_ROOT, shortcut_path=None, error_file=None):
    """构造无黑框提权子进程修改开机自启的命令行参数列表。"""
    root = Path(root)
    args = [
        str(root / "scripts" / "tray_controller.py"),
        "--set-autostart",
        "on" if enabled else "off",
        "--root",
        str(root),
    ]
    if shortcut_path is not None:
        args.extend(["--shortcut-path", str(shortcut_path)])
    if error_file is not None:
        args.extend(["--error-file", str(error_file)])
    return args


def _run_elevated_autostart(enabled, root=REPO_ROOT, shortcut_path=None, timeout=30.0):
    """通过 ShellExecuteExW('runas') 以 pythonw.exe 无黑框提权写入/删除开机自启。"""
    if os.name != "nt":
        raise PlatformError("仅 Windows 支持提权修改开机自启")
    from ctypes import wintypes

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    WAIT_OBJECT_0 = 0x00000000
    ERROR_CANCELLED = 1223

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", wintypes.LPVOID),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    pythonw, _app_script = autostart_target(root=root)
    fd, err_path = tempfile.mkstemp(prefix="clash-autostart-", suffix=".log")
    os.close(fd)
    err_file = Path(err_path)
    cli_args = build_elevated_autostart_args(
        enabled, root=root, shortcut_path=shortcut_path, error_file=err_file
    )

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = str(pythonw)
    sei.lpParameters = subprocess.list2cmdline(cli_args)
    sei.lpDirectory = str(Path(root))
    sei.nShow = 0  # SW_HIDE

    try:
        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            err = ctypes.get_last_error()
            if err == ERROR_CANCELLED:
                raise PlatformError("已取消 UAC 授权，未能修改开机自启")
            raise PlatformError("提权修改开机自启启动失败（WinError %d）" % err)

        hproc = sei.hProcess
        if not hproc:
            return
        try:
            wait_rc = kernel32.WaitForSingleObject(hproc, int(timeout * 1000))
            if wait_rc != WAIT_OBJECT_0:
                raise PlatformError("提权修改开机自启超时（%.1fs）" % timeout)
            exit_code = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(hproc, ctypes.byref(exit_code)) and exit_code.value != 0:
                detail = ""
                try:
                    detail = err_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    pass
                if detail:
                    raise PlatformError("提权修改开机自启失败：%s" % detail)
                raise PlatformError("提权修改开机自启执行失败（退出码 %d）" % exit_code.value)
        finally:
            kernel32.CloseHandle(hproc)
    finally:
        try:
            err_file.unlink()
        except OSError:
            pass


class _WinRegBackend:
    """Windows 开机自启适配器：HKCU Run 优先 -> 启动文件夹快捷方式回退 -> Low 完整性按需 UAC 提权。"""

    def __init__(self, root=REPO_ROOT, shortcut_path=None, ps_runner=None, elevate_fn=None):
        self.root = Path(root)
        self._shortcut_path = Path(shortcut_path) if shortcut_path is not None else None
        self._ps_runner = ps_runner
        if elevate_fn is False:
            self._elevate_fn = None
        elif elevate_fn is not None:
            self._elevate_fn = elevate_fn
        else:
            self._elevate_fn = _run_elevated_autostart if os.name == "nt" else None

    def _shortcut(self):
        return self._shortcut_path if self._shortcut_path is not None else startup_shortcut_path()

    def _reg_get(self):
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
                value, _kind = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
                return str(value)
        except FileNotFoundError:
            return None

    def _reg_set(self, command):
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, command)
        except FileNotFoundError:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, command)

    def _reg_delete(self):
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
        except (FileNotFoundError, PermissionError, OSError):
            pass

    def get(self):
        if os.name != "nt":
            return None
        value = self._reg_get()
        if value:
            return value
        shortcut = self._shortcut()
        if shortcut is not None and shortcut.is_file():
            return str(shortcut)
        return None

    def set(self, command):
        if os.name != "nt":
            raise PlatformError("仅 Windows 支持开机自启配置")
        reg_err = None
        try:
            self._reg_set(command)
            return "registry"
        except OSError as exc:
            reg_err = exc
        shortcut = self._shortcut()
        shortcut_err = None
        if shortcut is not None:
            try:
                pythonw, app_script = autostart_target(self.root)
                _create_startup_shortcut(
                    shortcut,
                    target_exe=pythonw,
                    arguments='"%s"' % app_script,
                    working_dir=self.root,
                    ps_runner=self._ps_runner,
                )
                return "startup_shortcut"
            except Exception as exc:
                shortcut_err = exc
        else:
            shortcut_err = "无法定位系统启动文件夹"

        if self._elevate_fn is not None:
            self._elevate_fn(True, root=self.root, shortcut_path=shortcut)
            if self.get():
                return "elevated"
            raise PlatformError("提权后仍未检测到开机自启项，请检查安全软件拦截策略")

        raise PlatformError(
            "开机自启写入失败：注册表被拒绝（%s），且创建启动文件夹快捷方式失败（%s）"
            % (reg_err, shortcut_err)
        )

    def delete(self):
        if os.name != "nt":
            return
        self._reg_delete()
        shortcut = self._shortcut()
        if shortcut is not None:
            try:
                shortcut.unlink()
            except (FileNotFoundError, PermissionError, OSError):
                pass
        if self.get() and self._elevate_fn is not None:
            self._elevate_fn(False, root=self.root, shortcut_path=shortcut)
            if self.get():
                raise PlatformError("关闭开机自启失败：提权后仍无法移除自启项")


def tray_status_summary(overview):
    """根据双端总览计算托盘图标颜色状态（ok/warn/error）与悬停提示文本。"""
    platforms = (overview or {}).get("platforms") or {}
    win = platforms.get("windows") or {}
    oc = platforms.get("openclash")

    if not win.get("reachable") or not win.get("ok"):
        state = "error"
    elif not (win.get("drift") or {}).get("in_sync"):
        state = "warn"
    elif oc is not None and oc.get("reachable") and (
        not oc.get("ok") or not (oc.get("drift") or {}).get("in_sync")
    ):
        state = "warn"
    else:
        state = "ok"

    win_label = "正常" if win.get("ok") else "异常"
    if win.get("reachable") and not (win.get("drift") or {}).get("in_sync"):
        win_label += "(漂移)"
    if oc is None:
        oc_label = "未查询"
    elif not oc.get("reachable"):
        oc_label = "不可达"
    elif oc.get("ok") and (oc.get("drift") or {}).get("in_sync"):
        oc_label = "正常"
    elif oc.get("ok"):
        oc_label = "正常(漂移)"
    else:
        oc_label = "异常"
    tooltip = "Clash Platform | Win: %s | OpenClash: %s" % (win_label, oc_label)
    return state, tooltip[:120]


class TrayController:
    """GUI 与托盘共享的业务控制器（支持全依赖注入，100% 可离线测试）。"""

    def __init__(
        self,
        root=REPO_ROOT,
        appdir=None,
        state=None,
        ssh_factory=None,
        reg_backend=None,
        overview_fn=None,
    ):
        self.root = Path(root)
        self._appdir = Path(appdir) if appdir else None
        self.state = Path(state) if state else None
        self._ssh_factory = ssh_factory or _default_ssh
        self._reg = reg_backend or _WinRegBackend(root=self.root)
        self._overview_fn = overview_fn or platform_overview.collect_overview
        self.last_overview = None

    def appdir(self):
        return self._appdir or verge_apply.appdata_root()

    def refresh_windows(self):
        """仅刷新本机 Windows 状态（供每 60 秒静默轮询，不触发 SSH）。"""
        overview = self._overview_fn(
            root=self.root,
            appdir=self.appdir(),
            ssh=None,
            include_openclash=False,
        )
        # 保留上次 OpenClash 快照，避免 60 秒轮询覆盖用户手动刷新的旁路由卡片。
        if self.last_overview and "openclash" in (self.last_overview.get("platforms") or {}):
            overview["platforms"]["openclash"] = self.last_overview["platforms"]["openclash"]
        self.last_overview = overview
        return overview

    def refresh_all(self):
        """同时刷新 Windows 与 OpenClash（打开窗口或点击“刷新双端”时调用）。"""
        overview = self._overview_fn(
            root=self.root,
            appdir=self.appdir(),
            ssh=self._ssh_factory(),
            include_openclash=True,
        )
        self.last_overview = overview
        return overview

    def run_explain(self, target, live=False, selected_fn=None):
        runtime_cfg = None
        if live:
            try:
                runtime_cfg = platform_windows.read_runtime_config(self.appdir())
            except Exception:
                runtime_cfg = {}
        return explain_mod.explain_target(
            target,
            root=self.root,
            live=live,
            mihomo_config=runtime_cfg,
            selected_fn=selected_fn,
        )

    def list_recent_backups(self, platform, limit=5):
        return platform_state.list_backups(platform, state=self.state, limit=limit)

    def run_verify(self, platform="all"):
        results = {}
        if platform in ("windows", "all"):
            try:
                runtime = platform_windows.read_runtime_config(self.appdir())
                expected_proxies = len(runtime.get("proxies") or [])
                expected_rules = len(runtime.get("rules") or [])
                run = platform_state.latest_run("windows", state=self.state)
                if run and (run / "report.json").is_file():
                    prev = platform_state.read_json(run / "report.json")
                    applied = prev.get("applied") or {}
                    expected_proxies = applied.get("proxies", expected_proxies)
                    expected_rules = applied.get("rules", expected_rules)
                results["windows"] = platform_windows.verify_windows(
                    self.appdir(), expected_proxies, expected_rules
                )
            except Exception as exc:
                results["windows"] = {"passed": False, "error": str(exc)}
        if platform in ("openclash", "all"):
            try:
                results["openclash"] = platform_openclash.verify_openclash(self._ssh_factory())
            except Exception as exc:
                results["openclash"] = {"passed": False, "reachable": False, "error": str(exc)}
        return {
            "passed": all(bool(item.get("passed")) for item in results.values()),
            "platforms": results,
        }

    def build_elevated_windows_args(self, action, backup_dir=None):
        """构造按需 UAC 提权执行 Windows 操作的 CLI 参数列表。"""
        script = str(self.root / "scripts" / "clash_platform.py")
        if action == "deploy":
            return [script, "deploy", "--platform", "windows", "--apply"]
        if action == "rollback":
            if backup_dir:
                return [script, "rollback", "--platform", "windows", "--backup-dir", str(backup_dir)]
            return [script, "rollback", "--platform", "windows", "--latest"]
        raise PlatformError("不支持的提权操作：%r" % (action,))

    def launch_elevated_windows(self, action, backup_dir=None):
        """通过 Win32 ShellExecuteW('runas') 拉起独立管理员终端窗口执行部署/回滚。"""
        if os.name != "nt":
            raise PlatformError("仅 Windows 支持 UAC 提权启动")
        py_exe = self.root / ".venv" / "Scripts" / "python.exe"
        python_bin = str(py_exe if py_exe.is_file() else Path(sys.executable))
        cli_args = self.build_elevated_windows_args(action, backup_dir=backup_dir)
        quoted = subprocess.list2cmdline([python_bin, *cli_args])
        cmd_params = '/k "chcp 65001 >nul & set PYTHONUTF8=1 & set PYTHONIOENCODING=utf-8 & %s"' % quoted
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "cmd.exe", cmd_params, str(self.root), 1
        )
        if rc <= 32:
            raise PlatformError("UAC 提权启动被取消或失败（返回码 %d）" % rc)
        return True

    def build_openclash_terminal_args(self, action, backup_dir=None):
        """构造在独立 cmd 窗口中执行 OpenClash 部署/回滚的 argv 列表。"""
        if action == "deploy":
            script = str(self.root / "deploy-openclash.cmd")
            return ["cmd.exe", "/k", "call", script]
        if action == "rollback":
            script = str(self.root / "rollback.cmd")
            target = str(backup_dir) if backup_dir else "--latest"
            return ["cmd.exe", "/k", "call", script, "openclash", target]
        raise PlatformError("不支持的 OpenClash 终端操作：%r" % (action,))

    def launch_openclash_terminal(self, action, backup_dir=None, integrity_fn=None):
        """在独立终端中运行 OpenClash 部署或回滚（不阻塞 GUI，保留交互确认）。

        若托盘自身处于 Low 完整性级别（S-1-16-4096），普通子进程会因 Windows MIC
        无法访问 ssh-agent 命名管道而报 Permission denied；此时自动按需提权启动终端。
        """
        if os.name != "nt":
            raise PlatformError("仅 Windows 支持终端启动")
        args = self.build_openclash_terminal_args(action, backup_dir=backup_dir)
        try:
            level = (integrity_fn or win_ps.integrity_level)()
        except Exception:
            level = "unknown"
        if level == "low":
            cmd_params = subprocess.list2cmdline(args[1:])
            rc = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", "cmd.exe", cmd_params, str(self.root), 1
            )
            if rc <= 32:
                raise PlatformError("UAC 提权启动 OpenClash 终端被取消或失败（返回码 %d）" % rc)
            return True
        subprocess.Popen(args, cwd=str(self.root), creationflags=subprocess.CREATE_NEW_CONSOLE)
        return True

    def get_autostart(self):
        return bool(self._reg.get())

    def set_autostart(self, enabled):
        if enabled:
            self._reg.set(autostart_command(self.root))
            return True
        self._reg.delete()
        return False


def main(argv=None):
    # pythonw.exe 下 sys.stdout/sys.stderr 可能为 None，先兜底重定向避免打印崩溃。
    opened_nulls = []
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    if sys.stdout is None:
        h = open(os.devnull, "w", encoding="utf-8")
        opened_nulls.append(h)
        sys.stdout = h
    if sys.stderr is None:
        h = open(os.devnull, "w", encoding="utf-8")
        opened_nulls.append(h)
        sys.stderr = h
    try:
        parser = argparse.ArgumentParser(description="Clash 托盘辅助命令")
        parser.add_argument("--set-autostart", choices=("on", "off"), required=True)
        parser.add_argument("--root", type=Path, default=REPO_ROOT)
        parser.add_argument("--shortcut-path", type=Path, default=None)
        parser.add_argument("--error-file", type=Path, default=None)
        args = parser.parse_args(argv)
        try:
            backend = _WinRegBackend(
                root=args.root,
                shortcut_path=args.shortcut_path,
                elevate_fn=False,
            )
            if args.set_autostart == "on":
                backend.set(autostart_command(args.root))
            else:
                backend.delete()
            return 0
        except Exception as exc:
            if args.error_file is not None:
                try:
                    Path(args.error_file).write_text(str(exc), encoding="utf-8")
                except OSError:
                    pass
            print("错误：%s" % exc, file=sys.stderr)
            return 1
    finally:
        sys.stdout, sys.stderr = orig_stdout, orig_stderr
        for handle in opened_nulls:
            try:
                handle.close()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
