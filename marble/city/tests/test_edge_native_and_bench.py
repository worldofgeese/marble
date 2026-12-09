"""Contract tests for 15.3 (model-bench + pick-model) and 15.7 (gc edge native cleanup)."""
from __future__ import annotations

import importlib.util
import json
import tomllib
import unittest
from datetime import datetime, timezone
from pathlib import Path
import tempfile

CITY_DIR = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EdgeNativeAndBenchTests(unittest.TestCase):
    def test_binding_snapshot_skip_retired_on_edge(self):
        cfg = tomllib.loads((CITY_DIR / "city.toml").read_text(encoding="utf-8"))
        skips = cfg.get("orders", {}).get("skip", [])
        self.assertNotIn("binding-snapshot", skips)

    def test_model_bench_order_is_valid_cooldown(self):
        order = tomllib.loads((CITY_DIR / "orders" / "model-bench.toml").read_text(encoding="utf-8"))["order"]
        self.assertEqual(order["trigger"], "cooldown")
        self.assertEqual(order["interval"], "24h")
        self.assertIn("model-bench.py", order["exec"])

    def test_model_bench_score_response_and_ranking(self):
        mb = load_module("model_bench", CITY_DIR / "assets" / "model-bench.py")
        ok, reason = mb.score_response('{"ok": true, "class": "log-noise", "units": ["example.service"]}')
        self.assertTrue(ok, reason)
        bad_fenced, _ = mb.score_response('```json\n{"ok": true}\n```')
        self.assertFalse(bad_fenced)
        bad_keys, _ = mb.score_response('{"ok": true, "class": "other", "units": []}')
        self.assertFalse(bad_keys)

        ranked = mb.rank_results([
            {"model": "slow-pass", "json_ok": True, "latency_s": 8.0},
            {"model": "fast-fail", "json_ok": False, "latency_s": 1.0},
            {"model": "fast-pass", "json_ok": True, "latency_s": 2.5},
        ])
        self.assertEqual([r["model"] for r in ranked], ["fast-pass", "slow-pass", "fast-fail"])

    def test_pick_model_apply_bench_order_demotes_failures(self):
        pm = load_module("pick_model_bench", CITY_DIR / "assets" / "steps" / "pick-model.py")
        scores = {
            "opencode/broken-free": {"json_ok": False, "latency_s": 1.0},
            "opencode/fast-free": {"json_ok": True, "latency_s": 2.0},
            "opencode/deepseek-v4.1-flash-free": {"json_ok": True, "latency_s": 4.0},
        }
        ordered = pm.apply_bench_order(
            ["opencode/deepseek-v4.1-flash-free", "opencode/broken-free", "opencode/untested-free", "opencode/fast-free"],
            scores,
            preferred="opencode/deepseek-v4.1-flash-free",
        )
        self.assertEqual(
            ordered,
            [
                "opencode/deepseek-v4.1-flash-free",
                "opencode/fast-free",
                "opencode/untested-free",
                "opencode/broken-free",
            ],
        )

    def test_pick_model_bench_scores_reads_fresh_file(self):
        pm = load_module("pick_model_bench_io", CITY_DIR / "assets" / "steps" / "pick-model.py")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "model-bench.json"
            p.write_text(json.dumps({
                "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "results": [{"model": "opencode/x", "json_ok": True, "latency_s": 1.5}],
            }), encoding="utf-8")
            scores = pm.bench_scores(path=p)
            self.assertEqual(scores["opencode/x"]["json_ok"], True)
            self.assertEqual(scores["opencode/x"]["latency_s"], 1.5)

    def test_gascity_native_skill_documents_edge_commands(self):
        text = (CITY_DIR / "skills" / "marble-gascity-native" / "SKILL.md").read_text(encoding="utf-8")
        for cmd in ("gc lint", "gc graph", "gc converge", "gc analyze", "gc dolt-cleanup"):
            self.assertIn(cmd, text)


    def test_model_bench_discover_models_prefers_live_free_models(self):
        mb = load_module("model_bench_discover", CITY_DIR / "assets" / "model-bench.py")
        fake_out = "\n".join([
            "omniroute/marble-free",
            "opencode/deepseek-v4.1-flash-free",
            "opencode/iceman-free",
            "opencode/seaglass-alpha-free",
            "anthropic/claude-opus-4",
        ])
        picked = mb.discover_models(limit=3, runner=lambda: (0, fake_out))
        self.assertEqual(picked, [
            "omniroute/marble-free",
            "opencode/deepseek-v4.1-flash-free",
            "opencode/seaglass-alpha-free",
        ])
        fallback = mb.discover_models(limit=2, runner=lambda: (1, ""))
        self.assertEqual(fallback, mb.DEFAULT_MODELS[:2])

    def test_model_bench_rotates_pinned_model_only_when_failed(self):
        mb = load_module("model_bench_rotate", CITY_DIR / "assets" / "model-bench.py")
        with tempfile.TemporaryDirectory() as td:
            mf = Path(td) / "model"
            mf.write_text("omniroute/marble-free\n", encoding="utf-8")
            results = [
                {"model": "opencode/mimo-v2.6-flash-free", "json_ok": True, "latency_s": 7.5},
                {"model": "omniroute/marble-free", "json_ok": False, "latency_s": 30.0},
            ]
            rotated = mb.rotate_pinned_model_if_failed(results, model_file=mf)
            self.assertEqual(rotated, "opencode/mimo-v2.6-flash-free")
            self.assertEqual(mf.read_text(encoding="utf-8").strip(), "opencode/mimo-v2.6-flash-free")

            # Now pinned model passes -> must not churn
            results_ok = [
                {"model": "opencode/fast-other", "json_ok": True, "latency_s": 2.0},
                {"model": "opencode/mimo-v2.6-flash-free", "json_ok": True, "latency_s": 7.5},
            ]
            self.assertIsNone(mb.rotate_pinned_model_if_failed(results_ok, model_file=mf))
            self.assertEqual(mf.read_text(encoding="utf-8").strip(), "opencode/mimo-v2.6-flash-free")

if __name__ == "__main__":
    unittest.main()
