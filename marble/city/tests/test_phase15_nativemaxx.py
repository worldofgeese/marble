import importlib.util
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("render_tapestry", CITY / "assets" / "steps" / "render-tapestry.py")
tapestry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tapestry)


class Phase15NativemaxxTest(unittest.TestCase):
    def test_new_v2_formulas_parse_and_route_every_step(self):
        for name in (
            "marble-dominion-patrol.toml",
            "marble-chaos-drill.toml",
            "marble-ab-evolve.toml",
            "marble-sunday-tapestry.toml",
            "marble-gascity-nativemaxx.toml",
        ):
            data = tomllib.loads((CITY / "formulas" / name).read_text())
            self.assertEqual((data.get("requires") or {}).get("formula_compiler"), ">=2.0.0", f"{name} must declare [requires] formula_compiler >=2.0.0")
            self.assertTrue(data.get("steps"), f"{name} must define steps")
            for step in data["steps"]:
                rt = (step.get("metadata") or {}).get("gc.run_target")
                self.assertIn(rt, {"scout", "maintainer", "runner", "reviewer"}, f"{name}:{step['id']} missing gc.run_target")

    def test_new_native_formula_orders_reference_existing_formulas(self):
        for order_name in (
            "dominion-patrol.toml",
            "chaos-drill.toml",
            "sunday-tapestry.toml",
            "gascity-nativemaxx.toml",
        ):
            data = tomllib.loads((CITY / "orders" / order_name).read_text())
            order = data["order"]
            formula = order.get("formula")
            self.assertTrue(formula, f"{order_name} should dispatch a native formula")
            self.assertTrue((CITY / "formulas" / f"{formula}.toml").exists(), f"missing formula {formula}")

    def test_render_tapestry_svg(self):
        svg = tapestry.render_svg(
            [{"host": "loving-kypris", "os": "linux", "role": "marble-home", "status": "ok"},
             {"host": "desktop-6071t21", "os": "windows", "role": "workstation", "status": "warn"}],
            stats={"passes": 14, "fixes": 6, "drills": 1},
            generated_at="2026-12-06 20:00 UTC",
        )
        self.assertTrue(svg.startswith("<svg "))
        self.assertIn("loving-kypris", svg)
        self.assertIn("desktop-6071t21", svg)
        self.assertIn("Passes: 14", svg)


if __name__ == "__main__":
    unittest.main()
