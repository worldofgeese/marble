#!/usr/bin/env python3
"""The dead-man heartbeat: Marble's sender (marble/city/assets/deadman-ping.py).

Bead home-manager-832c.12.6. loving-kypris (systemd timer) and Marble (exec
order) each run deadman-ping.py; the Cloudflare Worker in deadman/ alerts when
either stops. These tests pin the sender: its order and cadence, the key
derivation the Worker shares, and that the bot token never goes on the wire.
The host timer, the Worker and its own tests are state; they are tested in
the state repo's tests/test_deadman.py.
"""
import hashlib
import hmac
import importlib.util
import os
import subprocess
import io
import tomllib
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
SCRIPT = CITY / "assets" / "deadman-ping.py"
spec = importlib.util.spec_from_file_location("deadman_ping", SCRIPT)
ping = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ping)


class Senders(unittest.TestCase):
    def test_marble_pings_from_a_five_minute_exec_order(self):
        order = tomllib.loads((CITY / "orders" / "deadman-heartbeat.toml").read_text())["order"]
        self.assertEqual(order["exec"], "assets/deadman-ping.py")
        self.assertEqual(order["trigger"], "cooldown")
        self.assertEqual(order["interval"], "5m")
        self.assertTrue(os.access(SCRIPT, os.X_OK))


class Key(unittest.TestCase):
    def test_the_key_is_the_hmac_the_worker_computes(self):
        self.assertEqual(
            ping.ping_key("t0ken"),
            hmac.new(b"t0ken", b"deadman-heartbeat", hashlib.sha256).hexdigest(),
        )
        # The Worker's side: the state repo's tests/test_deadman.py pins the same message.

    def test_the_token_never_goes_on_the_wire(self):
        seen = []

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok":true}'

        def fake_open(req, timeout):
            seen.append(req)
            return Resp()

        with mock.patch.object(ping, "bot_token", return_value="SECRET-TOKEN"), \
                mock.patch.object(ping.urllib.request, "urlopen", fake_open), \
                mock.patch("builtins.print"):
            self.assertEqual(ping.main(["--id", "test-x", "--max", "10"]), 0)
        req = seen[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.startswith(f"{ping.URL}/ping/test-x?"))
        self.assertIn("max=10", req.full_url)
        flat = req.full_url + repr(req.header_items())
        self.assertNotIn("SECRET-TOKEN", flat)
        # workers.dev refuses Python-urllib's default agent with 403.
        self.assertNotIn("Python-urllib", req.get_header("User-agent"))


class PodmanStall(unittest.TestCase):
    """A stalled Podman skips the host's ping instead of failing the unit
    (bead home-manager-832c.19); the checker still alerts after 30 minutes."""

    def run_main(self, error, *argv):
        with mock.patch.object(ping, "bot_token", side_effect=error), \
                mock.patch.object(ping.urllib.request, "urlopen") as urlopen, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = ping.main(["--id", "loving-kypris", *argv])
        urlopen.assert_not_called()
        return code, err.getvalue()

    def test_a_podman_timeout_skips_the_ping(self):
        stall = subprocess.TimeoutExpired(["podman", "secret", "inspect"], 20)
        code, err = self.run_main(stall)
        self.assertEqual(code, 0)
        self.assertIn("skipped this ping", err)
        self.assertEqual(self.run_main(stall, "--status")[0], 1)

    def test_a_podman_error_still_fails(self):
        code, err = self.run_main(subprocess.CalledProcessError(125, ["podman", "secret", "inspect"]))
        self.assertEqual(code, 1)


class Red(unittest.TestCase):
    """A failing city ping wakes Marble once per streak (ticket #1105)."""

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(ping, "RED_FILE", Path(tmp.name) / "deadman-red")
        self.red = patcher.start()
        self.addCleanup(patcher.stop)

    def note(self, failed, takes=True):
        with mock.patch.object(ping.faults, "emit", return_value=takes) as emit:
            ping.note_red(failed)
        return emit

    def test_the_first_failure_wakes_marble_and_the_next_does_not(self):
        emit = self.note(True)
        emit.assert_called_once()
        body = emit.call_args.args[3]
        self.assertEqual(body["kind"], "deadman-ping-failed")
        self.assertTrue(body["fault"].startswith("marble-deadman-"))
        self.assertTrue(self.red.exists())
        self.note(True).assert_not_called()

    def test_a_good_ping_ends_the_streak(self):
        self.note(True)
        self.note(False).assert_not_called()
        self.assertFalse(self.red.exists())
        self.note(True).assert_called_once()

    def test_a_refused_fault_is_tried_again(self):
        self.note(True, takes=False)
        self.assertFalse(self.red.exists())
        self.note(True).assert_called_once()

    def test_only_the_city_ping_wakes_marble(self):
        with mock.patch.object(ping, "ping", return_value=1), \
                mock.patch.object(ping, "ping_paphos_lan"), \
                mock.patch.object(ping, "note_red") as note:
            ping.main(["--id", "loving-kypris"])
            note.assert_not_called()
            ping.main(["--id", "marble"])
            note.assert_called_once_with(True)


if __name__ == "__main__":
    unittest.main()
