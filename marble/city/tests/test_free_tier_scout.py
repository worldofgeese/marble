import importlib.util
import unittest
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets"
spec = importlib.util.spec_from_file_location("free_tier_scout", STEPS / "free-tier-scout.py")
scout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scout)


class FreeTierScoutTest(unittest.TestCase):
    def test_zero_spend_filter_rejects_credit_card(self):
        self.assertTrue(scout.is_zero_spend_candidate("New free tier OpenAI-compatible API at https://free.example/v1"))
        self.assertFalse(scout.is_zero_spend_candidate("Free tier available, credit card required for signup"))
        self.assertFalse(scout.is_zero_spend_candidate("Random unrelated discussion about GPUs"))

    def test_session_spec_gate(self):
        self.assertTrue(scout.meets_session_spec(128000, 32768))
        self.assertFalse(scout.meets_session_spec(8000, 32000))
        self.assertFalse(scout.meets_session_spec(128000, 4096))

    def test_extract_candidates_deduplicates(self):
        posts = [
            {"title": "Great free API", "body": "Free tier OpenAI-compatible https://api.foo.dev/v1", "subreddit": "LocalLLaMA"},
            {"title": "Duplicate", "body": "Free API https://api.foo.dev/v1", "subreddit": "opencode"},
            {"title": "Trap", "body": "Free tier but credit card required https://trap.dev", "subreddit": "LocalLLaMA"},
        ]
        found = scout.extract_candidates(posts)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["urls"], ["https://api.foo.dev/v1"])


if __name__ == "__main__":
    unittest.main()
