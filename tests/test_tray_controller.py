"""F8 Windows 桌面 GUI / 托盘控制层与内存 ICO 生成单元测试（纯离线，不弹窗）。"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import platform_ssh  # noqa: E402
import tray_controller  # noqa: E402
import win_ps  # noqa: E402
import win_tray  # noqa: E402


class FakeRegBackend:
    def __init__(self):
        self.value = None

    def get(self):
        return self.value

    def set(self, command):
        self.value = command

    def delete(self):
        self.value = None


class TrayControllerTest(unittest.TestCase):
    def test_periodic_windows_refresh_skips_ssh_and_preserves_openclash_snapshot(self):
        calls = []

        def fake_overview(root, appdir, ssh, include_openclash):
            calls.append(include_openclash)
            platforms = {
                "windows": {"reachable": True, "ok": True, "drift": {"in_sync": True, "reasons": []}}
            }
            if include_openclash:
                platforms["openclash"] = {
                    "reachable": True, "ok": True, "drift": {"in_sync": True, "reasons": []}
                }
            return {"checked_at": "2026-11-29", "platforms": platforms, "all_ok": True}

        ctrl = tray_controller.TrayController(
            root=ROOT,
            appdir=ROOT,
            ssh_factory=lambda: object(),
            reg_backend=FakeRegBackend(),
            overview_fn=fake_overview,
        )
        ctrl.refresh_all()
        ov = ctrl.refresh_windows()
        self.assertEqual(calls, [True, False])
        self.assertIn("openclash", ov["platforms"])

    def test_autostart_toggle_reads_and_writes_registry_backend(self):
        reg = FakeRegBackend()
        ctrl = tray_controller.TrayController(root=ROOT, reg_backend=reg)
        self.assertFalse(ctrl.get_autostart())
        ctrl.set_autostart(True)
        self.assertTrue(ctrl.get_autostart())
        self.assertIn("clash_tray_app.py", reg.value)
        ctrl.set_autostart(False)
        self.assertFalse(ctrl.get_autostart())

    def test_build_elevated_windows_args(self):
        ctrl = tray_controller.TrayController(root=ROOT, reg_backend=FakeRegBackend())
        deploy_args = ctrl.build_elevated_windows_args("deploy")
        self.assertEqual(deploy_args[1:], ["deploy", "--platform", "windows", "--apply"])
        rb_args = ctrl.build_elevated_windows_args("rollback")
        self.assertEqual(rb_args[1:], ["rollback", "--platform", "windows", "--latest"])

    def test_tray_status_summary_maps_ok_warn_error(self):
        state_ok, tip_ok = tray_controller.tray_status_summary(
            {
                "platforms": {
                    "windows": {"reachable": True, "ok": True, "drift": {"in_sync": True}},
                    "openclash": {"reachable": True, "ok": True, "drift": {"in_sync": True}},
                }
            }
        )
        self.assertEqual(state_ok, "ok")
        self.assertIn("Win: 正常", tip_ok)

        state_warn, _ = tray_controller.tray_status_summary(
            {
                "platforms": {
                    "windows": {"reachable": True, "ok": True, "drift": {"in_sync": False}},
                }
            }
        )
        self.assertEqual(state_warn, "warn")

        state_err, _ = tray_controller.tray_status_summary(
            {"platforms": {"windows": {"reachable": True, "ok": False, "drift": {"in_sync": False}}}}
        )
        self.assertEqual(state_err, "error")

    def test_build_openclash_terminal_args_handles_spaces_and_separate_k_flag(self):
        ctrl = tray_controller.TrayController(
            root=Path(r"F:\WorkBuddy AI\Clash"), reg_backend=FakeRegBackend()
        )
        deploy_args = ctrl.build_openclash_terminal_args("deploy")
        self.assertEqual(
            deploy_args,
            ["cmd.exe", "/k", "call", str(Path(r"F:\WorkBuddy AI\Clash") / "deploy-openclash.cmd")],
        )
        cmdline = subprocess.list2cmdline(deploy_args)
        self.assertTrue(cmdline.startswith("cmd.exe /k call "))
        self.assertIn("deploy-openclash.cmd", cmdline)

        rb_args = ctrl.build_openclash_terminal_args("rollback", backup_dir=r"C:\My Backups\2026")
        self.assertEqual(
            rb_args,
            [
                "cmd.exe",
                "/k",
                "call",
                str(Path(r"F:\WorkBuddy AI\Clash") / "rollback.cmd"),
                "openclash",
                r"C:\My Backups\2026",
            ],
        )

    def test_launch_openclash_terminal_elevates_only_on_low_integrity(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 平台验证")
        ctrl = tray_controller.TrayController(
            root=Path(r"F:\WorkBuddy AI\Clash"), reg_backend=FakeRegBackend()
        )
        with mock.patch("tray_controller.subprocess.Popen") as mock_popen:
            ctrl.launch_openclash_terminal("deploy", integrity_fn=lambda: "medium")
        mock_popen.assert_called_once()

        with mock.patch("tray_controller.ctypes.windll.shell32.ShellExecuteW", return_value=42) as mock_se, \
                mock.patch("tray_controller.subprocess.Popen") as mock_popen:
            ctrl.launch_openclash_terminal("deploy", integrity_fn=lambda: "low")
        mock_popen.assert_not_called()
        mock_se.assert_called_once()
        self.assertEqual(mock_se.call_args[0][1], "runas")
        self.assertEqual(mock_se.call_args[0][2], "cmd.exe")
        self.assertIn("deploy-openclash.cmd", mock_se.call_args[0][3])

    def test_hidden_subprocess_kwargs_used_by_powershell_and_ssh(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 平台验证 CREATE_NO_WINDOW")
        kwargs = win_ps.hidden_subprocess_kwargs()
        self.assertEqual(kwargs.get("creationflags"), subprocess.CREATE_NO_WINDOW)
        si = kwargs.get("startupinfo")
        self.assertIsNotNone(si)
        self.assertTrue(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
        self.assertEqual(si.wShowWindow, 0)

        fake_completed = SimpleNamespace(returncode=0, stdout="ok\n", stderr="")
        with mock.patch("win_ps.subprocess.run", return_value=fake_completed) as mock_run:
            self.assertEqual(win_ps.default_powershell("Write-Output ok"), "ok")
        cmd = mock_run.call_args[0][0]
        self.assertIn("-WindowStyle", cmd)
        self.assertIn("Hidden", cmd)
        self.assertEqual(mock_run.call_args[1].get("creationflags"), subprocess.CREATE_NO_WINDOW)

        fake_ssh_completed = SimpleNamespace(
            args=["ssh", "root@192.168.2.10", "true"], returncode=0, stdout=b"ok\n", stderr=b""
        )
        with mock.patch("platform_ssh.subprocess.run", return_value=fake_ssh_completed) as mock_ssh_run:
            runner = platform_ssh.SshRunner()
            res = runner._subprocess_runner(["ssh", "root@192.168.2.10", "true"], None, 5)
        self.assertEqual(res.stdout, "ok\n")
        self.assertEqual(mock_ssh_run.call_args[1].get("creationflags"), subprocess.CREATE_NO_WINDOW)

    def test_autostart_falls_back_to_startup_shortcut_when_registry_blocked(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 平台验证启动文件夹回退")
        with tempfile.TemporaryDirectory() as tmp:
            shortcut = Path(tmp) / "Startup" / "ClashPlatformTray.lnk"
            ps_calls = []

            def fake_ps(script):
                ps_calls.append(script)
                shortcut.parent.mkdir(parents=True, exist_ok=True)
                shortcut.write_bytes(b"fake-lnk")
                return ""

            backend = tray_controller._WinRegBackend(
                root=ROOT, shortcut_path=shortcut, ps_runner=fake_ps
            )
            with mock.patch.object(backend, "_reg_get", return_value=None), \
                    mock.patch.object(backend, "_reg_set", side_effect=PermissionError("access denied")), \
                    mock.patch.object(backend, "_reg_delete") as reg_del:
                self.assertIsNone(backend.get())
                mode = backend.set(tray_controller.autostart_command(ROOT))
                self.assertEqual(mode, "startup_shortcut")
                self.assertEqual(len(ps_calls), 1)
                self.assertIn("CreateShortcut", ps_calls[0])
                self.assertEqual(backend.get(), str(shortcut))
                backend.delete()
                reg_del.assert_called_once()
                self.assertFalse(shortcut.exists())
                self.assertIsNone(backend.get())

    def test_autostart_elevates_when_low_integrity_blocks_both_registry_and_shortcut(self):
        if os.name != "nt":
            self.skipTest("仅 Windows 平台验证 Low 完整性按需提权")
        with tempfile.TemporaryDirectory() as tmp:
            shortcut = Path(tmp) / "Startup" / "ClashPlatformTray.lnk"
            state = {"value": None}
            elevated_calls = []

            def fake_elevate(enabled, root, shortcut_path):
                elevated_calls.append((enabled, Path(root), shortcut_path))
                state["value"] = tray_controller.autostart_command(root) if enabled else None

            backend = tray_controller._WinRegBackend(
                root=ROOT,
                shortcut_path=shortcut,
                ps_runner=lambda _script: (_ for _ in ()).throw(PermissionError("low integrity")),
                elevate_fn=fake_elevate,
            )
            with mock.patch.object(backend, "_reg_get", side_effect=lambda: state["value"]), \
                    mock.patch.object(backend, "_reg_set", side_effect=PermissionError("WinError 5")), \
                    mock.patch.object(backend, "_reg_delete"):
                mode = backend.set(tray_controller.autostart_command(ROOT))
                self.assertEqual(mode, "elevated")
                self.assertEqual(len(elevated_calls), 1)
                self.assertTrue(elevated_calls[0][0])
                self.assertEqual(backend.get(), tray_controller.autostart_command(ROOT))

                backend.delete()
                self.assertEqual(len(elevated_calls), 2)
                self.assertFalse(elevated_calls[1][0])
                self.assertIsNone(backend.get())

    def test_build_elevated_autostart_args(self):
        root = Path(r"F:\WorkBuddy AI\Clash")
        shortcut = Path(r"C:\Users\Administrator\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\ClashPlatformTray.lnk")
        err_file = Path(r"C:\Temp\err.log")
        args = tray_controller.build_elevated_autostart_args(
            True, root=root, shortcut_path=shortcut, error_file=err_file
        )
        self.assertEqual(args[1:3], ["--set-autostart", "on"])
        self.assertIn(str(root), args)
        self.assertIn(str(shortcut), args)
        self.assertIn(str(err_file), args)

    def test_main_set_autostart_writes_error_file_when_stderr_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            err_file = Path(tmp) / "err.log"
            with mock.patch("tray_controller._WinRegBackend.set", side_effect=tray_controller.PlatformError("策略拦截")), \
                    mock.patch.object(tray_controller.sys, "stderr", None):
                rc = tray_controller.main([
                    "--set-autostart", "on", "--root", str(ROOT), "--error-file", str(err_file)
                ])
            self.assertEqual(rc, 1)
            self.assertEqual(err_file.read_text(encoding="utf-8"), "策略拦截")

    def test_normalize_menu_item_handles_none_separators_and_items(self):
        self.assertEqual(win_tray.normalize_menu_item(None), (None, None))
        self.assertEqual(win_tray.normalize_menu_item((None, None)), (None, None))
        cb = lambda: None
        self.assertEqual(win_tray.normalize_menu_item(("退出", cb)), ("退出", cb))

    def test_tray_stop_is_idempotent_without_window(self):
        tray = win_tray.Win32TrayIcon("Test", [("退出", lambda: None), None])
        tray.stop()
        tray.stop()
        self.assertIsNone(tray._hwnd)

    def test_build_status_ico_produces_valid_ico_bytes(self):
        ico = win_tray.build_status_ico(win_tray.STATUS_COLORS["ok"], size=16)
        # ICO 文件头：reserved=0, type=1 (icon), count=1
        self.assertEqual(ico[:6], b"\x00\x00\x01\x00\x01\x00")
        self.assertGreater(len(ico), 1000)


if __name__ == "__main__":
    unittest.main()
