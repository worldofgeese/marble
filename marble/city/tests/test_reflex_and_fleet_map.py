"""Tests for event-driven homelab reflexes (15.4) and living topology map (15.5)."""
import importlib.util
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parent.parent


def load_fleet_map():
    spec = importlib.util.spec_from_file_location("fleet_map", CITY / "assets" / "fleet-map.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HomelabReflexTest(unittest.TestCase):
    def test_reflex_order_uses_native_event_trigger_and_scout_formula(self):
        order = tomllib.loads((CITY / "orders" / "homelab-reflex.toml").read_text())["order"]
        self.assertEqual(order["trigger"], "event")
        self.assertEqual(order["on"], "homelab.fault")
        self.assertEqual(order["formula"], "homelab-reflex")

        formula = tomllib.loads((CITY / "formulas" / "homelab-reflex.toml").read_text())
        self.assertEqual(formula["formula"], "homelab-reflex")
        self.assertEqual((formula.get("requires") or {}).get("formula_compiler"), ">=2.0.0")
        steps = formula["steps"]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["metadata"]["gc.run_target"], "scout")


class FleetMapTest(unittest.TestCase):
    def test_fleet_map_order_and_markdown_render(self):
        order = tomllib.loads((CITY / "orders" / "fleet-map.toml").read_text())["order"]
        self.assertEqual(order["trigger"], "cooldown")
        self.assertEqual(order["exec"], "assets/fleet-map.py")

        mod = load_fleet_map()
        sample = {
            "generated_at": "2026-12-02T07:20:00+00:00",
            "rigs": ["marble (HQ)", "openclaw-config", "mother-stack"],
            "hosts": {
                "loving-kypris": {"reachable": True, "containers": [{"name": "marble", "status": "Up 2h"}], "error": ""},
                "mother": {
                    "reachable": True,
                    "containers": [{"name": "jellyfin", "status": "Up 3d"}],
                    "compose": [{"name": "docker", "status": "running(12)", "config_files": "/var/services/homes/taohansen/docker/docker-compose.yml"}],
                    "error": "",
                },
                "paphos": {"reachable": True, "hostname": "paphos", "failed_units": [], "error": ""},
            },
            "forgejo_repos": [{"full_name": "kypris/mother-stack", "private": True, "default_branch": "main", "updated_at": ""}],
        }
        md = mod.render_markdown(sample)
        self.assertIn("mother-stack", md)
        self.assertIn("kypris/mother-stack", md)
        self.assertIn("Compose `docker`", md)
        self.assertIn("All systemd services healthy.", md)


if __name__ == "__main__":
    unittest.main()
