import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), STEPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


whisper = _load("dominion-whisper")
atlas = _load("arch-atlas")


class PredictiveAtlasTest(unittest.TestCase):
    def test_disk_linear_regression_predicts_days_to_full(self):
        # Growing 2% per day: day 0=75%, day 5=85% -> 5 days left to 95%
        days = whisper.days_until_full([(0, 75.0), (1, 77.0), (2, 79.0), (5, 85.0)], threshold_pct=95.0)
        self.assertEqual(days, 5.0)
        # Flat usage returns None
        self.assertIsNone(whisper.days_until_full([(0, 50.0), (5, 50.0)]))

    def test_smart_nvme_wear_and_media_errors(self):
        findings = whisper.analyze_smart({
            "smart_status": {"passed": True},
            "nvme_smart_health_information_log": {"percentage_used": 86, "media_errors": 2, "available_spare": 100, "available_spare_threshold": 10},
        })
        sigs = {f["signal"] for f in findings}
        self.assertIn("nvme_wear", sigs)
        self.assertIn("nvme_media_errors", sigs)

    def test_tls_expiry_check(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        alerts = whisper.check_tls_expiries([
            {"host": "marble.hound-celsius.ts.net", "not_after": "2026-12-15T00:00:00Z"},
            {"host": "paphos.hound-celsius.ts.net", "not_after": "2027-03-01T00:00:00Z"},
        ], now=now)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["host"], "marble.hound-celsius.ts.net")

    def test_arch_atlas_renders_mermaid_and_excluded_peers(self):
        md = atlas.render_atlas(generated_at="2026-12-04 22:00 UTC")
        self.assertIn("```mermaid", md)
        self.assertIn("m-02877", md)
        # desktop-6071t21 was sold 2026-12-19: listed as excluded, not as a peer
        topology, _, excluded = md.partition("## Explicitly Excluded Peers")
        self.assertNotIn("desktop-6071t21", topology)
        self.assertIn("desktop-6071t21", excluded)
        self.assertIn("sold 2026-12-19", excluded)


if __name__ == "__main__":
    unittest.main()
