"""S1：平台 CLI 的子进程契约。"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "clash_platform.py"


class CliTest(unittest.TestCase):
    def run_cli(self, *args, stdin=subprocess.DEVNULL):
        state = Path(tempfile.mkdtemp(prefix="clash-platform-state-")) / "state"
        env = os.environ.copy()
        env.update({
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "CLASH_PLATFORM_STATE": str(state),
        })
        env.pop("CLASH_NODE_SOURCE", None)
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            stdin=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(ROOT),
            timeout=30,
        )
        return completed, state

    def test_help_exits_zero(self):
        completed, _ = self.run_cli("--help")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage", completed.stdout.lower())

    def test_unknown_platform_is_argument_error(self):
        completed, _ = self.run_cli("plan", "--platform", "router")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("invalid choice", completed.stderr.lower())

    def test_unknown_command_is_argument_error(self):
        completed, _ = self.run_cli("destroy", "--platform", "windows")
        self.assertEqual(completed.returncode, 2)

    def test_default_command_is_plan_and_writes_nothing(self):
        completed, state = self.run_cli(
            "--platform", "openclash",
            "--node-source", str(ROOT / "missing-node-source.yaml"),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("节点来源", completed.stderr)
        self.assertFalse(state.exists())

    def test_deploy_without_apply_exits_4(self):
        completed, state = self.run_cli("deploy", "--platform", "windows")
        self.assertEqual(completed.returncode, 4)
        self.assertIn("--apply", completed.stderr)
        self.assertFalse(state.exists())

    def test_deploy_without_confirmation_exits_4_before_side_effects(self):
        completed, state = self.run_cli("deploy", "--platform", "windows", "--apply")
        self.assertEqual(completed.returncode, 4)
        self.assertIn("--yes", completed.stderr)
        self.assertFalse(state.exists())

    def test_yes_skips_prompt_and_reaches_plan(self):
        completed, state = self.run_cli(
            "deploy", "--platform", "openclash", "--apply", "--yes",
            "--node-source", str(ROOT / "missing-node-source.yaml"),
        )
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertNotEqual(completed.returncode, 4)
        self.assertIn("节点来源", completed.stderr)
        self.assertFalse(state.exists())

    def test_rollback_requires_backup_dir(self):
        completed, state = self.run_cli("rollback", "--platform", "windows", "--yes")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("--backup-dir", completed.stderr)
        self.assertFalse(state.exists())

    def test_openclash_plan_defaults_to_remote_nodes_without_node_source(self):
        cli = load_platform_module()
        parser = cli._parser()
        args = parser.parse_args(["plan", "--platform", "openclash", "--json"])
        fake_plan = {
            "built": {
                "dns_listen": "127.0.0.1:7874",
                "total": 2,
                "usable": 2,
                "static_bad": [],
                "node_source_mode": "remote",
                "node_source": "/etc/openclash/config/clash-platform.yaml",
            },
            "state": {"config_path": "/etc/openclash/config/clash-platform.yaml"},
            "summary": {"has_changes": False},
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLASH_NODE_SOURCE", None)
            with mock.patch.object(cli.platform_openclash, "plan_openclash", return_value=fake_plan) as mock_plan, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                code = cli.cmd_plan(args, parser)
        self.assertEqual(code, 0)
        self.assertIsNone(mock_plan.call_args[0][1])
        self.assertIn('"node_source_mode": "remote"', stdout.getvalue())


import argparse
import importlib.util
import io
from unittest import mock

sys.path.insert(0, str(ROOT / "scripts"))

import platform_diff  # noqa: E402


def load_platform_module():
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("platform_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DeployFlowTest(unittest.TestCase):
    def test_no_change_deploy_stops_without_confirmation_or_state(self):
        cli = load_platform_module()
        summary = platform_diff.summarize_config({}, {})
        plan = {"summary": summary, "diff": "配置内容无变化\n"}
        args = argparse.Namespace(
            platform="windows",
            apply=True,
            yes=True,
            state=str(Path(tempfile.mkdtemp(prefix="clash-platform-state-")) / "state"),
            json=False,
            diff=False,
            appdir=None,
            mihomo=None,
            workdir=None,
            profile=None,
            node_source=None,
            backup_dir=None,
            root=str(ROOT),
        )
        parser = argparse.ArgumentParser()
        with mock.patch.object(cli, "_make_plan", return_value=plan), \
                mock.patch.object(cli.platform_state, "create_run") as create_run, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            code = cli.cmd_deploy(args, parser)
        self.assertEqual(code, 0)
        create_run.assert_not_called()
        self.assertIn("没有需要变更", stdout.getvalue())

    def test_openclash_deploy_prompts_one_time_auth_when_proxy_returns_407(self):
        cli = load_platform_module()
        state_dir = Path(tempfile.mkdtemp(prefix="clash-platform-state-")) / "state"
        summary = platform_diff.summarize_config(
            {"rules": ["MATCH,PROXY"]},
            {"rules": ["DOMAIN,example.com,DIRECT", "MATCH,PROXY"]},
            files=["/etc/openclash/config/clash-platform.yaml"],
        )
        plan = {
            "built": {"dns_listen": "127.0.0.1:7874", "total": 1, "usable": 1, "static_bad": [],
                      "node_source_mode": "remote", "node_source": "/etc/openclash/config/clash-platform.yaml"},
            "state": {"config_path": "/etc/openclash/config/clash-platform.yaml"},
            "summary": summary,
            "diff": "changed\n",
        }
        args = argparse.Namespace(
            platform="openclash", apply=True, yes=True, state=state_dir,
            json=False, diff=False, appdir=None, mihomo=None, workdir=None,
            profile=None, node_source=None, backup_dir=None, root=ROOT,
        )
        parser = argparse.ArgumentParser()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLASH_PROXY_AUTH", None)
            with mock.patch.object(cli, "_make_plan", return_value=plan), \
                    mock.patch.object(cli, "_ssh", return_value=object()), \
                    mock.patch.object(cli, "_stdin_is_console", return_value=True), \
                    mock.patch.object(cli.platform_openclash, "proxy_requires_auth", return_value=True), \
                    mock.patch("builtins.input", return_value="u"), \
                    mock.patch.object(cli.getpass, "getpass", return_value="p"), \
                    mock.patch.object(cli.platform_openclash, "verify_proxy_auth", return_value=(True, None)), \
                    mock.patch.object(cli.platform_openclash, "apply_openclash", return_value={"ok": True}), \
                    mock.patch.object(cli.platform_openclash, "verify_openclash", return_value={"passed": True}) as mock_verify, \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                code = cli.cmd_deploy(args, parser)
        self.assertEqual(code, 0)
        self.assertEqual(mock_verify.call_args.kwargs["proxy_auth"], "u:p")
        self.assertNotIn("CLASH_PROXY_AUTH", os.environ)
        # 报告文件不得记录一次性凭据
        reports = list(state_dir.rglob("report.json"))
        self.assertEqual(len(reports), 1)
        self.assertNotIn("u:p", reports[0].read_text(encoding="utf-8"))

    def test_openclash_deploy_aborts_before_apply_when_proxy_auth_precheck_fails(self):
        cli = load_platform_module()
        state_dir = Path(tempfile.mkdtemp(prefix="clash-platform-state-")) / "state"
        summary = platform_diff.summarize_config(
            {"rules": ["MATCH,PROXY"]},
            {"rules": ["DOMAIN,example.com,DIRECT", "MATCH,PROXY"]},
            files=["/etc/openclash/config/clash-platform.yaml"],
        )
        plan = {
            "built": {"dns_listen": "127.0.0.1:7874", "total": 1, "usable": 1, "static_bad": [],
                      "node_source_mode": "remote", "node_source": "/etc/openclash/config/clash-platform.yaml"},
            "state": {"config_path": "/etc/openclash/config/clash-platform.yaml"},
            "summary": summary,
            "diff": "changed\n",
        }
        args = argparse.Namespace(
            platform="openclash", apply=True, yes=True, state=state_dir,
            json=False, diff=False, appdir=None, mihomo=None, workdir=None,
            profile=None, node_source=None, backup_dir=None, root=ROOT,
        )
        parser = argparse.ArgumentParser()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLASH_PROXY_AUTH", None)
            with mock.patch.object(cli, "_make_plan", return_value=plan), \
                    mock.patch.object(cli, "_ssh", return_value=object()), \
                    mock.patch.object(cli, "_stdin_is_console", return_value=True), \
                    mock.patch.object(cli.platform_openclash, "proxy_requires_auth", return_value=True), \
                    mock.patch("builtins.input", return_value=""), \
                    mock.patch.object(cli.platform_openclash, "apply_openclash") as mock_apply, \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code = cli.cmd_deploy(args, parser)
        self.assertEqual(code, cli.EXIT_UNCONFIRMED)
        mock_apply.assert_not_called()
        self.assertFalse(state_dir.exists())


class IntegrityGuardTest(unittest.TestCase):
    def test_reports_low_integrity_with_actionable_message(self):
        cli = load_platform_module()
        with mock.patch.object(cli.platform_windows, "integrity_level", return_value="low"):
            message = cli._windows_admin_error()
        self.assertIn("管理员权限", message)
        self.assertIn("low", message)
        self.assertIn("deploy-windows.cmd", message)

    def test_accepts_high_integrity(self):
        cli = load_platform_module()
        with mock.patch.object(cli.platform_windows, "integrity_level", return_value="high"):
            self.assertIsNone(cli._windows_admin_error())

    def test_deploy_refuses_windows_before_creating_state(self):
        cli = load_platform_module()
        plan = {"summary": {"has_changes": True}, "diff": "x"}
        args = argparse.Namespace(
            platform="windows",
            apply=True,
            yes=True,
            state=str(Path(tempfile.mkdtemp(prefix="clash-platform-state-")) / "state"),
            json=False,
            diff=False,
            appdir=None,
            mihomo=None,
            workdir=None,
            profile=None,
            node_source=None,
            backup_dir=None,
            root=str(ROOT),
        )
        parser = argparse.ArgumentParser()
        with mock.patch.object(cli, "_make_plan", return_value=plan), \
                mock.patch.object(cli, "_windows_admin_error", return_value="需要管理员权限"), \
                mock.patch.object(cli.platform_state, "create_run") as create_run, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code = cli.cmd_deploy(args, parser)
        self.assertEqual(code, 1)
        create_run.assert_not_called()
        self.assertIn("管理员权限", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
