"""P0 安全漏洞与 CI 完整性回归测试。"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ci_policy  # noqa: E402
import ci_report  # noqa: E402
import dns_guard  # noqa: E402
import platform_diff  # noqa: E402
import platform_ssh  # noqa: E402
import security_scan  # noqa: E402
import validate_dns  # noqa: E402
import verge_apply  # noqa: E402
import verge_global  # noqa: E402
import win_ps  # noqa: E402


class SecurityRegressionTest(unittest.TestCase):
    def test_verge_script_blocks_placeholder_injection_from_untrusted_exclusions(self):
        script = verge_global.build_script(
            ROOT, exclusions={"__RULES__": ["node-__DNS__-__URL_TEST__"]}
        )
        # 不可信订阅名/节点名里的占位符绝不能被二次替换展开。
        self.assertIn('"__RULES__"', script)
        self.assertIn('"node-__DNS__-__URL_TEST__"', script)

    def test_verge_restore_rejects_path_traversal_and_tampered_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            appdir = Path(tmp) / "app"
            backup_dir = Path(tmp) / "backup"
            (appdir / "profiles").mkdir(parents=True)
            backup_dir.mkdir()
            (backup_dir / "manifest.yaml").write_text(
                "files:\n  '../evil.txt': {sha256: '00'}\n", encoding="utf-8"
            )
            with self.assertRaises(verge_apply.ApplyError):
                verge_apply.restore(appdir, backup_dir)

            # 篡改备份文件内容时 SHA-256 必须拦截
            (backup_dir / "profiles").mkdir()
            (backup_dir / "profiles" / "Merge.yaml").write_text("tampered", encoding="utf-8")
            (backup_dir / "manifest.yaml").write_text(
                "files:\n  profiles/Merge.yaml:\n    sha256: '" + "a" * 64 + "'\n",
                encoding="utf-8",
            )
            with self.assertRaises(verge_apply.ApplyError) as ctx:
                verge_apply.restore(appdir, backup_dir)
            self.assertIn("SHA-256", str(ctx.exception))

    def test_verge_set_setting_handles_backslashes_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "verge.yaml"
            cfg.write_text("path: old\n", encoding="utf-8")
            verge_apply.set_setting(cfg, "path", r"C:\Users\1\test")
            self.assertIn(r'path: "C:\\Users\\1\\test"', cfg.read_text(encoding="utf-8"))

    def test_ci_report_records_failing_subtest_as_failure(self):
        class SampleCase(unittest.TestCase):
            def test_sub(self):
                with self.subTest(i=1):
                    self.assertEqual(1, 2)

        suite = unittest.TestSuite([SampleCase("test_sub")])
        result = ci_report._RecordingResult()
        suite.run(result)
        self.assertEqual(len(result.records), 1)
        self.assertEqual(result.records[0]["status"], "失败")
        self.assertIn("AssertionError", result.records[0]["detail"])

    def test_dns_guard_rejects_port_5353_and_wildcard_removal(self):
        rule = {
            "DisplayName": dns_guard.rule_name("UDP"),
            "Enabled": "True",
            "Direction": "Outbound",
            "Action": "Block",
            "Protocol": "UDP",
            "RemoteAddress": dns_guard.REMOTE_ADDRESS,
            "RemotePort": "5353",
            "Profile": "Any",
        }
        self.assertFalse(dns_guard.is_expected(rule, "UDP"))
        with self.assertRaises(ValueError):
            dns_guard.build_remove_script("Clash DNS Guard*")

    def test_ssh_runner_prevents_option_injection(self):
        with self.assertRaises(platform_ssh.SshError):
            platform_ssh.SshRunner(host="192.168.2.10", user="-oProxyCommand=calc")
        runner = platform_ssh.SshRunner(host="192.168.2.10", user="root")
        args = runner.args("echo ok")
        self.assertIn("--", args)
        self.assertLess(args.index("--"), args.index("root@192.168.2.10"))

    def test_platform_diff_redacts_case_insensitive_and_url_tokens(self):
        url_secret = "super" + "secret123"
        redacted = platform_diff.redact_config(
            {
                "authentication": ["user:pass"],
                "nested": {"Authorization": "Bearer " + "val" * 4, "psk": "abc"},
                "rule-providers": {
                    "p1": {
                        "url": "https://user:pass@example.com/list?" + "token=" + url_secret,
                        "payload": ["a"],
                    }
                },
            }
        )
        self.assertEqual(redacted["authentication"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["Authorization"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["psk"], "[REDACTED]")
        self.assertNotIn(url_secret, redacted["rule-providers"]["p1"]["url"])
        self.assertNotIn("user:pass", redacted["rule-providers"]["p1"]["url"])

    def test_security_scan_detects_json_secrets_github_pat_and_angle_passwords(self):
        sample = "\n".join([
            '{"api_' + 'key": "real_json_' + 'val_987654"}',
            "pass" + "word: real<pass>" + "word123",
            "tok" + "en: " + "github_pat_" + "11ABCDEFG_0123456789abcdef",
            'pass' + 'word: "my spaced ' + 'val value"',
            "pass" + "word: <PLACEHOLDER>",
        ])
        findings = security_scan.scan_text(sample, "sample.json")
        # 前 4 行应命中（第 3 行同时命中 GitHub Token 与疑似密钥赋值），第 5 行 <PLACEHOLDER> 应放行
        hit_lines = {int(item.split(":")[1]) for item in findings}
        self.assertEqual(hit_lines, {1, 2, 3, 4})

    def test_ci_policy_blocks_job_permissions_and_bracket_secrets(self):
        bad_wf = """
name: CI
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  test:
    runs-on: windows-latest
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - run: echo ${{ secrets['TOKEN'] }}
"""
        errors = ci_policy.check_workflow(bad_wf)
        self.assertTrue(any("Secrets" in e for e in errors), errors)
        self.assertTrue(any("job test 的 permissions" in e for e in errors), errors)

    def test_validate_dns_self_reference_avoids_port_prefix_false_positive(self):
        self.assertFalse(validate_dns._is_dns_self_reference("127.0.0.1:10530", "0.0.0.0", 1053))
        self.assertTrue(validate_dns._is_dns_self_reference("127.0.0.1", "0.0.0.0", 53))

    def test_win_ps_quote_escapes_unicode_single_quotes(self):
        quoted = win_ps.ps_quote("a'b\u2019c")
        self.assertEqual(quoted, "'a''b\u2019\u2019c'")


if __name__ == "__main__":
    unittest.main()
