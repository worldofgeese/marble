import importlib.util
import pathlib
import subprocess
import sys
import unittest
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[3]
MOD_PATH = ROOT / "marble/city/assets/time_budget.py"
spec = importlib.util.spec_from_file_location("time_budget", MOD_PATH)
tb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tb)


class TimeBudgetTests(unittest.TestCase):
    def test_step_wall_time_within_and_over_budget(self):
        now = datetime(2026, 12, 3, 22, 30, 0, tzinfo=timezone.utc)
        ok = tb.check_step_wall_time("2026-12-03T22:10:00Z", 1800, now=now)
        self.assertTrue(ok["ok"])
        over = tb.check_step_wall_time("2026-12-03T21:00:00Z", 1800, now=now)
        self.assertFalse(over["ok"])
        self.assertIn("exceeded budget", over["reason"])

    def test_pre_update_cutoff_blocks_at_2330_utc(self):
        before = tb.check_pre_update_change_cutoff(now=datetime(2026, 12, 3, 23, 29, tzinfo=timezone.utc))
        at = tb.check_pre_update_change_cutoff(now=datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc))
        daytime = tb.check_pre_update_change_cutoff(now=datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc))
        self.assertTrue(before["ok"])
        self.assertFalse(at["ok"])
        self.assertTrue(daytime["ok"])

    def test_migration_cutoff_blocks_at_2315_utc_with_exit_78(self):
        res_ok = subprocess.run(
            [sys.executable, str(MOD_PATH), "migration-cutoff", "--now", "2026-12-03T23:14:00Z"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout)
        res_late = subprocess.run(
            [sys.executable, str(MOD_PATH), "migration-cutoff", "--now", "2026-12-03T23:15:00Z"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_late.returncode, 78, res_late.stdout)


if __name__ == "__main__":
    unittest.main()
