import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
from marble_core.domain import tdarr_backlog as rules


class SummaryTests(unittest.TestCase):
    def test_summary_distinguishes_recorded_success_and_unverified_metrics(self):
        state = rules.fresh_state()
        state["files"] = {
            "a": {"status": "ok", "at": "2026-12-15T10:00:00+00:00", "acceptance": "unverified"},
            "b": {"status": "error", "at": "2026-12-15T09:00:00+00:00", "reason": "unknown"},
        }
        state["tdarr_read_retry"] = {"attempt": 2, "eligible_at": 1767225600}
        entries = [{"path": "a", "size": 1}, {"path": "b", "size": 1}]
        text = rules.summary_text(state, entries, datetime(2026, 12, 15, 11, tzinfo=timezone.utc))
        self.assertIn("Last recorded success: 2026-12-15T10:00 UTC", text)
        self.assertIn("Historical results awaiting acceptance checks: 1", text)
        self.assertIn("Read retries: 2, next eligible", text)
        self.assertIn("Held failure categories:", text)
        self.assertIn("no verified counters available", text)

    def test_empty_state_reports_no_success_or_retry(self):
        text = rules.summary_text(rules.fresh_state(), [], datetime.now(timezone.utc))
        self.assertIn("Last recorded success: none", text)
        self.assertIn("Read retries pending: 0", text)


if __name__ == "__main__":
    unittest.main()
