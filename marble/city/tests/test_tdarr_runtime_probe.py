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
        for i, (old, new) in enumerate(zip(probe.PREVIOUS_REFERENCE, probe.APPROVED), 2):
            self.rows[i] = [old, new, new, new]

    def test_exact_reviewed_release_with_previous_reference(self):
        self.assertTrue(probe.plugin_hashes_match(self.rows))

    def test_updated_reference(self):
        self.rows[2][0] = probe.APPROVED[0]
        self.assertTrue(probe.plugin_hashes_match(self.rows))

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
