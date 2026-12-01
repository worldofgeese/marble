#!/usr/bin/env python3
"""Tests for tmux-server-keepalive.py (bead home-manager-qrnn): a live socket is
left alone, a dead one gets a server started with exit-empty off and the
supervisor's environment, and anything unexpected starts nothing. The real
tmux test uses a private socket name and kills its own server.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tomllib
import unittest
import uuid
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("tmux_server_keepalive",
                                              ASSETS / "tmux-server-keepalive.py")
keep = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keep)

STATUS = {"city_name": "marble", "controller": {"running": True, "pid": 2}}


def done(rc=0, err=""):
    return subprocess.CompletedProcess([], rc, "", err)


class Main(unittest.TestCase):
    def go(self, replies, status=STATUS):
        calls = []

        def tmux(socket, *args, env=None, cwd=None):
            calls.append((socket, args, env, cwd))
            return replies.pop(0)

        with mock.patch.object(keep, "city_status", return_value=status), \
                mock.patch.object(keep, "tmux", side_effect=tmux), \
                mock.patch.object(keep, "supervisor_env",
                                  return_value=({"HOME": "/home/marble"}, "/")):
            return keep.main(), calls

    def test_a_live_server_is_left_alone(self):
        code, calls = self.go([done()])
        self.assertEqual(code, keep.EX_OK)
        self.assertEqual([c[1][0] for c in calls], ["list-sessions"])

    def test_an_empty_live_server_is_left_alone(self):
        code, calls = self.go([done(1, "no current target")])
        self.assertEqual((code, len(calls)), (keep.EX_OK, 1))

    def test_a_dead_socket_gets_a_server_like_gcs(self):
        code, calls = self.go([done(1, "no server running on /tmp/tmux-1000/marble"),
                               done(), done()])
        self.assertEqual(code, keep.EX_OK)
        socket, args, env, cwd = calls[1]
        self.assertEqual(socket, "marble")
        self.assertEqual(args, ("start-server", ";", "set-option", "-g", "exit-empty", "off"))
        self.assertEqual((env, cwd), ({"HOME": "/home/marble"}, "/"))

    def test_an_unknown_tmux_reply_starts_nothing(self):
        code, calls = self.go([done(1, "server degraded")])
        self.assertEqual((code, len(calls)), (keep.EX_REFUSED, 1))

    def test_no_controller_pid_starts_nothing(self):
        code, calls = self.go([done(1, "error connecting to /tmp/tmux-1000/marble")],
                              status={"city_name": "marble", "controller": {}})
        self.assertEqual((code, len(calls)), (keep.EX_REFUSED, 1))

    def test_a_server_that_does_not_come_up_is_reported(self):
        code, _ = self.go([done(1, "no server running"), done(), done(1, "no server running")])
        self.assertEqual(code, keep.EX_REFUSED)


class Socket(unittest.TestCase):
    def test_the_city_name_unless_city_toml_sets_one(self):
        self.assertNotIn("socket", tomllib.loads((CITY / "city.toml").read_text())["session"])
        self.assertEqual(keep.socket_name(STATUS), "marble")
        with self.assertRaises(ValueError):
            keep.socket_name({})

    def test_supervisor_env_reads_proc(self):
        env, cwd = keep.supervisor_env(os.getpid())
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))
        self.assertEqual(cwd, os.getcwd())


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class RealTmux(unittest.TestCase):
    def test_the_started_server_stays_up_with_no_sessions(self):
        socket = f"keepalive-test-{uuid.uuid4().hex[:8]}"
        self.addCleanup(subprocess.run, ["tmux", "-L", socket, "kill-server"],
                        capture_output=True)
        self.assertFalse(keep.server_up(socket))
        status = {"city_name": socket, "controller": {"pid": os.getpid()}}
        with mock.patch.object(keep, "city_status", return_value=status), \
                mock.patch.object(keep, "socket_name", return_value=socket):
            self.assertEqual(keep.main(), keep.EX_OK)
        self.assertTrue(keep.server_up(socket))
        self.assertEqual(keep.tmux(socket, "show-options", "-gv", "exit-empty").stdout.strip(),
                         "off")


class Order(unittest.TestCase):
    def test_the_order_runs_the_script_every_five_minutes(self):
        order = tomllib.loads((CITY / "orders" / "tmux-server-keepalive.toml").read_text())["order"]
        self.assertEqual((order["trigger"], order["interval"]), ("cooldown", "5m"))
        self.assertEqual(order["exec"], "assets/tmux-server-keepalive.py")
        self.assertEqual(order["timeout"], f"{keep.ORDER_TIMEOUT}s")
        self.assertTrue(os.access(ASSETS / "tmux-server-keepalive.py", os.X_OK))


if __name__ == "__main__":
    unittest.main()
