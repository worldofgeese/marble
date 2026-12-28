import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "probe", Path(__file__).resolve().parents[1] / "assets/tdarr-runtime-probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class PluginHashesTest(unittest.TestCase):
    def setUp(self):
        self.rows = [["same"] * 4 for _ in range(5)]
        for i, new in enumerate(probe.APPROVED, 2):
            self.rows[i] = [new] * 4

    def test_exact_reviewed_release(self):
        self.assertTrue(probe.plugin_hashes_match(self.rows))

    def test_pins_match_the_reviewed_policy_release(self):
        self.assertEqual(probe.APPROVED, (
            "330fde83afa98fafa4ea68d32c4c41f853c4f7bf7fea9e522d58c11813e7d87e",
            "ed9d16a9a27f73c671b714d71b135fa5883afc280676c8dba22cc8a9c5fc3f54",
        ))
        self.assertEqual(probe.PREVIOUS, (
            "9af09e434270e15e0f48eb9545b5ac6ad5cf4455bee3cafd29b541daeae28454",
            "5f6d1d7f0b500206f49e02f145175c306f77538eb977e53191e23f7a9d7df838",
        ))

    def test_previous_pair_is_approved_for_rollout_and_rollback(self):
        for i, old in enumerate(probe.PREVIOUS, 2):
            self.rows[i] = [old] * 4
        self.assertTrue(probe.plugin_hashes_match(self.rows))

    def test_mixed_qualified_generations_are_rejected(self):
        self.rows[2] = [probe.PREVIOUS[0]] * 4
        self.assertFalse(probe.approved_policy(self.rows[2:4]))
        self.assertTrue(probe.plugin_hashes_match(self.rows))

    def test_previous_policy_is_rejected_even_when_all_copies_agree(self):
        self.rows[2] = ["7e388380b13328f10e83c93a282889f1e2d471abb0f3b8cb2dafce34623537ac"] * 4
        self.rows[3] = ["c277e65c38c9993ef95e65dcff75196159ef74cf608a96dababf8b75c9a67084"] * 4
        self.assertFalse(probe.approved_policy(self.rows[2:4]))
        self.assertTrue(probe.plugin_hashes_match(self.rows))

    def test_unknown_reference_rejected(self):
        self.rows[2][0] = "unknown"
        self.assertFalse(probe.plugin_hashes_match(self.rows))

    def test_policy_must_be_pinned_even_when_all_copies_agree(self):
        self.rows[2] = ["unknown"] * 4
        self.assertTrue(probe.plugin_hashes_match(self.rows))
        self.assertFalse(probe.approved_policy(self.rows[2:4]))

    def test_incomplete_or_disagreeing_policies_cannot_be_approved(self):
        self.rows[3][2] = "unknown"
        self.assertFalse(probe.approved_policy(self.rows[2:4]))
        self.assertFalse(probe.approved_policy(self.rows[2:3]))

    def test_node_or_archive_drift_rejected(self):
        for column in (1, 2, 3):
            rows = [row[:] for row in self.rows]
            rows[3][column] = "unknown"
            self.assertFalse(probe.plugin_hashes_match(rows))

    def test_other_plugins_still_require_all_copies(self):
        self.rows[0][3] = "unknown"
        self.assertFalse(probe.plugin_hashes_match(self.rows))

    def test_incomplete_inventory_rejected(self):
        self.assertFalse(probe.plugin_hashes_match(self.rows[:-1]))
        self.rows[0].pop()
        self.assertFalse(probe.plugin_hashes_match(self.rows))
