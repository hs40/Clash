"""F8 Windows 桌面 GUI / 托盘控制层与内存 ICO 生成单元测试（纯离线，不弹窗）。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import tray_controller  # noqa: E402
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

    def test_build_status_ico_produces_valid_ico_bytes(self):
        ico = win_tray.build_status_ico(win_tray.STATUS_COLORS["ok"], size=16)
        # ICO 文件头：reserved=0, type=1 (icon), count=1
        self.assertEqual(ico[:6], b"\x00\x00\x01\x00\x01\x00")
        self.assertGreater(len(ico), 1000)


if __name__ == "__main__":
    unittest.main()
