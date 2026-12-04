import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), STEPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cf = _load("cloudflare-audit")
pb = _load("porkbun")
twin = _load("edge-twin")


class EdgeDomainsTest(unittest.TestCase):
    def test_cloudflare_zone_audit(self):
        res = cf.audit_zones(fetcher=lambda path, token=None: {
            "result": [{"id": "z1", "name": "example.com", "status": "active", "paused": False, "name_servers": ["ns1"]}]
        })
        self.assertEqual(res["zone_count"], 1)
        self.assertTrue(res["all_active"])

    def test_porkbun_blocks_unconfirmed_billable_and_allows_dry_run(self):
        with self.assertRaises(pb.GuardrailBlocked):
            pb.call_api("domain/create", {"domain": "test.dev"}, dry_run=False, owner_confirmed=False)
        sent = {}
        pb.call_api("domain/create", {"domain": "test.dev"}, dry_run=True,
                    transport=lambda url, body: sent.update(body) or {"status": "SUCCESS"})
        self.assertTrue(sent.get("dryRun"))

    def test_porkbun_renewal_horizon_alerts(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        alerts = pb.check_renewals([
            {"domain": "soon.dev", "expireDate": "2026-12-20 00:00:00", "autoRenew": "0"},
            {"domain": "later.dev", "expireDate": "2027-06-01 00:00:00", "autoRenew": "1"},
        ], now=now)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["domain"], "soon.dev")
        self.assertFalse(alerts[0]["autoRenew"])

    def test_edge_twin_classifies_power_vs_host_panic(self):
        self.assertEqual(twin.classify_outage(False, False, False)["verdict"], "isp_or_power_outage")
        self.assertEqual(twin.classify_outage(False, True, True)["verdict"], "host_panic")
        self.assertEqual(twin.classify_outage(True, True, True)["verdict"], "healthy")


if __name__ == "__main__":
    unittest.main()
