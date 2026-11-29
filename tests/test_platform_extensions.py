"""F3（一键回滚与备份列表）、F4（双端总览与漂移检测）、F7（GeoIP 锁定）测试。"""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_mihomo  # noqa: E402
import platform_overview  # noqa: E402
import platform_state  # noqa: E402
import verge_global  # noqa: E402
from yaml_io import PlatformError  # noqa: E402


class BackupsListTest(unittest.TestCase):
    def test_list_backups_orders_latest_first_and_resolves_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            b1 = state / "windows" / "backups" / "20261128-100000-000001"
            b2 = state / "windows" / "backups" / "20261129-120000-000002"
            b1.mkdir(parents=True)
            b2.mkdir(parents=True)
            (b1 / "manifest.yaml").write_text("created: '2026-11-28'\nfiles: {a: {}}\n", encoding="utf-8")
            (b2 / "manifest.yaml").write_text("created: '2026-11-29'\nfiles: {a: {}, b: {}}\n", encoding="utf-8")

            items = platform_state.list_backups("windows", state=state, limit=5)
            self.assertEqual(len(items), 2)
            self.assertTrue(items[0]["latest"])
            self.assertFalse(items[1]["latest"])
            self.assertEqual(items[0]["name"], "20261129-120000-000002")
            self.assertEqual(platform_state.latest_backup("windows", state=state), b2)

    def test_latest_backup_raises_when_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(platform_state.StateError):
                platform_state.latest_backup("openclash", state=Path(tmp))


class OverviewAndDriftTest(unittest.TestCase):
    def test_windows_drift_detects_in_sync_and_out_of_sync(self):
        rules = verge_global.load_rules(ROOT)
        groups = [{"name": name} for name in verge_global.GROUP_ORDER]
        synced = platform_overview.check_windows_drift(
            {"rules": rules, "proxy-groups": groups}, root=ROOT
        )
        self.assertTrue(synced["in_sync"])

        drifted = platform_overview.check_windows_drift(
            {"rules": rules[:-1], "proxy-groups": groups}, root=ROOT
        )
        self.assertFalse(drifted["in_sync"])
        self.assertTrue(any("规则已漂移" in r for r in drifted["reasons"]))

    def test_overview_gracefully_degrades_when_openclash_unreachable(self):
        def fake_win():
            return {
                "platform": "windows",
                "reachable": True,
                "ok": True,
                "status": {"ok": True, "dns_guard_ok": True, "config": {"mixed_port": 7897, "proxies": 10, "rules": 27}},
                "drift": {"in_sync": True, "reasons": []},
            }

        def failing_oc_status(_ssh):
            raise PlatformError("ssh timeout")

        oc_res = platform_overview.collect_openclash_overview(None, status_fn=failing_oc_status)
        self.assertFalse(oc_res["reachable"])
        overview = platform_overview.collect_overview(
            root=ROOT,
            windows_collector=fake_win,
            openclash_collector=lambda: oc_res,
        )
        self.assertFalse(overview["all_ok"])
        rendered = platform_overview.render_overview(overview)
        self.assertIn("windows：正常", rendered)
        self.assertIn("openclash：不可达", rendered)


class GeoipManifestTest(unittest.TestCase):
    def test_loads_repo_geoip_manifest_and_verifies_hash(self):
        manifest = check_mihomo.load_geoip_manifest(ROOT / "security" / "geoip.yaml")
        self.assertEqual(manifest["filename"], "Country.mmdb")
        self.assertEqual(len(manifest["sha256"]), 64)

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "Country.mmdb"
            sample.write_bytes(b"fake-mmdb")
            good_manifest = dict(manifest, sha256=hashlib.sha256(b"fake-mmdb").hexdigest())
            self.assertEqual(check_mihomo.verify_geoip(sample, good_manifest), good_manifest["sha256"])
            with self.assertRaises(check_mihomo.MihomoError):
                check_mihomo.verify_geoip(sample, manifest)


if __name__ == "__main__":
    unittest.main()
