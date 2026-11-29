"""F1 分流诊断引擎单元测试（explain.py + clash_platform.py explain）。"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import explain  # noqa: E402


class NormalizeTargetTest(unittest.TestCase):
    def test_strips_url_port_and_trailing_dot(self):
        self.assertEqual(explain.normalize_target("https://ChatGPT.com:443/chat"), ("chatgpt.com", "domain"))
        self.assertEqual(explain.normalize_target("example.com."), ("example.com", "domain"))
        self.assertEqual(explain.normalize_target("192.168.2.10:7893"), ("192.168.2.10", "ipv4"))

    def test_rejects_empty_target(self):
        with self.assertRaises(explain.ExplainError):
            explain.normalize_target("   ")


class ExplainRulesTest(unittest.TestCase):
    def test_matches_business_ai_domain_and_fake_ip(self):
        res = explain.explain_target("https://chatgpt.com/g/test", root=ROOT)
        self.assertEqual(res["layer"], "business")
        self.assertEqual(res["policy"], "OpenAI")
        self.assertTrue(res["fake_ip"])
        self.assertIsNone(res["fake_ip_filter"])

    def test_matches_fake_ip_filter_bypass(self):
        res = explain.explain_target("router.lan", root=ROOT)
        self.assertFalse(res["fake_ip"])
        self.assertEqual(res["fake_ip_filter"], "*.lan")

    def test_matches_inline_geosite_cn_provider(self):
        res = explain.explain_target("www.baidu.com", root=ROOT)
        self.assertEqual(res["layer"], "base")
        self.assertEqual(res["rule"], "RULE-SET,geosite-cn,DIRECT")
        self.assertEqual(res["policy"], "DIRECT")
        self.assertIsNotNone(res["provider_match"])

    def test_matches_private_ip_cidr(self):
        res = explain.explain_target("192.168.2.10", root=ROOT)
        self.assertEqual(res["kind"], "ipv4")
        self.assertEqual(res["policy"], "DIRECT")

    def test_fallback_match_and_live_resolution(self):
        def fake_select(_cfg, start_group="PROXY"):
            return {"name": "HK-01", "type": "Shadowsocks", "path": [start_group, "香港节点", "HK-01"]}

        res = explain.explain_target(
            "unknown-overseas-site.org",
            root=ROOT,
            live=True,
            selected_fn=fake_select,
        )
        self.assertEqual(res["layer"], "fallback")
        self.assertEqual(res["policy"], "PROXY")
        self.assertEqual(res["live"]["node"], "HK-01")
        text = explain.render_explain(res)
        self.assertIn("HK-01", text)

    def test_cli_explain_json_output(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "clash_platform.py"), "explain", "chatgpt.com", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["policy"], "OpenAI")


if __name__ == "__main__":
    unittest.main()
