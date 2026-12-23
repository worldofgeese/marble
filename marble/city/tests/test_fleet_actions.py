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
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402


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



class SshTest(unittest.TestCase):
    """fleet_actions._ssh goes through the ssh adapter."""

    def test_output_is_stripped_and_the_timeout_passed(self):
        peer = FakeRemotePeer(default=CommandResult(0, " running|healthy|0\n", " \n"))
        self.assertEqual(fleet_actions._ssh("mother", "docker inspect x", timeout=15, peer=peer),
                         (0, "running|healthy|0", ""))
        self.assertEqual(peer.calls, [("mother", "docker inspect x")])
        self.assertEqual(peer.options[0]["timeout"], 15)

    def test_a_timed_out_restart_is_a_failure_with_an_audit_entry(self):
        with tempfile.TemporaryDirectory() as d:
            audit = Path(d) / "audit.jsonl"
            peer = FakeRemotePeer(default=CommandResult(124, "", "timeout after 60s", kind="timed_out"))
            with mock.patch.object(fleet_actions, "PEER", peer), \
                    mock.patch.object(fleet_actions, "AUDIT_LOG", audit):
                res = fleet_actions.paphos_restart_unit("forgejo.service", healthz_fn=lambda: False)
            self.assertFalse(res["ok"])
            self.assertTrue(audit.read_text().strip())
        self.assertIn(("paphos", "sudo systemctl restart forgejo.service"), peer.calls)

if __name__ == "__main__":
    unittest.main()
