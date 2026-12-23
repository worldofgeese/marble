#!/usr/bin/env python3
"""One bad step does not stop the stall-watch sweep, and a missing OpenCode
database is unknown, not quiet: no model step is ended for it."""
import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("stall_watch_sweep", ASSETS / "stall-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NOW = datetime(2026, 12, 23, 7, 0, tzinfo=timezone.utc)
LATE = (NOW - timedelta(minutes=watch.MAX_STEP_MINUTES + 5)).isoformat()


class SweepTest(unittest.TestCase):
    def sweep(self, steps, last_write):
        ended = []

        def fake_run(*args, timeout=90):
            if args[:3] == ("gc", "ready", "--status"):
                return json.dumps(steps) if "gc.run_target=maintainer" in args else "[]"
            if args[:2] == ("gc", "ready"):
                return "[]"
            if args[:3] == ("gc", "bd", "show"):
                return json.dumps({"id": args[3], "status": "open", "metadata": {}})
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(watch, "PASSES", Path(tmp)), \
                 patch.object(watch, "datetime") as mock_dt, \
                 patch.object(watch, "finish_interrupted_closes", return_value=[]), \
                 patch.object(watch.unit_claims, "sweep", return_value=[]), \
                 patch.object(watch, "run", side_effect=fake_run), \
                 patch.object(watch, "last_write", side_effect=last_write), \
                 patch.object(watch, "end_model_work",
                              side_effect=lambda step, *a, **kw: (ended.append(step["id"]), "ended")[1]):
                mock_dt.now.return_value = NOW
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat
                code = watch.main()
        return code, ended

    def test_a_bad_timestamp_does_not_stop_the_other_steps(self):
        steps = [{"id": "ma-bad", "started_at": "not a time", "metadata": {"gc.root_bead_id": "ma-r1"}},
                 {"id": "ma-good", "started_at": LATE, "metadata": {"gc.root_bead_id": "ma-r2"}}]
        code, ended = self.sweep(steps, lambda since: NOW - timedelta(seconds=30))
        self.assertEqual(ended, ["ma-good"])
        self.assertEqual(code, 1)

    def test_a_missing_database_ends_no_step(self):
        quiet = (NOW - timedelta(hours=1)).isoformat()
        steps = [{"id": "ma-quiet", "started_at": quiet,
                  "metadata": {"gc.root_bead_id": "ma-r3", "marble.change": "c1"}}]

        def missing(since):
            raise FileNotFoundError("no OpenCode database")

        code, ended = self.sweep(steps, missing)
        self.assertEqual(ended, [])
        self.assertEqual(code, 1)



class AgentTest(unittest.TestCase):
    """A scout step's nudge goes to the scout's session, not the maintainer's."""
    def nudge(self, step):
        listed, submitted = [], []
        def fake_run(*args, timeout=90):
            if args[:3] == ("gc", "session", "list"):
                agent = args[args.index("--template") + 1]
                listed.append(agent)
                return json.dumps({"sessions": [{"id": f"ses-{agent}"}]})
            if args[:3] == ("gc", "session", "submit"):
                submitted.append(args[3])
            return ""
        with patch.object(watch, "run", side_effect=fake_run):
            watch.nudge(step, 1, NOW)
        return listed, submitted
    def test_a_scout_step_nudges_the_scout(self):
        listed, submitted = self.nudge({"id": "ma-1", "metadata": {"gc.run_target": "scout"}})
        self.assertEqual((listed, submitted), (["scout"], ["ses-scout"]))
    def test_a_step_without_a_known_target_nudges_the_maintainer(self):
        for metadata in ({}, {"gc.run_target": "runner"}):
            listed, submitted = self.nudge({"id": "ma-1", "metadata": metadata})
            self.assertEqual((listed, submitted), (["maintainer"], ["ses-maintainer"]))


if __name__ == "__main__":
    unittest.main()
