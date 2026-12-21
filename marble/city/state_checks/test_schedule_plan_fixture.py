#!/usr/bin/env python3
"""host/tests' recorded Zerobyte schedule plan still matches the real one.

host/tests/test_restore_test.py checks the restore-test timer against
zerobyte.load_schedule_plan() through a recorded copy,
host/tests/fixtures/zerobyte-schedule-plan.json, so host/tests needs nothing
from marble/ (ADR-0015). This state check fails when that copy no longer
matches what zerobyte.load_schedule_plan() gives for the real state checkout.

To regenerate the copy, from the state checkout:

    python3 marble/city/state_checks/test_schedule_plan_fixture.py --write
"""
import importlib.util
import json
import sys
import unittest

from state_checkout import CITY, STATE

sys.dont_write_bytecode = True
sys.path.insert(0, str(CITY / "assets"))
spec = importlib.util.spec_from_file_location("zerobyte_fixture_state", CITY / "assets" / "zerobyte.py")
zerobyte = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zerobyte)

FIXTURE = STATE / "host" / "tests" / "fixtures" / "zerobyte-schedule-plan.json"


def recorded():
    """The recorded plan without its _source note."""
    plan = json.loads(FIXTURE.read_text(encoding="utf-8"))
    plan.pop("_source", None)
    return plan


def write():
    note = json.loads(FIXTURE.read_text(encoding="utf-8")).get("_source", "")
    plan = json.loads(json.dumps(zerobyte.load_schedule_plan()))
    FIXTURE.write_text(json.dumps({"_source": note, **plan}, indent=1, sort_keys=True) + "\n",
                       encoding="utf-8")


class SchedulePlanFixtureTest(unittest.TestCase):
    def test_the_recorded_plan_matches_zerobyte(self):
        live = json.loads(json.dumps(zerobyte.load_schedule_plan()))
        self.assertEqual(recorded(), live,
                         f"{FIXTURE} is stale; regenerate it: python3 {__file__} --write")

    def test_the_recorded_plan_says_where_it_came_from(self):
        note = json.loads(FIXTURE.read_text(encoding="utf-8"))["_source"]
        self.assertIn("zerobyte.load_schedule_plan()", note)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        write()
    else:
        unittest.main()
