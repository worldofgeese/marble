import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(ASSETS / "steps"))

import fleet_actions  # noqa: E402


class FleetActionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = Path(self.tmp.name) / "fleet-actions.jsonl"
        self.orig_audit = fleet_actions.AUDIT_LOG
        fleet_actions.AUDIT_LOG = self.audit

    def tearDown(self):
        fleet_actions.AUDIT_LOG = self.orig_audit
        self.tmp.cleanup()

    def test_mother_restart_rejects_shell_injection(self):
        with self.assertRaises(ValueError):
            fleet_actions.mother_restart("foo; rm -rf /")

    def test_mother_restart_verifies_healthy_and_audits(self):
        def fake_ssh(host, cmd, timeout=30):
            if "docker inspect" in cmd:
                return (0, "running|healthy|0", "")
            if "docker restart" in cmd:
                return (0, "marble-canary", "")
            return (1, "", "unexpected")

        res = fleet_actions.mother_restart("marble-canary", ssh_fn=fake_ssh, sleep_fn=lambda _: None)
        self.assertTrue(res["ok"])
        self.assertEqual(res["after"]["health"], "healthy")
        lines = self.audit.read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["target"], "marble-canary")

    def test_paphos_restart_unit_checks_forgejo_healthz(self):
        def fake_ssh(host, cmd, timeout=30):
            if "is-active" in cmd:
                return (0, "active", "")
            if "systemctl restart" in cmd:
                return (0, "", "")
            return (1, "", "unexpected")

        res = fleet_actions.paphos_restart_unit("forgejo.service", ssh_fn=fake_ssh, healthz_fn=lambda: True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["after"]["healthz"])

        res_bad = fleet_actions.paphos_restart_unit("forgejo.service", ssh_fn=fake_ssh, healthz_fn=lambda: False)
        self.assertFalse(res_bad["ok"])

    def test_router_set_channel_rejects_dfs(self):
        with self.assertRaises(ValueError):
            fleet_actions.router_set_channel("5G-2", 108)
        with self.assertRaises(ValueError):
            fleet_actions.router_set_channel("2.4G", 2)

    def test_router_wifi_enable_verifies_readback(self):
        fake = mock.MagicMock()
        fake.call.side_effect = [
            {"is_disabled": True},
            {},
            {"is_disabled": False},
        ]
        res = fleet_actions.router_wifi_enable(client=fake)
        self.assertTrue(res["ok"])
        self.assertEqual(res["after"]["is_disabled"], False)


if __name__ == "__main__":
    unittest.main()
