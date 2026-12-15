import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
from marble_core.domain import tdarr_cursor as cursor


class CursorTests(unittest.TestCase):
    def setUp(self):
        self.reason = "legacy failure"
        self.path = "movies/a.mp4"
        self.id = "/media/movies/a.mp4"
        self.batch = {"n": 10, "closed": "2026-12-15T11:01:25+00:00",
                      "submitted_ms": 1000, "files": [self.path],
                      "outcomes": {self.path: "error"},
                      "reconciliation": {"sha256": "a" * 64}}
        self.state = {"version": 2, "paused": {"reason": "incident"},
                      "errors_seen_ms": 2000, "batches": [self.batch],
                      "files": {self.path: {"batch": 10, "status": "error",
                                            "row_ms": 2000, "reason": self.reason}}}
        self.row = {"_id": self.id, "file": self.id, "lastTranscodeDate": 2000,
                    "TranscodeDecisionMaker": "Transcode error",
                    "transcodeErrorReason": self.reason, "file_size": 1,
                    "statSync": {"mtimeMs": 3000}}
        self.receipt = {"batch": 10, "submitted_ms": 1000, "results": {self.path: {
            "recorded": True, "scan_matches": True, "manager_matches": True,
            "job_matches": True, "later_manager_events": 0, "row_ms": 2000,
            "row_decision": "Transcode error", "stat": {"bytes": 1048576,
                "mtime_ns": 3000000000, "inode": 7},
            "jobs": [{"_id": "job", "start": 1100, "end": 2001,
                      "status": "Transcode error"}]}}}
        self.stats = {self.path: (1048576, 3, 7)}

    def plan(self, errors=None):
        return cursor.plan(self.state, errors if errors is not None else [self.row],
                           self.receipt, "a" * 64, {self.path: self.row},
                           self.stats, lambda s: s)

    def test_exact_recorded_error_only_and_no_mutation(self):
        before = copy.deepcopy(self.state)
        result = self.plan()
        self.assertEqual(list(result), [self.id])
        self.assertEqual(self.state, before)

    def test_unknown_tie_and_unexamined_history_refused(self):
        for extra in (dict(self.row, _id="/media/other.mp4"),
                      dict(self.row, lastTranscodeDate=2001),
                      dict(self.row, lastTranscodeDate=1999)):
            with self.assertRaises(ValueError):
                self.plan([self.row, extra])

    def test_changed_evidence_refused(self):
        for field in ("manager_matches", "job_matches", "scan_matches", "recorded"):
            self.receipt["results"][self.path][field] = False
            with self.assertRaises(ValueError):
                self.plan()
            self.receipt["results"][self.path][field] = True
        self.stats[self.path] = (1048576, 3, 8)
        with self.assertRaises(ValueError):
            self.plan()

    def test_all_51_ties_must_be_accounted_for(self):
        errors = [dict(self.row, _id=f"/media/{i}.mp4") for i in range(51)]
        with self.assertRaises(ValueError):
            self.plan(errors)

    def test_locked_copy_dry_run_interruption_and_second_run(self):
        assets = Path(__file__).resolve().parents[1] / "assets"
        spec = importlib.util.spec_from_file_location("adapter", assets / "tdarr-backlog.py")
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        receipt = json.dumps(self.receipt).encode()
        digest = hashlib.sha256(receipt).hexdigest()
        self.batch["reconciliation"]["sha256"] = digest
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = json.dumps(self.state).encode()
            (root / "state.json").write_bytes(raw)
            proof = root / ("reconcile." + digest + ".json")
            proof.write_bytes(receipt)
            proof.chmod(0o600)
            with patch.object(adapter, "STATE_DIR", root), \
                    patch.object(adapter.rules, "check_state", side_effect=lambda s: s), \
                    patch.object(adapter, "read_error_rows", return_value=[self.row]), \
                    patch.object(adapter, "file_rows", return_value={self.path: self.row}), \
                    patch.object(adapter, "stat_files", return_value=self.stats), \
                    patch.object(adapter, "submit", side_effect=AssertionError("dispatch")):
                self.assertEqual(adapter.do_reconcile_cursor(now, True), 0)
                self.assertEqual((root / "state.json").read_bytes(), raw)
                with patch.object(adapter, "save_state", side_effect=OSError("interrupted")):
                    self.assertEqual(adapter.do_reconcile_cursor(now, False), 1)
                self.assertEqual((root / "state.json").read_bytes(), raw)
                self.assertEqual(adapter.do_reconcile_cursor(now, False), 0)
                after = (root / "state.json").read_bytes()
                state = json.loads(after)
                for key in ("paused", "batches", "files", "errors_seen_ms"):
                    self.assertEqual(state[key], self.state[key])
                self.assertEqual(adapter.do_reconcile_cursor(now, False), 0)
                self.assertEqual((root / "state.json").read_bytes(), after)


if __name__ == "__main__":
    unittest.main()
