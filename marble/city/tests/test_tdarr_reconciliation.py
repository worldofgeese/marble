import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
from marble_core.domain import tdarr_reconciliation as reconcile


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.batch = {"n": 10, "submitted_ms": 1000, "files": ["a", "b"],
                      "outcomes": {"a": "ok"}}
        self.state = {"version": 2, "paused": {"reason": "hold"}}
        self.census = {"a": {"inode": 1}, "b": {"inode": 2}}
        self.stats = {"a": (1048576, 2, 3), "b": (1048576, 2, 4)}
        self.rows = {p: {"TranscodeDecisionMaker": "Transcode success",
                         "lastTranscodeDate": 2500, "file_size": 1,
                         "statSync": {"mtimeMs": 2000}} for p in self.stats}
        self.proof = {"batch": 10, "submitted_ms": 1000, "results": {}}
        for p, stat in self.stats.items():
            self.proof["results"][p] = {
                "recorded": p == "a", "scan_matches": True, "manager_matches": True,
                "job_matches": True, "later_manager_events": 0, "changed_inode": True,
                "stat": {"bytes": stat[0], "mtime_ns": stat[1] * 1000000000, "inode": stat[2]},
                "row_decision": "Transcode success", "row_ms": 2500,
                "jobs": [{"_id": p, "start": 1100, "end": 2300, "status": "Transcode success"}]}

    def plan(self, now=5000, proof_time=4000):
        return reconcile.plan(self.state, self.batch, self.census, self.rows,
                              self.stats, self.proof, proof_time, now)

    def test_only_unrecorded_results_are_returned(self):
        self.assertEqual(self.plan(), {"b": {"size": 1048576, "row_ms": 2500, "job_id": "b"}})
        self.assertEqual(self.batch["outcomes"], {"a": "ok"})

    def test_all_or_nothing_on_changed_evidence(self):
        for mutate in (
                lambda p: p.update(manager_matches=False),
                lambda p: p.update(later_manager_events=1),
                lambda p: p["stat"].update(inode=99),
                lambda p: p["jobs"][0].update(start=900),
                lambda p: p.update(recorded=True),
                lambda p: p.update(row_ms=2501)):
            before = copy.deepcopy(self.proof)
            mutate(self.proof["results"]["b"])
            with self.assertRaises(ValueError):
                self.plan()
            self.proof = before

    def test_stale_future_or_different_batch_is_held(self):
        for now, timestamp in ((1000000, 1000), (1000, 2000)):
            with self.assertRaises(ValueError):
                self.plan(now, timestamp)
        self.proof["submitted_ms"] = 999
        with self.assertRaises(ValueError):
            self.plan()

    def test_active_or_unprotected_generation_is_held(self):
        self.state["paused"] = None
        with self.assertRaises(ValueError):
            self.plan()
        self.state["paused"] = {"reason": "hold"}
        self.census["b"]["inode"] = 4
        with self.assertRaises(ValueError):
            self.plan()


if __name__ == "__main__":
    unittest.main()
