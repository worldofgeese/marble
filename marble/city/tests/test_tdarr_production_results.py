import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets"))
from marble_core.domain.tdarr_backlog import result_category


class ProductionResults(unittest.TestCase):
    def test_only_anchored_known_production_results_are_classified(self):
        content = ("Reviewed media policy: Tdarr_Plugin_local_Policy_Production v1.0.0: "
                   "[DP2:CONTENT:METADATA_AMBIGUOUS] review required")
        verify = ("Independent media verification: Tdarr_Plugin_local_Policy_Production_Verify "
                  "(policy v1.0.0): [DP2:VERIFY:TRACK_MISSING] rejected")
        self.assertEqual(result_category(content), ("content", "METADATA_AMBIGUOUS"))
        self.assertEqual(result_category(verify), ("verify", "TRACK_MISSING"))
        self.assertEqual(result_category("filename " + verify)[0], "unknown")
        self.assertEqual(result_category(verify.replace("TRACK_MISSING", "UNRECOGNIZED"))[0], "unknown")
        self.assertEqual(result_category("Production verification held: tool failure")[0], "unknown")


if __name__ == "__main__":
    unittest.main()
