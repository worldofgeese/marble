import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
spec = importlib.util.spec_from_file_location("tdarr_backlog_status", ASSETS / "tdarr-backlog.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ServiceStatusTests(unittest.TestCase):
    def test_only_known_aggregate_observations_are_shown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            path.write_text(json.dumps({"observed_at": 100, "outcome": "allowance-or-active-operation"}))
            self.assertIn("20 seconds ago", module.recovery_service_status(path, "search", 120))
            path.write_text(json.dumps({"observed_at": 100, "coverage": {"review-required": 1}}))
            self.assertIn("review-required", module.recovery_service_status(path, "intake evidence", 120))
            for value, kind in (({"observed_at": 100, "outcome": "/private/path"}, "search"),
                                ({"observed_at": 1000, "coverage": {}}, "intake evidence"),
                                ({"observed_at": 100, "coverage": {"private": 1}}, "intake evidence")):
                path.write_text(json.dumps(value))
                with self.assertRaises(ValueError):
                    module.recovery_service_status(path, kind, 120)


if __name__ == "__main__":
    unittest.main()
