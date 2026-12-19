#!/usr/bin/env python3
"""Tests for suspension-watch.py: the grace period, the dedup key, the
recorded-hold exemption, first-seen state, and the mail. Every gc and bd call
is mocked, except in the mail tests, which put a fake gc on PATH. The tests
make no real writes outside their temporary directories.
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("suspension_watch", ASSETS / "suspension-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NOW = datetime(2026, 11, 30, 6, 0, tzinfo=timezone.utc)
STARTED = datetime(2026, 11, 27, 4, 41, 45, tzinfo=timezone.utc)


class Due(unittest.TestCase):
    def test_quiet_before_grace(self):
        self.assertFalse(watch.due(watch.GRACE - timedelta(seconds=1)))

    def test_wakes_marble_at_grace(self):
        self.assertTrue(watch.wake_due(watch.GRACE))
        self.assertFalse(watch.wake_due(watch.GRACE - timedelta(seconds=1)))

    def test_mails_only_when_marble_had_its_thirty_minutes(self):
        # ticket #1105: Marble hears first and has 30 minutes.
        self.assertEqual(watch.WINDOW, timedelta(minutes=30))
        self.assertFalse(watch.due(watch.GRACE))
        self.assertFalse(watch.due(watch.GRACE + watch.WINDOW - timedelta(seconds=1)))
        self.assertTrue(watch.due(watch.GRACE + watch.WINDOW))

    def test_mails_however_long_it_lasts(self):
        # gc mail --dedup suppresses the repeat, so the watch asks every run.
        self.assertTrue(watch.due(watch.GRACE + timedelta(hours=3)))
        self.assertTrue(watch.due(watch.GRACE + timedelta(days=2, hours=14)))


class Key(unittest.TestCase):
    def test_one_key_per_episode(self):
        self.assertEqual(watch.key("runner", STARTED), "marble-suspension-runner-1795754505")
        self.assertNotEqual(watch.key("runner", STARTED + timedelta(seconds=1)),
                            watch.key("runner", STARTED))

    def test_each_agent_has_its_own_key(self):
        self.assertNotEqual(watch.key("runner", STARTED), watch.key("maintainer", STARTED))


class Suspended(unittest.TestCase):
    listing = {"agents": [
        {"name": "runner", "qualified_name": "runner", "scope": "city", "suspended": True},
        {"name": "maintainer", "qualified_name": "maintainer", "scope": "city",
         "suspended": True},
        {"name": "bd.dog", "qualified_name": "bd.dog", "scope": "pack", "suspended": True},
        {"name": "control-dispatcher", "qualified_name": "control-dispatcher",
         "scope": "city", "suspended": False},
        {"name": "runner", "qualified_name": "openclaw-config/runner", "scope": "rig",
         "suspended": True},
    ]}

    def test_only_the_production_city_agents(self):
        with patch.object(watch, "run", return_value=json.dumps(self.listing)), \
             patch.object(watch, "flagged", return_value=True):
            self.assertEqual(watch.suspended_agents(), ["runner", "maintainer"])

    def test_a_city_wide_suspension_is_silent(self):
        # gc agent list reports effective suspension, so a city suspend shows
        # every agent suspended while no agent.toml carries the flag. There is
        # no per-agent hold to report, and the city resume is its own signal.
        city_wide = {"agents": [
            {"name": "runner", "qualified_name": "runner", "scope": "city", "suspended": True},
            {"name": "maintainer", "qualified_name": "maintainer", "scope": "city",
             "suspended": True},
        ]}
        with patch.object(watch, "run", return_value=json.dumps(city_wide)), \
             patch.object(watch, "flagged", return_value=False):
            self.assertEqual(watch.suspended_agents(), [])


class Flagged(unittest.TestCase):
    def city(self, text, mtime=None):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        agent = root / "agents" / "runner"
        agent.mkdir(parents=True)
        path = agent / "agent.toml"
        path.write_text(text)
        if mtime:
            os.utime(path, (mtime, mtime))
        return root

    def test_reads_the_durable_flag(self):
        root = self.city('name = "runner"\nsuspended = true\n', STARTED.timestamp())
        with patch.object(watch, "CITY", root):
            self.assertTrue(watch.flagged("runner"))

    def test_a_file_without_the_flag_is_not_suspended(self):
        root = self.city('name = "runner"\n')
        with patch.object(watch, "CITY", root):
            self.assertFalse(watch.flagged("runner"))

    def test_a_missing_agent_is_not_suspended(self):
        empty = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
        with patch.object(watch, "CITY", empty):
            self.assertFalse(watch.flagged("runner"))


class Holds(unittest.TestCase):
    def test_returns_open_hold_beads(self):
        listing = [{"id": "ma-hold1", "status": "open",
                    "metadata": {"marble.hold": "runner"}}]
        with patch.object(watch, "run", return_value=json.dumps(listing)) as run:
            self.assertEqual(watch.holds("runner"), ["ma-hold1"])
        self.assertEqual(run.call_args[0][:2], ("gc", "ready"))
        self.assertIn("marble.hold=runner", run.call_args[0])

    def test_a_blocked_hold_still_suppresses(self):
        listing = [{"id": "ma-hold2", "status": "blocked",
                    "metadata": {"marble.hold": "runner"}}]
        with patch.object(watch, "run", return_value=json.dumps(listing)) as run:
            self.assertEqual(watch.holds("runner"), ["ma-hold2"])
        self.assertEqual([c[0][c[0].index("--status") + 1] for c in run.call_args_list], ["open", "in_progress", "blocked"])

    def test_no_bead_means_no_hold(self):
        with patch.object(watch, "run", return_value=""):
            self.assertEqual(watch.holds("runner"), [])


class Main(unittest.TestCase):
    def setUp(self):
        state_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state_dir, ignore_errors=True)
        self.state = state_dir / "suspension-watch.json"
        started = patch.object(watch, "STATE", self.state)
        started.start()
        self.addCleanup(started.stop)
        self.woken, self.city_takes = [], True
        woke = patch.object(watch, "wake",
                            side_effect=lambda n, a, s: self.woken.append((n, s)) or self.city_takes)
        woke.start()
        self.addCleanup(woke.stop)

    def seed(self, **agents):
        watch.save_state({name: NOW - age for name, age in agents.items()})

    def run_watch(self, age, holds=(), suspended=("runner",), now=NOW, mailed=True):
        sent = []
        with patch.object(watch, "suspended_agents", return_value=list(suspended)), \
             patch.object(watch, "holds", return_value=list(holds)), \
             patch.object(watch, "mail",
                          side_effect=lambda name, a, s: sent.append((name, s)) or mailed):
            code = watch.main(now=now)
        return code, sent

    def test_mails_an_unexplained_suspension(self):
        self.seed(runner=timedelta(hours=2))
        code, sent = self.run_watch(timedelta(hours=2))
        self.assertEqual((code, [n for n, _ in sent]), (0, ["runner"]))

    def test_wakes_marble_first_and_mails_after_the_window(self):
        self.seed(runner=timedelta(minutes=20))
        code, sent = self.run_watch(timedelta(minutes=20))
        self.assertEqual((code, sent), (0, []))
        self.assertEqual(self.woken, [("runner", NOW - timedelta(minutes=20))])
        self.assertEqual(watch.load_state("faulted"), {"runner": NOW - timedelta(minutes=20)})
        code, sent = self.run_watch(timedelta(minutes=50), now=NOW + timedelta(minutes=30))
        self.assertEqual((code, [n for n, _ in sent]), (0, ["runner"]))
        self.assertEqual(len(self.woken), 1)  # no second fault

    def test_a_fault_the_city_refuses_mails_tao_at_once(self):
        self.city_takes = False
        self.seed(runner=timedelta(minutes=20))
        with patch("sys.stderr"):
            code, sent = self.run_watch(timedelta(minutes=20))
        self.assertEqual((code, [n for n, _ in sent]), (0, ["runner"]))
        self.assertEqual(watch.load_state("faulted"), {})  # the next run tries again

    def test_a_new_episode_wakes_marble_again(self):
        self.seed(runner=timedelta(minutes=20))
        self.run_watch(timedelta(minutes=20))
        with patch.object(watch, "suspended_agents", return_value=[]):
            watch.main(now=NOW)  # resumed: the episode ends
        self.assertEqual(watch.load_state("faulted"), {})

    def test_quiet_while_a_hold_is_recorded(self):
        self.seed(runner=timedelta(hours=2))
        code, sent = self.run_watch(timedelta(hours=2), holds=["ma-hold1"])
        self.assertEqual((code, sent), (0, []))

    def test_quiet_inside_the_grace_period(self):
        self.seed(runner=timedelta(minutes=5))
        code, sent = self.run_watch(timedelta(minutes=5))
        self.assertEqual((code, sent), (0, []))

    def test_the_first_look_is_recorded_and_quiet(self):
        code, sent = self.run_watch(timedelta(0), suspended=("runner", "maintainer"))
        self.assertEqual((code, sent), (0, []))
        self.assertEqual(watch.load_state(), {"runner": NOW, "maintainer": NOW})

    def test_a_rewritten_config_keeps_grace_and_key(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "agents" / "runner").mkdir(parents=True)
        config = root / "agents" / "runner" / "agent.toml"
        config.write_text('name = "runner"\nsuspended = true\n')
        listing = {"agents": [{"name": "runner", "qualified_name": "runner",
                               "scope": "city", "suspended": True}]}
        sent = []

        def fake_run(*args, **kwargs):
            return json.dumps(listing) if args[:3] == ("gc", "agent", "list") else ""

        with patch.object(watch, "CITY", root), \
             patch.object(watch, "run", side_effect=fake_run), \
             patch.object(watch, "mail",
                          side_effect=lambda n, a, s: sent.append(s) or True):
            self.assertEqual(watch.main(now=NOW), 0)  # first sighting
            os.utime(config, (NOW.timestamp() + 3600, NOW.timestamp() + 3600))  # gc rewrites it
            config.write_text('name = "runner"\nsuspended = true\n')
            self.assertEqual(watch.main(now=NOW + timedelta(minutes=5)), 0)
            self.assertEqual(watch.main(now=NOW + timedelta(minutes=16)), 0)  # wakes Marble
            self.assertEqual(watch.main(now=NOW + timedelta(minutes=26)), 0)
            self.assertEqual(sent, [])  # Marble's 30 minutes
            self.assertEqual(watch.main(now=NOW + timedelta(minutes=46)), 0)
            self.assertEqual(watch.main(now=NOW + timedelta(minutes=56)), 0)
        self.assertEqual(sent, [NOW, NOW])  # one episode, one key, grace not reset
        self.assertEqual(self.woken, [("runner", NOW)])  # one fault for the episode

    def test_a_cleared_suspension_is_dropped(self):
        self.seed(runner=timedelta(hours=2))
        self.run_watch(timedelta(hours=2))
        with patch.object(watch, "suspended_agents", return_value=[]), \
             patch.object(watch, "mail") as mail:
            self.assertEqual(watch.main(now=NOW), 0)
        mail.assert_not_called()
        self.assertEqual(watch.load_state(), {})

    def test_a_failed_hold_query_does_not_stop_the_other_agent(self):
        self.seed(runner=timedelta(hours=2), maintainer=timedelta(hours=2))
        sent = []

        def fake_holds(name):
            if name == "maintainer":
                raise subprocess.CalledProcessError(1, "bd", stderr="bd list: store busy")
            return []

        stderr = io.StringIO()
        with patch.object(watch, "suspended_agents", return_value=["runner", "maintainer"]), \
             patch.object(watch, "holds", side_effect=fake_holds), \
             patch.object(watch, "mail",
                          side_effect=lambda n, a, s: sent.append(n) or True), \
             contextlib.redirect_stderr(stderr):
            self.assertEqual(watch.main(now=NOW), 1)
        self.assertEqual(sent, ["runner"])  # no second mail, no traceback
        self.assertIn("maintainer: bd list: store busy", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(set(watch.load_state()), {"runner", "maintainer"})  # grace kept

    def test_a_failed_agent_list_is_reported_once(self):
        stderr = io.StringIO()
        with patch.object(watch, "suspended_agents",
                          side_effect=subprocess.CalledProcessError(1, "gc",
                                                                    stderr="gc: store busy")), \
             patch.object(watch, "mail") as mail, contextlib.redirect_stderr(stderr):
            self.assertEqual(watch.main(now=NOW), 1)
        mail.assert_not_called()
        self.assertEqual(stderr.getvalue().count("cannot read the agents"), 1)
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_a_failed_mail_is_reported_not_raised(self):
        self.seed(runner=timedelta(hours=2))
        with patch.object(watch, "suspended_agents", return_value=["runner"]), \
             patch.object(watch, "holds", return_value=[]), \
             patch.object(watch, "mail",
                          side_effect=subprocess.CalledProcessError(1, "gc")):
            self.assertEqual(watch.main(now=NOW), 1)

    def test_a_suppressed_mail_says_already_sent(self):
        self.seed(runner=timedelta(hours=2))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, _ = self.run_watch(timedelta(hours=2), mailed=False)
        self.assertEqual(code, 0)
        self.assertIn("already mailed Tao", out.getvalue())
        self.assertNotIn("hold; mailed", out.getvalue())

    def test_a_fresh_mail_says_sent(self):
        self.seed(runner=timedelta(hours=2))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, _ = self.run_watch(timedelta(hours=2), mailed=True)
        self.assertEqual(code, 0)
        self.assertIn("hold; mailed Tao", out.getvalue())


class Wake(unittest.TestCase):
    def test_emits_one_homelab_fault_with_the_episode_key(self):
        calls = []
        with patch.object(watch, "run", side_effect=lambda *a, **k: calls.append((a, k)) or ""):
            self.assertTrue(watch.wake("runner", timedelta(minutes=16), STARTED))
        [(args, kwargs)] = calls
        self.assertEqual(args[:4], ("gc", "event", "emit", "homelab.fault"))
        self.assertEqual(args[args.index("--subject") + 1], "loving-kypris/marble:runner")
        body = json.loads(args[args.index("--payload") + 1])
        self.assertEqual(body["fault"], watch.key("runner", STARTED))
        self.assertEqual(body["kind"], "agent-suspended")
        self.assertEqual(body["deadline_minutes"], 30)
        self.assertIn("gc agent resume runner", body["fix"])
        self.assertLessEqual(kwargs["timeout"], 15)

    def test_a_refused_emit_returns_false(self):
        with patch.object(watch, "run", side_effect=subprocess.CalledProcessError(1, "gc")):
            self.assertFalse(watch.wake("runner", timedelta(minutes=16), STARTED))


class Mail(unittest.TestCase):
    """Run the real subprocess call against a fake gc on PATH."""

    def fake_gc(self, result):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        log = root / "argv"
        script = root / "gc"
        script.write_text("#!/bin/sh\n"
                          f"printf '%s\\0' \"$@\" > '{log}'\n"
                          f"pwd > '{root / 'cwd'}'\n"
                          f"echo '{json.dumps(result)}'\n")
        script.chmod(0o755)
        return root, log

    def call(self, result):
        root, log = self.fake_gc(result)
        with patch.dict(os.environ, {"PATH": f"{root}:{os.environ['PATH']}"}):
            fresh = watch.mail("runner", timedelta(hours=2), STARTED)
        argv = log.read_bytes().split(b"\0")[:-1]
        return fresh, [a.decode() for a in argv], (root / "cwd").read_text().strip()

    def test_a_sent_mail_returns_true_and_carries_the_dedup_key(self):
        fresh, argv, cwd = self.call({"schema_version": "1", "ok": True, "command": "mail.send",
                                      "action": "send", "id": "m1",
                                      "message": {"id": "m1"}, "messages": [{"id": "m1"}],
                                      "count": 1})
        self.assertTrue(fresh)
        self.assertEqual(argv[:3], ["mail", "send", "human"])
        self.assertEqual(argv[argv.index("--dedup") + 1], watch.key("runner", STARTED))
        self.assertEqual(argv[-1], "--json")
        self.assertIn("Marble: runner is suspended", argv)
        self.assertEqual(cwd, str(watch.CITY))

    def test_a_suppressed_mail_returns_false(self):
        fresh, _, _ = self.call({"schema_version": "1", "ok": True, "command": "mail.send",
                                 "action": "send", "id": "m1", "message": {"id": "m1"},
                                 "already_done": True, "count": 0})
        self.assertFalse(fresh)


class Body(unittest.TestCase):
    def test_names_the_resume_command_and_the_recorded_hold(self):
        text = watch.body("maintainer", timedelta(days=2, hours=1))
        self.assertIn("for 2 days 1 hour", text)
        self.assertIn("marble gc agent resume maintainer", text)
        self.assertIn('{"marble.hold":"maintainer"}', text)
        self.assertIn("gc resume", text)

    def test_says_minutes_and_hours(self):
        self.assertEqual(watch.said(timedelta(minutes=16)), "16 minutes")
        self.assertEqual(watch.said(timedelta(minutes=1)), "1 minute")
        self.assertEqual(watch.said(timedelta(hours=1)), "1 hour")
        self.assertEqual(watch.said(timedelta(hours=3)), "3 hours")
        self.assertEqual(watch.said(timedelta(days=1, hours=2)), "1 day 2 hours")


if __name__ == "__main__":
    unittest.main()
