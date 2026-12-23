"""SshPeerAdapter, the one ssh runner (architecture review candidate 2): the
command runs under timeout(1) on the host, the wait fits the deadline, and
CommandResult.kind tells a failure, a timeout and an unreachable peer apart."""
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

from marble_core.adapters import ssh_peer  # noqa: E402
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402


class Recorder:
    """Stands in for subprocess.run: records the call, answers with rc or raises."""

    def __init__(self, rc=0, out="", err="", raises=None):
        self.rc, self.out, self.err, self.raises = rc, out, err, raises
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.rc, self.out, self.err)


def run_with(recorder, peer=None, **kwargs):
    peer = peer or SshPeerAdapter()
    with mock.patch.object(ssh_peer.subprocess, "run", recorder):
        return peer.run("mother", "df -P /", **kwargs)


class CommandLineTest(unittest.TestCase):
    def test_batch_mode_connect_timeout_and_timeout_on_the_host(self):
        rec = Recorder()
        run_with(rec, SshPeerAdapter(connect_timeout=10), timeout=30)
        cmd, kwargs = rec.calls[0]
        self.assertEqual(cmd[:5], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
        self.assertEqual(cmd[5], "mother")
        self.assertEqual(shlex.split(cmd[6]), ["timeout", "--kill-after=5", "30", "bash", "-c", "df -P /"])
        self.assertEqual(kwargs["timeout"], 30)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

    def test_the_deadline_cuts_both_the_wait_and_the_host_timeout(self):
        rec = Recorder()
        seen = []

        def budget(timeout):
            seen.append(timeout)
            return min(timeout, 7.2)

        run_with(rec, SshPeerAdapter(budget=budget), timeout=30)
        cmd, kwargs = rec.calls[0]
        self.assertEqual(seen, [30])
        self.assertEqual(kwargs["timeout"], 7.2)
        self.assertTrue(cmd[-1].startswith("timeout --kill-after=5 8 bash -c "), cmd[-1])

    def test_slack_lets_the_host_end_first_inside_the_deadline(self):
        rec = Recorder()
        run_with(rec, timeout=20, slack=10)
        self.assertEqual(rec.calls[0][1]["timeout"], 30)
        self.assertTrue(rec.calls[0][0][-1].startswith("timeout --kill-after=5 20 "))
        rec = Recorder()
        run_with(rec, SshPeerAdapter(budget=lambda t: min(t, 25)), timeout=20, slack=10)
        self.assertEqual(rec.calls[0][1]["timeout"], 25)
        self.assertTrue(rec.calls[0][0][-1].startswith("timeout --kill-after=5 15 "))

    def test_past_the_deadline_the_host_still_gets_a_bound(self):
        rec = Recorder()
        run_with(rec, SshPeerAdapter(budget=lambda t: 0.1), timeout=30, slack=5)
        self.assertTrue(rec.calls[0][0][-1].startswith("timeout --kill-after=5 1 "))

    def test_no_host_timeout_sends_the_command_unchanged(self):
        rec = Recorder()
        run_with(rec, timeout=30, host_timeout=False)
        self.assertEqual(rec.calls[0][0][-1], "df -P /")
        self.assertEqual(rec.calls[0][1]["timeout"], 30)
        rec = Recorder()
        run_with(rec, timeout=None)
        self.assertEqual(rec.calls[0][0][-1], "df -P /")
        self.assertIsNone(rec.calls[0][1]["timeout"])
    def test_no_timeout_under_a_deadline_still_bounds_the_host(self):
        rec = Recorder()
        run_with(rec, SshPeerAdapter(budget=lambda t: 40 if t is None else t), timeout=None)
        self.assertEqual(rec.calls[0][1]["timeout"], 40)
        self.assertTrue(rec.calls[0][0][-1].startswith("timeout --kill-after=5 40 "), rec.calls[0][0][-1])

    def test_user_port_input_and_bytes(self):
        rec = Recorder(out=b"x")
        res = run_with(rec, user="kypris", port=2235, input=b"script", text=False)
        cmd, kwargs = rec.calls[0]
        self.assertEqual(cmd[5:8], ["-p", "2235", "kypris@mother"])
        self.assertEqual(kwargs["input"], b"script")
        self.assertNotIn("stdin", kwargs)
        self.assertFalse(kwargs["text"])
        self.assertEqual(res.stdout, b"x")


class KindTest(unittest.TestCase):
    def test_exit_status_kinds(self):
        for rc, kind in ((0, "ok"), (1, "failed"), (3, "failed"), (124, "timed_out"), (255, "unreachable")):
            with self.subTest(rc=rc):
                res = run_with(Recorder(rc=rc))
                self.assertEqual((res.rc, res.kind, res.ok), (rc, kind, rc == 0))

    def test_ssh_outliving_its_wait_is_timed_out(self):
        res = run_with(Recorder(raises=subprocess.TimeoutExpired(["ssh"], 7, output=b"part")), timeout=7)
        self.assertEqual((res.rc, res.kind, res.stdout, res.stderr), (124, "timed_out", "part", "timeout after 7s"))

    def test_ssh_that_cannot_start_is_unreachable(self):
        res = run_with(Recorder(raises=FileNotFoundError(2, "No such file", "ssh")))
        self.assertEqual((res.rc, res.kind), (127, "unreachable"))
        self.assertIn("No such file", res.stderr)

    def test_process_lets_the_timeout_through(self):
        rec = Recorder(raises=subprocess.TimeoutExpired(["ssh"], 3))
        with mock.patch.object(ssh_peer.subprocess, "run", rec), self.assertRaises(subprocess.TimeoutExpired):
            SshPeerAdapter().process("host", "true", timeout=3)

    def test_command_result_stays_backward_compatible(self):
        res = CommandResult(0, "out", "")
        self.assertEqual(res, CommandResult(rc=0, stdout="out", stderr="", kind="ok"))
        self.assertTrue(res.ok)
        self.assertEqual(CommandResult(rc=124, stdout="", stderr="").kind, "timed_out")
        self.assertEqual(CommandResult(rc=127, stdout="", stderr="", kind="unreachable").kind, "unreachable")


if __name__ == "__main__":
    unittest.main()
