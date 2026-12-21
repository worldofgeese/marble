"""order-check.py's hold: no pass or request starts while one is held (ADR-0015 step 6)."""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city
spec = importlib.util.spec_from_file_location("order_check_hold_test", ASSETS / "order-check.py")
order_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(order_check)

NOW = datetime(2026, 12, 21, 22, 5, tzinfo=timezone.utc)


class Hold(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state" / "pass-hold.json"
        patch = mock.patch.object(order_check, "HOLD", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def run_main(self, argv, now=NOW, open_now=()):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        def workflows(include_closed=False, created_after=None):
            return list(open_now)
        with mock.patch.object(order_check, "datetime", Clock), \
                mock.patch.object(order_check, "workflows", workflows):
            return order_check.main(argv)

    def test_no_hold_file_is_no_hold(self):
        self.assertIsNone(order_check.held(NOW))
        self.assertEqual(self.run_main(["pass", "pre-update-pass", "22:00", "23:00"]), 0)

    def test_a_hold_keeps_a_due_pass_back_until_its_time(self):
        self.assertEqual(self.run_main(["hold", "2", "moving marble/ to kypris/marble"]), 0)
        self.assertEqual(json.loads(self.path.read_text())["reason"], "moving marble/ to kypris/marble")
        self.assertEqual(self.run_main(["pass", "pre-update-pass", "22:00", "23:00"]), 1)
        self.assertEqual(order_check.held(NOW + timedelta(hours=1)), "moving marble/ to kypris/marble")
        self.assertIsNone(order_check.held(NOW + timedelta(hours=2)))

    def test_a_hold_keeps_requests_and_background_work_back(self):
        order_check.hold(NOW, 1, "move")
        self.assertEqual(self.run_main(["request"]), 1)
        self.assertEqual(order_check.background_waits(NOW, listed=[], history=lambda: []), "held: move")

    def test_release_ends_the_hold(self):
        order_check.hold(NOW, 1, "move")
        self.assertEqual(self.run_main(["release"]), 0)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.run_main(["release"]), 0)  # nothing held: still fine

    def test_a_hold_is_short_and_has_a_reason(self):
        with mock.patch.object(order_check, "report_broken"):
            self.assertEqual(self.run_main(["hold", "13", "too long"]), order_check.EX_CONFIG)
            self.assertEqual(self.run_main(["hold", "0", "none"]), order_check.EX_CONFIG)
            self.assertEqual(self.run_main(["hold", "1", " "]), order_check.EX_CONFIG)
        self.assertFalse(self.path.exists())

    def test_an_unreadable_hold_holds_until_hold_max_after_it_was_written(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("not json")
        written = NOW.timestamp()
        os.utime(self.path, (written, written))
        self.assertIn("unreadable", order_check.held(NOW + timedelta(hours=1)))
        self.assertIsNone(order_check.held(NOW + order_check.HOLD_MAX))


class Windows(unittest.TestCase):
    def test_windows_prints_the_pass_windows_as_json(self):
        with mock.patch("sys.stdout") as out:
            self.assertEqual(order_check.main(["windows"]), 0)
        printed = json.loads("".join(c.args[0] for c in out.write.call_args_list))
        self.assertEqual(sorted(map(tuple, printed)), sorted(order_check.scheduled_passes()))
        self.assertIn(["pre-update-pass", "22:00", "23:00"], printed)


if __name__ == "__main__":
    unittest.main()
