#!/usr/bin/env python3
"""The lane rule (ADR-0015 step 5): a path under marble/ is the Marble lane,
every other path is the state lane, with no exceptions."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
from marble_core.domain import lanes  # noqa: E402


class LaneTest(unittest.TestCase):
    def test_a_path_under_marble_is_the_marble_lane(self):
        for path in ("marble/Containerfile", "marble/city/assets/steps/deploy.py",
                     "marble/city/orders/x.toml", "./marble/entrypoint.sh", "marble"):
            with self.subTest(path=path):
                self.assertEqual(lanes.lane(path), lanes.MARBLE)

    def test_every_other_path_is_the_state_lane(self):
        for path in ("openclaw.quadlets", "systemd/user/a.service", "host/marble-watchdog.py",
                     "host/deadman-ping.py", "configs/omniroute-free.json", "docs/ARCHITECTURE.md",
                     "AGENTS.md", "marblecake.txt", "docs/marble/x.md", "tests/test_marble.py"):
            with self.subTest(path=path):
                self.assertEqual(lanes.lane(path), lanes.STATE)

    def test_split_puts_the_marble_lane_first_and_keeps_order(self):
        split = lanes.split(["openclaw.quadlets", "marble/b", "AGENTS.md", "marble/a", "", "marble/b"])
        self.assertEqual(list(split), [lanes.MARBLE, lanes.STATE])
        self.assertEqual(split[lanes.MARBLE], ["marble/b", "marble/a"])
        self.assertEqual(split[lanes.STATE], ["openclaw.quadlets", "AGENTS.md"])

    def test_a_one_lane_change_has_one_key(self):
        self.assertEqual(lanes.split(["openclaw.quadlets"]), {lanes.STATE: ["openclaw.quadlets"]})
        self.assertEqual(lanes.split(["marble/city/x"]), {lanes.MARBLE: ["marble/city/x"]})
        self.assertEqual(lanes.split([]), {})

    def test_outside_and_lane_of(self):
        paths = ["marble/a", "openclaw.quadlets"]
        self.assertEqual(lanes.outside(paths, lanes.MARBLE), ["openclaw.quadlets"])
        self.assertEqual(lanes.outside(paths, lanes.STATE), ["marble/a"])
        self.assertIsNone(lanes.lane_of(paths))
        self.assertIsNone(lanes.lane_of([]))
        self.assertEqual(lanes.lane_of(["marble/a"]), lanes.MARBLE)

    def test_a_change_lands_marble_first_and_undoes_state_first(self):
        self.assertEqual(lanes.PUSH_ORDER, (lanes.MARBLE, lanes.STATE))
        self.assertEqual(lanes.UNDO_ORDER, tuple(reversed(lanes.PUSH_ORDER)))


if __name__ == "__main__":
    unittest.main()
