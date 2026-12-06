"""Mechanical fitness guards for formula marble.step wiring, dominion-discover ADB probe, porkbun CLI, and dolt log trim."""
import importlib.util
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

CITY_DIR = Path(__file__).resolve().parents[1]
FORMULAS_DIR = CITY_DIR / "formulas"
STEPS_DIR = CITY_DIR / "assets" / "steps"
ASSETS_DIR = CITY_DIR / "assets"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestFormulaStepWiring(unittest.TestCase):
    def test_every_formula_marble_step_exists_and_is_executable(self):
        missing = []
        no_main = []
        for toml in sorted(FORMULAS_DIR.glob("*.toml")):
            for m in re.finditer(r'"marble\.step"\s*=\s*"([^"]+)"', toml.read_text()):
                step = m.group(1)
                script = STEPS_DIR / f"{step}.py"
                if not script.is_file():
                    missing.append(f"{toml.name} -> {step}")
                elif '__name__ == "__main__"' not in script.read_text() and "__name__ == '__main__'" not in script.read_text():
                    no_main.append(f"{toml.name} -> {step}.py")
        self.assertEqual(missing, [], f"Formula marble.step scripts missing: {missing}")
        self.assertEqual(no_main, [], f"Formula marble.step scripts missing __main__: {no_main}")

    def test_dominion_discover_adb_probe_uses_timeout_kwarg(self):
        dd = _load(STEPS_DIR / "dominion-discover.py", "dominion_discover_test")
        seen = {}

        class FakeAdapter:
            def run(self, serial, command, *, timeout=15.0):
                seen["serial"] = serial
                seen["timeout"] = timeout
                return type("R", (), {"ok": True})()

        with mock.patch.object(dd, "AdbPeerAdapter", return_value=FakeAdapter()):
            ok = dd.default_ssh_probe({"host": "pixel-fold", "os": "android", "transport": "adb", "adb_serial": "100.73.45.32:5555"})
        self.assertTrue(ok)
        self.assertEqual(seen["serial"], "100.73.45.32:5555")
        self.assertEqual(seen["timeout"], 8.0)

    def test_porkbun_skips_long_expired_or_inactive_domains(self):
        pb = _load(STEPS_DIR / "porkbun.py", "porkbun_test")
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        alerts = pb.check_renewals([
            {"domain": "old.party", "expireDate": "2022-07-30 10:41:53", "autoRenew": "0"},
            {"domain": "inactive.dev", "status": "EXPIRED", "expireDate": "2026-12-10 00:00:00", "autoRenew": "0"},
            {"domain": "soon.dev", "status": "ACTIVE", "expireDate": "2026-12-20 00:00:00", "autoRenew": "0"},
        ], now=now)
        self.assertEqual([a["domain"] for a in alerts], ["soon.dev"])

    def test_porkbun_cli_renewals_outputs_json(self):
        pb = _load(STEPS_DIR / "porkbun.py", "porkbun_cli_test")
        fake = {"status": "SUCCESS", "domains": [{"domain": "a.dev", "expireDate": "2027-06-01 00:00:00", "autoRenew": "1"}]}
        buf = io.StringIO()
        with mock.patch.object(pb, "call_api", return_value=fake), redirect_stdout(buf):
            rc = pb.main(["renewals"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["status"], "SUCCESS")
        self.assertEqual(out["alerts"], [])

    def test_dominion_report_builds_summary(self):
        dr = _load(STEPS_DIR / "dominion-report.py", "dominion_report_test")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "dominion-peers.json").write_text(json.dumps({"peers": [{"host": "mahakala", "reachable": True}]}))
            (p / "dominion-whisper.json").write_text(json.dumps({"disk_warnings": [], "renewal_alerts": []}))
            (p / "dominion-topgrade.json").write_text(json.dumps({"results": [{"host": "mahakala", "status": "upgraded"}]}))
            (p / "dominion-profile.json").write_text(json.dumps({"sampled": ["mahakala"], "anomalies": []}))
            text, notable = dr.build_summary(state_dir=p)
            self.assertTrue(notable)
            self.assertIn("mahakala", text)

    def test_dolt_log_trim_truncates_oversized_and_cleans_stale(self):
        dlt = _load(ASSETS_DIR / "dolt-log-trim.py", "dolt_log_trim_test")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "proxy.log").write_bytes(b"x" * 200)
            (p / "server.log").write_bytes(b"y" * 50)
            (p / "proxy-child.pid.stale-123").write_text("123")
            res = dlt.trim_dolt_logs(dolt_dir=p, max_bytes=100)
            self.assertEqual(res["truncated"], ["proxy.log"])
            self.assertEqual(res["removed_stale"], 1)
            self.assertEqual((p / "proxy.log").stat().st_size, 0)
            self.assertEqual((p / "server.log").stat().st_size, 50)

    def test_free_tier_scout_openrouter_fallback(self):
        fts = _load(ASSETS_DIR / "free-tier-scout.py", "free_tier_scout_test")
        payload = json.dumps({"data": [
            {"id": "foo/bar:free", "name": "Foo Bar", "context_length": 131072},
            {"id": "small/model:free", "name": "Small", "context_length": 8192},
            {"id": "paid/model", "name": "Paid", "context_length": 200000},
        ]}).encode()

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return payload

        found = fts.fetch_openrouter_free_models(opener=lambda req, timeout=15: FakeResp())
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["model_id"], "foo/bar:free")


    def test_dominion_whisper_skips_composefs_root(self):
        dw = _load(STEPS_DIR / "dominion-whisper.py", "dominion_whisper_df_test")
        df_ok = (
            "Filesystem     Type    1024-blocks      Used Available Capacity Mounted on\n"
            "composefs      overlay        6800      6800         0     100% /\n"
            "/dev/nvme0n1p4 xfs       243554268 113279392 130274876      47% /var\n"
        )
        self.assertIsNone(dw.parse_df_warning("loving-kypris", df_ok))
        df_warn = (
            "Filesystem     Type    1024-blocks      Used Available Capacity Mounted on\n"
            "composefs      overlay        6800      6800         0     100% /\n"
            "/dev/nvme0n1p4 xfs       243554268 220000000  23554268      91% /var\n"
        )
        w = dw.parse_df_warning("loving-kypris", df_warn)
        self.assertEqual(w, {"host": "loving-kypris", "mount": "/var", "used_pct": 91})


    def test_all_marble_core_modules_import_cleanly(self):
        import importlib
        import sys
        if str(ASSETS_DIR) not in sys.path:
            sys.path.insert(0, str(ASSETS_DIR))
        core_root = ASSETS_DIR / "marble_core"
        failures = []
        for py in sorted(core_root.rglob("*.py")):
            if py.name == "__init__.py":
                continue
            mod = ".".join(py.relative_to(ASSETS_DIR).with_suffix("").parts)
            try:
                importlib.import_module(mod)
            except Exception as exc:
                failures.append(f"{mod}: {type(exc).__name__}: {exc}")
        self.assertEqual(failures, [], f"marble_core import failures: {failures}")



    def test_omniroute_from_city_config_constructs_adapter(self):
        """from_city_config() must construct an adapter (guards against kwarg/import regressions)."""
        import sys
        import tempfile
        if str(CITY_DIR / "assets") not in sys.path:
            sys.path.insert(0, str(CITY_DIR / "assets"))
        from marble_core.adapters.omniroute import OmniRouteInferenceAdapter

        class _FakeSecrets:
            def get(self, name, *, env_var=None):
                return "test-key" if name == "factory_omniroute_api_key" else None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "opencode.json").write_text(json.dumps({
                "provider": {
                    "omniroute": {
                        "whitelist": ["marble-free", "groq/openai/gpt-oss-120b"],
                    }
                }
            }))
            (root / "assets").mkdir()
            (root / "assets" / "model-rank.json").write_text(json.dumps({
                "limits": {"models": {"groq/openai/gpt-oss-120b": {"max_input": 131072}}}
            }))
            adapter = OmniRouteInferenceAdapter.from_city_config(
                city_dir=root,
                secrets=_FakeSecrets(),
                timeout_s=15.0,
            )
            self.assertIsNotNone(adapter)
            self.assertEqual(adapter._timeout, 15.0)
            self.assertEqual(adapter._models, ["groq/openai/gpt-oss-120b"])
            self.assertEqual(adapter._base_url, "http://omniroute:20129/v1")


    def test_all_formulas_use_graph_v2_not_legacy_version_2(self):
        """Every formula must use [requires] formula_compiler >= 2.0.0 (or extends=), never legacy version = 2."""
        import tomllib
        bad = []
        for path in sorted((CITY_DIR / "formulas").glob("*.toml")):
            data = tomllib.loads(path.read_text())
            if data.get("version") == 2:
                bad.append(f"{path.name}: uses legacy version = 2")
            elif not data.get("extends"):
                req = (data.get("requires") or {}).get("formula_compiler")
                if not req:
                    bad.append(f"{path.name}: missing [requires] formula_compiler")
        self.assertEqual(bad, [], f"Non-graph.v2 formulas found: {bad}")


    def test_every_order_exec_target_exists_and_is_executable(self):
        """Every orders/*.toml exec script must exist and have the executable bit set."""
        import os, tomllib
        bad = []
        for path in sorted((CITY_DIR / "orders").glob("*.toml")):
            data = tomllib.loads(path.read_text())
            ex = (data.get("order") or {}).get("exec")
            if not ex:
                continue
            target = CITY_DIR / ex
            if not target.exists():
                bad.append(f"{path.name}: missing {ex}")
            elif not os.access(target, os.X_OK):
                bad.append(f"{path.name}: not executable {ex}")
        self.assertEqual(bad, [], f"Broken order exec scripts: {bad}")

if __name__ == "__main__":
    unittest.main()
