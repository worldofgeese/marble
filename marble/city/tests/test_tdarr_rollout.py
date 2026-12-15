import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
from marble_core.domain import tdarr_rollout as r


def fp(n=1):
    return dict(device=1, inode=n, bytes=20, mtime_ns=30, ctime_ns=40, sha256="a" * 64)


class RolloutTests(unittest.TestCase):
    def test_retry_preserves_prior_failure_and_is_idempotent(self):
        state = {"files": {"a": {"status": "needs-attention", "reason": "failure"}}}
        self.assertTrue(r.request(state, "a", fp(), "b" * 64, "now"))
        self.assertFalse(r.request(state, "a", fp(), "b" * 64, "later"))
        self.assertEqual(state["files"]["a"]["reason"], "failure")
        self.assertTrue(r.eligible(state["retry_requests"]["a"], fp(), "b" * 64))
        self.assertFalse(r.eligible(state["retry_requests"]["a"], fp(2), "b" * 64))
        with self.assertRaises(ValueError):
            r.request(state, "a", fp(2), "b" * 64, "later")
        state["retry_requests"]["a"]["status"] = "observed"
        self.assertTrue(r.request(state, "a", fp(2), "b" * 64, "later"))
        self.assertEqual(len(state["retry_history"]["a"]), 1)

    def test_no_retry_for_closed_success_or_invalid_fingerprint(self):
        state = {"files": {"a": {"status": "ok"}}}
        with self.assertRaises(ValueError):
            r.request(state, "a", fp(), "b" * 64, "now")
        with self.assertRaises(ValueError):
            r.request(state, "a", {}, "b" * 64, "now")

    def test_tiers_require_complete_verified_batch_and_device(self):
        state = {}
        self.assertFalse(r.record_clean_batch(state, ["verified"], False))
        for tier, following in ((1, 5), (5, 10), (10, 25), (25, 25)):
            self.assertFalse(r.record_clean_batch(state, ["verified"] * (tier - 1), True))
            self.assertFalse(r.record_clean_batch(state, ["failed"] * tier, True))
            self.assertTrue(r.record_clean_batch(state, ["verified"] * tier, True))
            self.assertEqual(r.limit(state), following)


if __name__ == "__main__":
    unittest.main()
