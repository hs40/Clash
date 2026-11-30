"""群晖 Container Manager (dockerd) 代理配置脚本的离线单元测试。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import synology_docker_proxy as sdp  # noqa: E402


SAMPLE_PROXY_CONF = """
proxy_user=nas_user
proxy_pwd=p@ss%w:rd/1
proxy_enabled=yes
auth_enabled=yes
https_host=192.168.2.10
https_port=7893
http_host=192.168.2.10
http_port=7893
""".strip()


class SynologyDockerProxyTest(unittest.TestCase):
    def test_parse_and_build_proxy_urls_encodes_credentials_and_systemd_percent(self):
        conf = sdp.parse_proxy_conf(SAMPLE_PROXY_CONF)
        http_url, https_url = sdp.build_proxy_urls(conf)
        self.assertEqual(http_url, https_url)
        self.assertIn("nas_user:p%40ss%25w%3Ard%2F1@192.168.2.10:7893", http_url)

        dropin = sdp.render_dropin(http_url, https_url)
        # systemd 中 % 必须双写为 %%
        self.assertIn("p%%40ss%%25w%%3Ard%%2F1@192.168.2.10:7893", dropin)
        self.assertIn("NO_PROXY=", dropin)
        self.assertIn("192.168.0.0/16", dropin)

        # 脱敏输出不得泄露凭据
        redacted = sdp.redact_url(http_url)
        self.assertEqual(redacted, "http://[REDACTED]@192.168.2.10:7893")
        self.assertNotIn("nas_user", redacted)

    def test_apply_and_rollback_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proxy_conf = base / "proxy.conf"
            proxy_conf.write_text(SAMPLE_PROXY_CONF + "\n", encoding="utf-8")
            dropin = base / "systemd" / "http-proxy.conf"
            dockerd = base / "dockerd.json"
            original_dockerd = {
                "data-root": "/volume1/@docker",
                "registry-mirrors": ["https://slow.mirror.example"],
            }
            dockerd.write_text(json.dumps(original_dockerd, indent=2), encoding="utf-8")

            calls = []

            def fake_runner(args, **_kwargs):
                calls.append(list(args))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            result = sdp.apply_proxy(
                proxy_conf=proxy_conf,
                dropin_file=dropin,
                dockerd_json=dockerd,
                backup_parent=base / "backups",
                restart=True,
                runner=fake_runner,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["http_proxy"], "http://[REDACTED]@192.168.2.10:7893")
            self.assertEqual(result["removed_mirrors"], ["https://slow.mirror.example"])
            self.assertTrue(dropin.is_file())
            self.assertNotIn("registry-mirrors", json.loads(dockerd.read_text(encoding="utf-8")))
            self.assertEqual(
                calls,
                [
                    ["systemctl", "daemon-reload"],
                    ["systemctl", "restart", sdp.SERVICE_NAME],
                ],
            )

            # 回滚应恢复原 dockerd.json 并删除新建的 drop-in
            rb = sdp.rollback_proxy(result["backup_dir"], restart=True, runner=fake_runner)
            self.assertTrue(rb["ok"])
            self.assertFalse(dropin.exists())
            self.assertEqual(
                json.loads(dockerd.read_text(encoding="utf-8")),
                original_dockerd,
            )


if __name__ == "__main__":
    unittest.main()
