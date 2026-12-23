#!/usr/bin/env python3
"""The combo-health order stores the gateway's view of each combo member.

2026-12-19 to 12-23 the marble-free head answered none of 1401 requests and
nothing in Marble noticed. orders/combo-health.toml runs assets/combo-health.py
every 2 h: it asks the omniroute-admin@ unit for `health` and replaces
gateway-health.json whole, which model_rank.py reads. These checks pin that a
failed or unusable answer leaves the old file alone and exits 75, and that the
order fits the admin unit's wait.

No unit, no gateway: the admin request is a fake.
"""
import contextlib
import importlib.util
import io
import json
import shlex
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import omniroute_admin  # noqa: E402
import workflows  # noqa: E402

spec = importlib.util.spec_from_file_location("combo_health", ASSETS / "combo-health.py")
combo_health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(combo_health)

REPORT = {"ok": True, "checkedAt": "2026-12-23T14:30:00Z", "range": "24h",
          "combo": "marble-free",
          "members": {"nvidia/minimaxai/minimax-m3.1-flash":
                      {"requests": 1401, "successRate": 0, "lastStatus": "error",
                       "lastUsedAt": "2026-12-23T14:29:00.000Z"},
                      "gemini/gemini-3-flash-preview":
                      {"requests": 40, "successRate": 100, "lastStatus": "ok",
                       "lastUsedAt": "2026-12-23T14:28:00.000Z"}}}


class Store(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.target = Path(self._tmp.name) / "models" / "gateway-health.json"

    def run_main(self, answer):
        asked = []

        def request(action):
            asked.append(action)
            return answer

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = combo_health.main(request=request, target=self.target)
        self.assertEqual(asked, ["health"])
        return code, out.getvalue(), err.getvalue()

    def test_an_answer_replaces_the_file_whole(self):
        code, out, _err = self.run_main((0, REPORT, []))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.target.read_text()), REPORT)
        self.assertEqual(sorted(p.name for p in self.target.parent.iterdir()),
                         ["gateway-health.json"])  # no .tmp left behind
        self.assertEqual(json.loads(out)["notAnswering"],
                         ["nvidia/minimaxai/minimax-m3.1-flash"])

    def test_no_answer_leaves_the_old_file_and_exits_75(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_text("old\n")
        for answer in [(75, None, ["omniroute-admin@health.service gave no answer"]),
                       (1, None, ["omniroute-free: login answered 401"]),
                       (0, {"ok": True}, []),
                       (0, None, [])]:
            with self.subTest(answer=answer):
                code, out, err = self.run_main(answer)
                self.assertEqual(code, 75)
                self.assertEqual(out, "")
                self.assertIn("unchanged", err)
                self.assertEqual(self.target.read_text(), "old\n")

    def test_the_default_target_is_the_file_model_rank_reads(self):
        import model_rank
        self.assertEqual(model_rank.HEALTH_FILE.name, "gateway-health.json")
        self.assertEqual(model_rank.HEALTH_FILE.parent, model_rank.STATE)


class Order(unittest.TestCase):
    def order(self):
        return tomllib.loads((CITY / "orders" / "combo-health.toml").read_text())["order"]

    def test_the_order_runs_the_script_on_a_cooldown(self):
        order = self.order()
        self.assertEqual(shlex.split(order["exec"]), ["assets/combo-health.py"])
        self.assertEqual((order["trigger"], order["interval"], order["schema"]),
                         ("cooldown", "2h", 1))
        self.assertTrue(order["description"])

    def test_the_timeout_fits_the_admin_units_wait(self):
        timeout = order_seconds(self.order()["timeout"])
        self.assertEqual(timeout, combo_health.ORDER_TIMEOUT)
        # omniroute_admin.request's default wait, then room to report.
        self.assertGreaterEqual(timeout - workflows.DEADLINE_MARGIN,
                                omniroute_admin.ACTION_TIMEOUT + 30)

    def test_the_admin_unit_knows_the_action(self):
        self.assertEqual(omniroute_admin.ACTIONS["health"],
                         [omniroute_admin.APPLIER, "--health"])


def order_seconds(value):
    value = str(value).strip()
    return float(value[:-1]) * {"s": 1, "m": 60, "h": 3600}[value[-1]]


if __name__ == "__main__":
    unittest.main()
