#!/usr/bin/env python3
"""Tests for stall-watch.py wall-clock budget, --force close, and checked-classify recovery (home-manager-832c.11.39)."""
import hashlib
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

spec = importlib.util.spec_from_file_location("stall_watch", ASSETS / "stall-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)

NOW = datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc)


class StallWatchBudgetTest(unittest.TestCase):
    def test_end_model_work_passes_force_to_bd_close(self):
        calls = []

        def fake_run(*args, timeout=90):
            calls.append(args)
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            passes = Path(tmp)
            (passes / "ma-root").mkdir()
            (passes / "ma-root" / "classify.json").write_text('{"changes": []}\n')
            step = {"id": "ma-step", "metadata": {"gc.root_bead_id": "ma-root"}}
            with patch.object(watch, "PASSES", passes), \
                 patch.object(watch, "sessions", return_value=[]), \
                 patch.object(watch, "run", side_effect=fake_run), \
                 patch.object(watch, "skip_model_steps"):
                watch.end_model_work(step, "ma-root", "classify", NOW)
        close_calls = [c for c in calls if c[:3] == ("gc", "bd", "close")]
        self.assertEqual(len(close_calls), 1)
        self.assertNotIn("--force", close_calls[0])

    def test_classify_exceeding_wall_clock_without_passing_check_is_ended(self):
        started = (NOW - timedelta(minutes=watch.MAX_STEP_MINUTES + 5)).isoformat()
        step = {
            "id": "ma-oppmj",
            "started_at": started,
            "metadata": {"gc.root_bead_id": "ma-ky1gw"},
        }
        ended = []

        def fake_run(*args, timeout=90):
            if args[:3] == ("gc", "ready", "--status"):
                return json.dumps([step])
            if args[:2] == ("gc", "ready"):
                return "[]"
            if args[:4] == ("gc", "bd", "show", "ma-ky1gw"):
                return json.dumps({"id": "ma-ky1gw", "status": "open", "metadata": {}})
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            passes = Path(tmp)
            (passes / "ma-ky1gw").mkdir()
            with patch.object(watch, "PASSES", passes), \
                 patch.object(watch, "datetime") as mock_dt, \
                 patch.object(watch, "finish_interrupted_closes", return_value=[]), \
                 patch.object(watch, "run", side_effect=fake_run), \
                 patch.object(watch, "last_write", return_value=NOW - timedelta(seconds=30)), \
                 patch.object(watch, "end_model_work", side_effect=lambda *a, **kw: (ended.append((a, kw)), "ended")[1]):
                mock_dt.now.return_value = NOW
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat
                watch.main()
        self.assertEqual(len(ended), 1)
        self.assertIn("wall-clock budget", ended[0][1].get("reason", ""))

    def test_classify_with_passing_check_finishes_cleanly_instead_of_discarding(self):
        started = (NOW - timedelta(minutes=watch.MAX_STEP_MINUTES + 5)).isoformat()
        step = {
            "id": "ma-oppmj",
            "started_at": started,
            "metadata": {"gc.root_bead_id": "ma-ky1gw"},
        }
        calls = []

        def fake_run(*args, timeout=90):
            calls.append(args)
            if args[:3] == ("gc", "ready", "--status"):
                return json.dumps([step])
            if args[:2] == ("gc", "ready"):
                return "[]"
            if args[:4] == ("gc", "bd", "show", "ma-ky1gw"):
                return json.dumps({"id": "ma-ky1gw", "status": "open", "metadata": {}})
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            passes = Path(tmp)
            pdir = passes / "ma-ky1gw"
            pdir.mkdir()
            plan_bytes = b'{"changes": [{"title": "keep me"}]}\n'
            (pdir / "classify.json").write_bytes(plan_bytes)
            sha = hashlib.sha256(plan_bytes).hexdigest()
            (pdir / "classify-check.json").write_text(json.dumps({
                "ok": True, "problems": [], "plan_sha256": sha,
            }))
            with patch.object(watch, "PASSES", passes), \
                 patch.object(watch, "datetime") as mock_dt, \
                 patch.object(watch, "finish_interrupted_closes", return_value=[]), \
                 patch.object(watch, "sessions", return_value=["ma-wisp-1"]), \
                 patch.object(watch, "run", side_effect=fake_run), \
                 patch.object(watch, "last_write", return_value=NOW - timedelta(seconds=30)):
                mock_dt.now.return_value = NOW
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat
                watch.main()
            self.assertEqual((pdir / "classify.json").read_bytes(), plan_bytes)
            self.assertFalse((pdir / "classify.stalled.json").exists())
        close_calls = [c for c in calls if c[:4] == ("gc", "bd", "close", "ma-oppmj")]
        self.assertEqual(len(close_calls), 1)
        self.assertNotIn("--force", close_calls[0])



    def test_end_model_work_handles_workflow_without_pass_dir(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(args)
            return ""

        step = {"id": "gcg-116829", "title": "audit", "metadata": {}}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(watch, "PASSES", Path(tmp)),                  patch.object(watch, "run", side_effect=fake_run),                  patch.object(watch, "skip_model_steps") as mock_skip:
                note = watch.end_model_work(
                    step, "gcg-116825", "audit", NOW,
                    reason="exceeded wall-clock budget",
                )
        self.assertIn("no pass directory existed for this workflow", note)
        self.assertTrue(any(c[:4] == ("gc", "bd", "close", "gcg-116829") for c in calls))
        mock_skip.assert_called_once()


    def test_classify_gets_one_wrap_up_nudge_at_40_minutes(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("gc", "ready") and "--status" in args:
                if "gc.run_target=maintainer" in args:
                    return json.dumps([{
                        "id": "ma-cls40",
                        "title": "classify",
                        "started_at": (NOW - timedelta(minutes=41)).isoformat(),
                        "metadata": {"gc.root_bead_id": "ma-root40"},
                    }])
                return "[]"
            if args[:2] == ("gc", "ready"):
                return "[]"
            if args[:3] == ("gc", "bd", "show"):
                return json.dumps({"id": "ma-root40", "status": "open", "metadata": {}})
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            passes = Path(tmp)
            (passes / "ma-root40").mkdir()
            with patch.object(watch, "PASSES", passes), \
                 patch.object(watch, "datetime") as mock_dt, \
                 patch.object(watch, "finish_interrupted_closes", return_value=[]), \
                 patch.object(watch, "sessions", return_value=["ma-wisp-40"]), \
                 patch.object(watch, "run", side_effect=fake_run), \
                 patch.object(watch, "last_write", return_value=NOW - timedelta(seconds=20)):
                mock_dt.now.return_value = NOW
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat
                watch.main()
            self.assertFalse((passes / "ma-root40" / "classify.json").exists())

        submits = [c for c in calls if c[:3] == ("gc", "session", "submit")]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0][3], "ma-wisp-40")
        self.assertIn("--intent", submits[0])
        self.assertIn("follow_up", submits[0])
        self.assertIn("/srv/marble/passes/ma-root40/classify.json", submits[0][4])
        self.assertTrue(any(
            c[:4] == ("gc", "bd", "update", "ma-cls40")
            and any(a.startswith("marble.wrap_up_nudged_at=") for a in c)
            for c in calls
        ))
        self.assertFalse(any(c[:3] == ("gc", "session", "close") for c in calls))

    def test_classify_wrap_up_nudge_does_not_repeat_once_stamped(self):
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(args)
            if args[:2] == ("gc", "ready") and "--status" in args:
                if "gc.run_target=maintainer" in args:
                    return json.dumps([{
                        "id": "ma-cls45",
                        "title": "classify",
                        "started_at": (NOW - timedelta(minutes=45)).isoformat(),
                        "metadata": {
                            "gc.root_bead_id": "ma-root45",
                            "marble.wrap_up_nudged_at": (NOW - timedelta(minutes=4)).isoformat(),
                        },
                    }])
                return "[]"
            if args[:2] == ("gc", "ready"):
                return "[]"
            if args[:3] == ("gc", "bd", "show"):
                return json.dumps({"id": "ma-root45", "status": "open", "metadata": {}})
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            passes = Path(tmp)
            (passes / "ma-root45").mkdir()
            with patch.object(watch, "PASSES", passes), \
                 patch.object(watch, "datetime") as mock_dt, \
                 patch.object(watch, "finish_interrupted_closes", return_value=[]), \
                 patch.object(watch, "sessions", return_value=["ma-wisp-45"]), \
                 patch.object(watch, "run", side_effect=fake_run), \
                 patch.object(watch, "last_write", return_value=NOW - timedelta(seconds=20)):
                mock_dt.now.return_value = NOW
                mock_dt.fromisoformat.side_effect = datetime.fromisoformat
                watch.main()

        self.assertFalse(any(c[:3] == ("gc", "session", "submit") for c in calls))
        self.assertFalse(any(c[:3] == ("gc", "session", "close") for c in calls))

if __name__ == "__main__":
    unittest.main()
