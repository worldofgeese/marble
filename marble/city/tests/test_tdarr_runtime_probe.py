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

    def test_pins_match_the_reviewed_historical_policy_release(self):
        self.assertEqual(probe.APPROVED, (
            "b16dba4099cb024fd2a51708e5afdf1e913465cbc9cfed54f28fa97b9bdf14b8",
            "dd32263413aba2b076647126686c98213b56eefaf0bdbc15c6e882b472e0afc6",
        ))

    def test_previous_policy_is_rejected_even_when_all_copies_agree(self):
        self.rows[2] = ["7e388380b13328f10e83c93a282889f1e2d471abb0f3b8cb2dafce34623537ac"] * 4
        self.rows[3] = ["c277e65c38c9993ef95e65dcff75196159ef74cf608a96dababf8b75c9a67084"] * 4
        self.assertFalse(probe.plugin_hashes_match(self.rows))

    def test_unknown_reference_rejected(self):
        self.rows[2][0] = "unknown"
        self.assertFalse(probe.plugin_hashes_match(self.rows))

    def test_policy_must_be_pinned_even_when_all_copies_agree(self):
        self.rows[2] = ["unknown"] * 4
        self.assertFalse(probe.plugin_hashes_match(self.rows))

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
