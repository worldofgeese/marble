"""The dominion steps reach fleet peers through the ssh adapter (FakeRemotePeer
here). Fleet machines may lack timeout(1) or bash, so these calls go without a
host timeout; loving-kypris's tailscale read keeps one."""
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True

from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_peer", STEPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


discover = _load("dominion-discover")
topgrade = _load("dominion-topgrade")
profile = _load("dominion-profile")
whisper = _load("dominion-whisper")

PIXEL = {"host": "pixel-fold", "os": "linux", "user": "nix-on-droid", "port": 8022}


class DiscoverTest(unittest.TestCase):
    def test_the_probe_is_echo_ok_without_a_host_timeout(self):
        peer = FakeRemotePeer(default=CommandResult(255, "", "no route"))
        with mock.patch.object(discover, "PEER", peer):
            self.assertFalse(discover.default_ssh_probe(PIXEL))
        self.assertEqual(peer.calls, [("pixel-fold", "echo ok")])
        self.assertEqual({k: peer.options[0][k] for k in ("user", "port", "timeout", "host_timeout")},
                         {"user": "nix-on-droid", "port": 8022, "timeout": 10, "host_timeout": False})

    def test_tailscale_status_falls_back_to_loving_kypris(self):
        peer = FakeRemotePeer({("host", "tailscale status --json"): CommandResult(0, '{"Peer": {}}', "")})
        with mock.patch.object(discover.subprocess, "check_output", side_effect=OSError("no tailscale")):
            self.assertEqual(discover.fetch_tailscale_status(peer), '{"Peer": {}}')
            self.assertEqual(discover.fetch_tailscale_status(FakeRemotePeer(default=CommandResult(124, "", ""))),
                             "{}")
        self.assertNotIn("host_timeout", peer.options[0])


class TopgradeTest(unittest.TestCase):
    def test_topgrade_runs_through_the_adapter(self):
        peer = FakeRemotePeer(default=CommandResult(0, "done\n", ""))
        res = topgrade.run_shepherd([dict(PIXEL, topgrade=True)], ssh=peer)
        self.assertEqual(res["results"][0]["status"], "upgraded")
        self.assertEqual(peer.calls, [("pixel-fold", topgrade.topgrade_remote(PIXEL))])
        self.assertEqual((peer.options[0]["timeout"], peer.options[0]["host_timeout"]), (240, False))

    def test_no_ssh_or_a_timeout_is_a_failure_not_a_missing_topgrade(self):
        for result in (CommandResult(127, "", "No such file", kind="unreachable"),
                       CommandResult(124, "", "timeout after 240s", kind="timed_out")):
            with self.subTest(kind=result.kind):
                res = topgrade.run_shepherd([dict(PIXEL, topgrade=True)], ssh=FakeRemotePeer(default=result))
                self.assertEqual((res["results"][0]["status"], res["results"][0]["returncode"]), ("failed", 1))

    def test_the_runner_command_line_is_the_adapters(self):
        self.assertEqual(topgrade.build_topgrade_command(PIXEL), [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", "8022", "nix-on-droid@pixel-fold",
            topgrade.topgrade_remote(PIXEL)])


class ProfileAndWhisperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.peers = self.tmp / "peers.json"
        self.peers.write_text(json.dumps({"peers": [dict(PIXEL, reachable=True),
                                                    {"host": "gone", "os": "linux", "reachable": True}]}))

    def test_profile_samples_the_peers_that_answer(self):
        ps = "COMMAND %CPU %MEM\n1 1.0 1.0 bash\n"
        peer = FakeRemotePeer({("pixel-fold", "ps -eo comm,%cpu,%mem --sort=-%cpu | head -n 11"):
                               CommandResult(0, ps, "")}, default=CommandResult(255, "", "down"))
        out = profile.run_step(self.peers, self.tmp / "out.json", self.tmp / "base.json", peer=peer)
        self.assertEqual(out["metadata"]["marble.profile_sampled"], "pixel-fold")
        self.assertEqual([o["host_timeout"] for o in peer.options], [False, False])

    def test_whisper_reads_df_on_each_peer(self):
        peer = FakeRemotePeer(default=CommandResult(0, "", ""))
        whisper.run_step(self.peers, self.tmp / "out.json", peer=peer, renewals=list)
        self.assertEqual(peer.calls, [("pixel-fold", whisper.DF), ("gone", whisper.DF)])
        self.assertEqual(peer.options[0]["port"], 8022)


    def test_whisper_reports_without_porkbun(self):
        def down(*_args, **_kwargs):
            raise OSError("down")
        broken = type("P", (), {"call_api": staticmethod(down)})
        err = io.StringIO()
        with mock.patch.dict(sys.modules, {"porkbun": broken}), contextlib.redirect_stderr(err):
            self.assertEqual(whisper.renewals(), [])
        self.assertIn("no renewal check: OSError: down", err.getvalue())


if __name__ == "__main__":
    unittest.main()
