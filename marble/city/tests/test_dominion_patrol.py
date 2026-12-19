import importlib.util
import unittest
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), STEPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


discover = _load("dominion-discover")
topgrade = _load("dominion-topgrade")
profile = _load("dominion-profile")
upstream = _load("dominion-upstream")


class DominionPatrolTest(unittest.TestCase):
    def test_discover_excludes_work_mac_and_includes_windows(self):
        # Sample fleet: the live manifest has no Windows peer since
        # desktop-6071t21 was sold (2026-12-19); the Windows path stays.
        fleet = {
            "exclude_hosts": ["m-02877"],
            "peers": [
                {"host": "desktop-6071t21", "os": "windows", "topgrade": True},
                {"host": "m-02877", "os": "macos"},
            ],
        }
        ts = {
            "Self": {"HostName": "loving-kypris", "OS": "linux"},
            "Peer": {
                "a": {"HostName": "desktop-6071t21", "OS": "windows", "Online": True},
                "b": {"HostName": "m-02877", "OS": "macOS", "Online": True},
            },
        }
        res = discover.discover_peers(fleet=fleet, ts_status=ts, ssh_probe=lambda p: True)
        hosts = {p["host"] for p in res["peers"]}
        self.assertIn("desktop-6071t21", hosts)
        self.assertNotIn("m-02877", hosts)

    def test_live_manifest_retires_sold_windows_pc(self):
        fleet = discover.load_fleet()
        self.assertNotIn("desktop-6071t21", {p["host"] for p in fleet["peers"]})
        ts = {"Self": {"HostName": "loving-kypris", "OS": "linux"},
              "Peer": {"a": {"HostName": "desktop-6071t21", "OS": "windows", "Online": True}}}
        res = discover.discover_peers(fleet=fleet, ts_status=ts, ssh_probe=lambda p: True)
        self.assertNotIn("desktop-6071t21", {p["host"] for p in res["peers"]})
        self.assertIn("desktop-6071t21", res["excluded"])
        self.assertIn("m-02877", res["excluded"])

    def test_topgrade_windows_uses_powershell_and_detects_failures(self):
        win_peer = {"host": "desktop-6071t21", "os": "windows", "topgrade": True, "online": True}
        cmd = topgrade.build_topgrade_command(win_peer)
        self.assertIn("powershell", " ".join(cmd).lower())
        res = topgrade.run_shepherd(
            [win_peer],
            runner=lambda c, p: (1, "winget: FAILED\n", ""),
        )
        self.assertFalse(res["all_ok"])
        self.assertEqual(res["results"][0]["status"], "failed")
        self.assertIn("winget: FAILED", res["results"][0]["tail"])
        self.assertEqual(res["results"][0]["returncode"], 1)

    def test_topgrade_keeps_a_redacted_tail_and_no_diagnosis(self):
        out = "\n".join(f"line {i}" for i in range(100)) + "\nexport TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789\n"
        res = topgrade.parse_topgrade_output(1, out)
        self.assertEqual(len(res["tail"]), topgrade.TAIL_LINES)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "\n".join(res["tail"]))
        self.assertNotIn("failures", res)
        self.assertEqual(topgrade.parse_topgrade_output(0, "TOPGRADE_NOT_INSTALLED\n")["status"], "skipped")

    def test_profile_detects_cpu_papercut_against_baseline(self):
        procs = profile.parse_linux_ps("PID %CPU %MEM COMMAND\n123 78.4 2.1 tracker-miner\n124 1.0 0.5 sshd\n")
        anomalies, new_base = profile.detect_anomalies("mahakala", procs, {"mahakala": {"tracker-miner": 5.0}})
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0]["process"], "tracker-miner")
        self.assertGreater(new_base["tracker-miner"], 5.0)

    def test_upstream_deduplicates_and_stages_or_files(self):
        anom = {"host": "mahakala", "process": "tracker-miner", "cpu": 78.4, "baseline_cpu": 5.0}
        dup = upstream.file_upstream_issue("org/repo", anom, existing_titles=["tracker-miner runaway CPU"])
        self.assertEqual(dup["status"], "duplicate")
        filed = upstream.file_upstream_issue("org/repo", anom, apply=True, runner=lambda cmd: "https://github.com/org/repo/issues/99")
        self.assertEqual(filed["status"], "filed")
        self.assertEqual(filed["url"], "https://github.com/org/repo/issues/99")


if __name__ == "__main__":
    unittest.main()
