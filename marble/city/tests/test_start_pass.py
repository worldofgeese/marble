"""The shepherd starts maintenance passes through assets/start-pass.py
(ticket #1110): it refuses while a pass or request is open, outside the
windows and past the daily limit, and logs every start."""
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CITY / "assets"))
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("start_pass", CITY / "assets" / "start-pass.py")
sp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sp)


def at(hhmm, day=19):
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, h, m, tzinfo=timezone.utc)


def root(bid, when, **meta):
    return {"id": bid, "status": "closed", "created_at": when.isoformat(), "metadata": meta}


class StartPass(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.open, self.recent, self.calls = [], [], []
        self.out = '{"root_id": "gcg-77"}'
        patches = [mock.patch.object(sp, "LOCK", self.tmp / "start-pass.lock"),
                   mock.patch.object(sp.shepherd, "START_PASS_LEDGER", self.tmp / "start-pass.jsonl"),
                   mock.patch.object(sp, "workflows", lambda include_closed=False, created_after=None:
                                     iter(self.recent if include_closed else self.open)),
                   mock.patch.object(sp, "run", self.fake_run),
                   mock.patch.object(sp.order_check, "HOLD", self.tmp / "pass-hold.json")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, *args, timeout=None):
        self.calls.append(list(args))
        if isinstance(self.out, Exception):
            raise self.out
        return self.out

    def start(self, kind, now, *extra):
        with mock.patch("sys.stdout"):
            return sp.main([kind, "--why", "test", *extra], now=now)

    def test_starts_the_pass_order_and_logs_it(self):
        self.assertEqual(self.start("pre-update", at("22:30")), 0)
        self.assertEqual(self.calls, [["gc", "order", "run", "pre-update-pass", "--json"]])
        row = json.loads(sp.shepherd.START_PASS_LEDGER.read_text())
        self.assertEqual((row["kind"], row["root"], row["why"]), ("pre-update", "gcg-77", "test"))

    def test_an_unwritable_ledger_still_reports_the_started_pass(self):
        """The pass started; a tempfail here would make the caller start another."""
        with mock.patch.object(sp.shepherd, "START_PASS_LEDGER", self.tmp / "no-dir" / "start-pass.jsonl"), \
                mock.patch("sys.stderr"):
            self.assertEqual(self.start("pre-update", at("22:30")), 0)
        self.assertEqual(len(self.calls), 1)
    def test_focus_is_passed_as_a_var(self):
        self.assertEqual(self.start("post-update", at("09:00"), "--focus", "bump jellyfin"), 0)
        self.assertEqual(self.calls[0][-2:], ["--var", "focus=bump jellyfin"])

    def test_an_open_pass_or_request_refuses_but_model_rank_does_not(self):
        self.open = [(root("ma-1", at("08:00")), "marble-request")]
        self.assertEqual(self.start("post-update", at("09:00")), 1)
        self.open = [(root("ma-2", at("08:00")), "model-rank")]
        self.assertEqual(self.start("post-update", at("09:00")), 0)

    def test_a_hold_refuses_until_released(self):
        sp.order_check.hold(at("08:00"), 2, "moving marble/")
        self.assertEqual(self.start("post-update", at("09:00")), 1)
        self.assertEqual(self.calls, [])
        sp.order_check.release()
        self.assertEqual(self.start("post-update", at("09:00")), 0)

    def test_the_windows(self):
        self.assertEqual(self.start("pre-update", at("21:59")), 1)
        self.assertEqual(self.start("post-update", at("03:00")), 1)
        self.assertEqual(self.start("post-update", at("22:10")), 1)
        self.assertEqual(self.calls, [])
        self.recent = [(root("gcg-5", at("22:01"), **{"gc.var.kind": "pre-update"}), "pre-update-pass")]
        self.assertEqual(self.start("pre-update", at("22:40")), 1)
        self.assertEqual(self.calls, [])

    def test_three_passes_a_day_at_most(self):
        self.recent = [(root(f"gcg-{i}", at("09:00") - timedelta(hours=i)), "post-update-pass") for i in range(1, 4)]
        self.assertEqual(self.start("post-update", at("09:00")), 1)
        self.recent = self.recent[:2]
        self.assertEqual(self.start("post-update", at("09:00")), 0)

    def test_the_days_first_post_update_pass_is_past_the_limit(self):
        # Three passes started by hand the day before do not cost the morning
        # its post-update pass (2026-12-24); a second one that morning waits.
        self.recent = [(root("gcg-1", at("11:16", 23)), "post-update-pass"),
                       (root("gcg-2", at("12:36", 23)), "post-update-pass"),
                       (root("gcg-3", at("22:05", 23), **{"gc.var.kind": "pre-update"}), "pre-update-pass")]
        self.assertEqual(self.start("post-update", at("06:00", 24)), 0)
        self.recent.append((root("gcg-4", at("06:00", 24)), "post-update-pass"))
        self.assertEqual(self.start("post-update", at("08:00", 24)), 1)

    def test_a_held_lock_refuses(self):
        import fcntl
        with open(sp.LOCK, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.start("post-update", at("09:00")), 1)
        self.assertEqual(self.calls, [])

    def test_gc_not_answering_is_a_tempfail(self):
        self.out = subprocess.CalledProcessError(1, "gc")
        with mock.patch("sys.stderr"):
            self.assertEqual(self.start("post-update", at("09:00")), sp.EX_TEMPFAIL)
        self.assertFalse(sp.shepherd.START_PASS_LEDGER.exists())


if __name__ == "__main__":
    unittest.main()
