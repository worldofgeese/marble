"""assets/order-check.py: a background workflow never holds a scheduled pass
back, and yields to one instead (bead home-manager-832c.11.17).

No bd, no Forgejo: the workflow lists are fixtures.
"""
import importlib.util
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("order_check_test", ASSETS / "order-check.py")
order_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(order_check)


def root(bead_id, created="2026-12-01T00:39:25Z"):
    return {"id": bead_id, "created_at": created}


def at(hhmm):
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 12, 1, h, m, tzinfo=timezone.utc)


class Background(unittest.TestCase):

    def run_main(self, argv, open_now, history=(), now="22:01"):
        def workflows(include_closed=False, created_after=None):
            return list(history if include_closed else open_now)
        moment = at(now)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment
        with mock.patch.object(order_check, "workflows", workflows), \
                mock.patch.object(order_check, "datetime", Clock):
            return order_check.main(argv)

    def test_an_open_model_rank_does_not_stop_the_pre_update_pass(self):
        rank = [(root("ma-u1v4o"), "model-rank")]
        self.assertEqual(self.run_main(["pass", "pre-update-pass", "22:00", "23:00"],
                                       rank, rank), 0)

    def test_an_open_pass_still_holds_the_next_pass_back(self):
        open_pass = [(root("ma-c3510", "2026-12-01T21:00:00Z"), "maintenance-pass")]
        self.assertEqual(self.run_main(["pass", "pre-update-pass", "22:00", "23:00"],
                                       open_pass, open_pass), 1)

    def test_model_rank_yields_while_a_scheduled_pass_is_due(self):
        waits = order_check.background_waits(at("05:20"), listed=[], history=lambda: [])
        self.assertEqual(waits, "post-update-pass is due")

    def test_model_rank_yields_while_a_pass_is_open(self):
        open_pass = [(root("ma-6d7bn"), "post-update-pass")]
        self.assertEqual(order_check.background_waits(at("06:00"), listed=open_pass,
                                                      history=lambda: open_pass),
                         "ma-6d7bn is open")

    def test_model_rank_may_start_outside_the_windows_with_nothing_open(self):
        other_rank = [(root("ma-wlc14"), "model-rank")]
        self.assertIsNone(order_check.background_waits(at("04:00"), listed=other_rank,
                                                       history=lambda: []))


if __name__ == "__main__":
    unittest.main()
