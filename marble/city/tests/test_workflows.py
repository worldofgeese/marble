"""assets/workflows.py: which roots count as the city's workflows, and
skip_model_steps, which run-step.py uses to close a pass's model steps when the
model does not answer (bead home-manager-832c.11.15).

No bd: workflows.run is a fixture that answers from canned JSON.
"""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import workflows  # noqa: E402

FORMULA = sorted(p.stem for p in (workflows.CITY / "formulas").glob("*.toml"))[0]


def bead(bead_id, **meta):
    return {"id": bead_id, "status": "open", "metadata": meta}


class Workflows(unittest.TestCase):
    def listed(self, beads, **kwargs):
        calls = []

        def run(*args, timeout=None):
            calls.append(args)
            return json.dumps(beads)
        with mock.patch.object(workflows, "run", run):
            found = list(workflows.workflows(**kwargs))
        return found, calls

    def test_only_workflow_roots_of_a_city_formula_count(self):
        found, _ = self.listed([
            bead("ma-1", **{"gc.kind": "workflow", "gc.formula_name": FORMULA}),
            bead("ma-2", **{"gc.kind": "workflow", "gc.formula": FORMULA}),  # the older key
            bead("ma-3", **{"gc.kind": "workflow", "gc.formula_name": "mol-dog-backup"}),
            bead("ma-4", **{"gc.kind": "task", "gc.formula_name": FORMULA}),
            {"id": "ma-5", "metadata": None},
        ])
        self.assertEqual([(b["id"], name) for b, name in found],
                         [("ma-1", FORMULA), ("ma-2", FORMULA)])

    def test_an_empty_answer_is_no_workflow(self):
        with mock.patch.object(workflows, "run", lambda *a, **k: "  \n"):
            self.assertEqual(list(workflows.workflows()), [])

    def test_open_by_default_all_with_include_closed(self):
        _, calls = self.listed([])
        statuses = [c[c.index("--status") + 1] for c in calls]
        self.assertEqual(statuses, ["open", "in_progress", "blocked"])
        _, calls = self.listed([], include_closed=True)
        statuses = [c[c.index("--status") + 1] for c in calls]
        self.assertEqual(statuses, ["open", "in_progress", "blocked", "closed"])

    def test_created_after_is_passed_in_utc(self):
        after = datetime(2026, 12, 1, 23, 30, tzinfo=timezone(timedelta(hours=1)))
        beads = [
            {"id": "ma-old", "created_at": "2026-12-01T22:29:59Z",
             "metadata": {"gc.kind": "workflow", "gc.formula_name": "maintenance-pass"}},
            {"id": "ma-new", "created_at": "2026-12-01T22:30:00Z",
             "metadata": {"gc.kind": "workflow", "gc.formula_name": "maintenance-pass"}},
        ]
        found, _ = self.listed(beads, include_closed=True, created_after=after)
        self.assertEqual([b["id"] for b, _ in found], ["ma-new"])


class SkipModelSteps(unittest.TestCase):
    def test_closes_every_open_model_step_and_only_those(self):
        steps = [
            {"id": "s-1", "status": "open", "metadata": {"gc.run_target": "maintainer"}},
            {"id": "s-2", "status": "blocked", "metadata": {"gc.run_target": "maintainer"}},
            {"id": "s-3", "status": "closed", "metadata": {"gc.run_target": "maintainer"}},
            {"id": "s-4", "status": "open", "metadata": {"gc.run_target": "runner"}},
            {"id": "s-5", "status": "open"},
        ]
        calls = []

        def run(*args, timeout=None):
            calls.append(args)
            return json.dumps(steps) if args[:2] == ("gc", "ready") else ""
        with mock.patch.object(workflows, "run", run):
            workflows.skip_model_steps("ma-root", "the model did not answer")
        listings = [c for c in calls if c[:2] == ("gc", "ready")]
        self.assertEqual([c[c.index("--status") + 1] for c in listings],
                         ["open", "in_progress", "blocked", "closed"])
        self.assertEqual(listings[0][listings[0].index("--metadata-field") + 1], "gc.root_bead_id=ma-root")
        changed = [(a[2], a[3]) for a in calls if a[:2] == ("gc", "bd")]
        self.assertEqual(changed, [("update", "s-1"), ("close", "s-1"),
                                   ("update", "s-2"), ("close", "s-2")])
        bd_calls = [c for c in calls if c[:2] == ("gc", "bd")]
        update, close = bd_calls[0], bd_calls[1]
        self.assertIn("gc.outcome=skipped", update)
        self.assertIn("marble.notes=Not run: the model did not answer.", update)
        self.assertNotIn("--force", close)  # sqlite-beads infra store rejects --force

    def test_no_steps_is_no_call(self):
        calls = []

        def run(*args, timeout=None):
            calls.append(args)
            return ""
        with mock.patch.object(workflows, "run", run):
            workflows.skip_model_steps("ma-root", "x")
        self.assertEqual([c for c in calls if c[:2] == ("gc", "bd")], [])


class Run(unittest.TestCase):
    def test_run_works_in_the_city_and_checks(self):
        seen = {}

        def fake(args, **kwargs):
            seen.update(kwargs, args=args)
            return mock.Mock(stdout="ok")
        with mock.patch.object(workflows.subprocess, "run", fake), \
                mock.patch.object(workflows, "DEADLINE", None):
            self.assertEqual(workflows.run("bd", "list"), "ok")
        self.assertEqual(seen["args"], ("bd", "list"))
        self.assertEqual(seen["cwd"], workflows.CITY)
        self.assertTrue(seen["check"])
        self.assertEqual(seen["timeout"], workflows.RUN_TIMEOUT)

    def test_time_left_is_none_without_a_deadline(self):
        with mock.patch.object(workflows, "DEADLINE", None):
            self.assertIsNone(workflows.time_left())


if __name__ == "__main__":
    unittest.main()
