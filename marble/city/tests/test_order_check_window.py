"""assets/order-check.py: when a pass window is open, which earlier roots close
it, and when a request may go (bead home-manager-832c.11.15).

No bd, no Forgejo: the workflow lists, the requests and the clock are fixtures.
"""
import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("order_check_window_test", ASSETS / "order-check.py")
order_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(order_check)


def at(hhmm, second=0):
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 12, 1, h, m, second, tzinfo=timezone.utc)


def root(name, created, bead_id="ma-1"):
    return ({"id": bead_id, "created_at": created}, name)


def due(now, history=(), formula="pre-update-pass", start="22:00", until="23:00"):
    return order_check.pass_due(now, lambda: list(history), formula, start, until)


class PassWindow(unittest.TestCase):
    def test_the_window_opens_at_its_first_minute(self):
        self.assertTrue(due(at("22:00")))

    def test_the_window_is_shut_the_second_before(self):
        self.assertFalse(due(at("21:59", 59)))

    def test_the_window_is_shut_at_its_until(self):
        self.assertFalse(due(at("23:00")))
        self.assertTrue(due(at("22:59", 59)))

    def test_the_history_is_not_read_outside_the_window(self):
        def history():
            raise AssertionError("history read outside the window")
        self.assertFalse(order_check.pass_due(at("12:00"), history, "pre-update-pass",
                                              "22:00", "23:00"))

    def test_a_root_created_exactly_at_the_start_closes_the_window(self):
        self.assertFalse(due(at("22:30"), [root("pre-update-pass", "2026-12-01T22:00:00Z")]))

    def test_a_root_created_a_second_before_the_start_does_not(self):
        self.assertTrue(due(at("22:30"), [root("pre-update-pass", "2026-12-01T21:59:59Z")]))

    def test_yesterdays_run_does_not_close_todays_window(self):
        self.assertTrue(due(at("22:30"), [root("pre-update-pass", "2026-11-30T22:05:00Z")]))

    def test_another_formula_started_today_does_not_close_it(self):
        self.assertTrue(due(at("22:30"), [root("maintenance-pass", "2026-12-01T22:05:00Z")]))

    def test_created_at_with_an_offset_is_compared_in_utc(self):
        # 23:05+01:00 is 22:05Z: inside the window, so it closes it.
        self.assertFalse(due(at("22:30"), [root("pre-update-pass", "2026-12-01T23:05:00+01:00")]))
        # 22:55+01:00 is 21:55Z: before the window opened.
        self.assertTrue(due(at("22:30"), [root("pre-update-pass", "2026-12-01T22:55:00+01:00")]))

    def test_the_slot_keeps_the_day_and_drops_the_seconds(self):
        self.assertEqual(order_check.slot(at("05:47", 31), "05:15"), at("05:15"))


class Main(unittest.TestCase):
    """main() over the fixtures: the exit codes Gas City reads."""

    def run_main(self, argv, open_now=(), history=(), now=at("12:00"), issues=(), beads=()):
        moment = now

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment

        def workflows(include_closed=False, created_after=None):
            return list(history if include_closed else open_now)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(order_check, "workflows", workflows), \
                mock.patch.object(order_check, "datetime", Clock), \
                mock.patch.object(order_check, "open_requests", lambda: list(issues)), \
                mock.patch.object(order_check, "self_filed", lambda: list(beads)), \
                mock.patch.object(order_check, "report_broken", lambda *a: None), \
                redirect_stdout(out), redirect_stderr(err):
            code = order_check.main(argv)
        return code, out.getvalue(), err.getvalue()

    def request_issue(self):
        return {"number": 7, "title": "do a thing", "state": "open",
                "user": {"login": order_check.REQUESTER}, "labels": [{"name": "marble"}],
                "pull_request": None}

    def test_bad_arguments_are_broken_not_merely_not_due(self):
        for argv in ([], ["pass", "pre-update-pass", "22:00"], ["nonsense"]):
            with self.subTest(argv=argv):
                code, _out, err = self.run_main(argv)
                self.assertEqual(code, order_check.EX_CONFIG)
                self.assertIn("usage", err)

    def test_a_bd_that_does_not_answer_is_tempfail(self):
        def workflows(include_closed=False, created_after=None):
            raise OSError("bd is gone")
        with mock.patch.object(order_check, "workflows", workflows), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(order_check.main(["request"]), order_check.EX_TEMPFAIL)

    def test_a_request_waits_while_a_scheduled_pass_is_due(self):
        code, out, _ = self.run_main(["request"], now=at("22:10"), issues=[self.request_issue()])
        self.assertEqual(code, 1)
        self.assertIn("pre-update-pass is due", out)

    def test_a_request_goes_once_the_window_has_had_its_pass(self):
        ran = [root("pre-update-pass", "2026-12-01T22:01:00Z")]
        code, out, _ = self.run_main(["request"], now=at("22:40"), history=ran,
                                     issues=[self.request_issue()])
        self.assertEqual(code, 0, out)
        self.assertIn("due: request", out)

    def test_nothing_waiting_is_not_due(self):
        self.assertEqual(self.run_main(["request"])[0], 1)

    def test_an_open_request_holds_a_pass_back(self):
        code, out, _ = self.run_main(["pass", "pre-update-pass", "22:00", "23:00"],
                                     open_now=[root("marble-request", "2026-12-01T21:50:00Z",
                                                    "ma-r1")], now=at("22:05"))
        self.assertEqual(code, 1)
        self.assertIn("ma-r1 is open", out)


if __name__ == "__main__":
    unittest.main()
