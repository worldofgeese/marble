"""Tests for tiered-usage ledger and capability-scorecard.py."""
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

CITY_DIR = Path(__file__).resolve().parents[1]
if str(CITY_DIR / "assets") not in sys.path:
    sys.path.insert(0, str(CITY_DIR / "assets"))


def _load_scorecard():
    path = CITY_DIR / "assets" / "capability-scorecard.py"
    spec = importlib.util.spec_from_file_location("capability_scorecard", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestCapabilityScorecard(unittest.TestCase):
    def test_omniroute_adapter_writes_tiered_usage_ledger(self):
        from marble_core.adapters.omniroute import OmniRouteInferenceAdapter, InferenceExhaustedError
        from marble_core.ports.inference import CompletionRequest

        class _Secrets:
            def get(self, name, *, env_var=None):
                return "k"

        def _ok_post(url, headers, payload, timeout):
            return {"model": "openai/gpt-oss-120b", "choices": [{"message": {"content": "ok"}}]}

        def _fail_post(url, headers, payload, timeout):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "tiered-usage.jsonl"
            ad = OmniRouteInferenceAdapter(
                secrets=_Secrets(),
                candidate_models=["groq/openai/gpt-oss-120b"],
                limits={},
                transport=_ok_post,
                ledger_path=ledger,
            )
            resp = ad.complete(CompletionRequest(prompt="hi", preferred_tier="fast"))
            self.assertEqual(resp.text, "ok")

            bad = OmniRouteInferenceAdapter(
                secrets=_Secrets(),
                candidate_models=["groq/openai/gpt-oss-120b"],
                limits={},
                transport=_fail_post,
                ledger_path=ledger,
            )
            with self.assertRaises(InferenceExhaustedError):
                bad.complete(CompletionRequest(prompt="hi", preferred_tier="fast"))

            rows = [json.loads(l) for l in ledger.read_text().splitlines() if l.strip()]
            self.assertEqual(len(rows), 2)
            self.assertTrue(rows[0]["ok"])
            self.assertEqual(rows[0]["model"], "openai/gpt-oss-120b")
            self.assertFalse(rows[1]["ok"])
            self.assertIn("boom", rows[1]["error"])

    def test_check_orders_flags_stale_and_pending_cron(self):
        sc = _load_scorecard()
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        orders = sc.parse_order_list(
            "NAME TYPE TRIGGER INTERVAL/SCHED TARGET\n"
            "fresh-order exec cooldown 24h -\n"
            "stale-order exec cooldown 1h -\n"
            "new-cron formula cron 0 4 * * 3 -\n"
            "evt-order formula event homelab.fault -\n"
        )
        hist = {
            "fresh-order": datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc),
            "stale-order": datetime(2026, 12, 5, 8, 0, 0, tzinfo=timezone.utc),
            "new-cron": None,
            "evt-order": None,
        }
        res = sc.check_orders(orders, lambda n: hist[n], now=now)
        self.assertEqual(res["stale"], ["stale-order"])
        self.assertEqual(res["never_run"], ["new-cron"])

    def test_summarize_tiered_usage_and_artifacts_and_opencode(self):
        sc = _load_scorecard()
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ledger = root / "tiered-usage.jsonl"
            ledger.write_text(
                json.dumps({"ts": "2026-12-05T11:00:00Z", "ok": True, "tier_used": "fast", "model": "gpt-oss", "latency_ms": 500}) + "\n" +
                json.dumps({"ts": "2026-12-05T11:30:00Z", "ok": True, "tier_used": "medium", "model": "command-a", "latency_ms": 1500}) + "\n" +
                json.dumps({"ts": "2026-11-01T00:00:00Z", "ok": True, "tier_used": "fast", "model": "old", "latency_ms": 100}) + "\n"
            )
            usage = sc.summarize_tiered_usage(ledger, window_days=7, now=now)
            self.assertEqual(usage["ok"], 2)
            self.assertEqual(usage["by_tier"], {"fast": 1, "medium": 1})
            self.assertEqual(usage["median_latency_ms"], 1000)

            fresh = root / "dominion-peers.json"
            fresh.write_text("{}")
            os.utime(fresh, (now.timestamp() - 3600, now.timestamp() - 3600))
            arts = sc.check_artifacts(state_dir=root, specs=[("dominion-peers.json", 24), ("missing.json", 24)], now=now)
            self.assertEqual(arts["stale_or_missing"], ["missing.json"])

            db = root / "opencode.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE session (id TEXT, time_created INTEGER)")
            con.execute("CREATE TABLE part (id TEXT, time_created INTEGER, data TEXT)")
            ts_ms = int((now.timestamp() - 3600) * 1000)
            con.execute("INSERT INTO session VALUES ('s1', ?)", (ts_ms,))
            con.execute("INSERT INTO part VALUES ('p1', ?, ?)", (ts_ms, json.dumps({"type": "tool", "tool": "ketch_search"})))
            con.execute("INSERT INTO part VALUES ('p2', ?, ?)", (ts_ms, json.dumps({"type": "tool", "tool": "bash"})))
            con.commit()
            con.close()

            oc = sc.summarize_opencode_tools(db_path=db, window_days=7, now=now)
            self.assertTrue(oc["available"])
            self.assertEqual(oc["sessions"], 1)
            self.assertEqual(oc["mcp"]["ketch"], 1)

            txt = sc.format_report({
                "generated_at": "2026-12-05T12:00:00Z",
                "orders": {"total": 4, "stale": [], "never_run": []},
                "tiered_usage": usage,
                "artifacts": arts,
                "opencode": oc,
            })
            self.assertIn("Tiered LLM (7d): 2/2 ok", txt)
            self.assertIn("ketch=1", txt)



    def test_find_stalled_wisps_flags_old_order_run_molecules(self):
        sc = _load_scorecard()
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        beads = [
            {"id": "ma-old", "status": "open", "issue_type": "molecule", "labels": ["order-run:dominion-patrol"], "created_at": "2026-12-05T17:13:57Z"},
            {"id": "ma-fresh", "status": "open", "issue_type": "molecule", "labels": ["order-run:dominion-patrol"], "created_at": "2026-12-06T11:55:00Z"},
            {"id": "ma-task", "status": "open", "issue_type": "task", "labels": [], "created_at": "2026-12-01T00:00:00Z"},
        ]
        stalled = sc.find_stalled_wisps(beads, max_age_minutes=30, now=now)
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["id"], "ma-old")
        self.assertEqual(stalled[0]["order"], "dominion-patrol")

class DigestTest(unittest.TestCase):
    def test_the_digest_is_a_silent_notice(self):
        sc = _load_scorecard()
        sent = []
        notifier = type("N", (), {"send": lambda self, notice: sent.append(notice) or "sent"})()
        self.assertEqual(sc.send_digest("all fine", notifier=notifier), "sent")
        self.assertEqual((sent[0].subject, sent[0].body, sent[0].loud), ("Capability scorecard", "all fine", False))
        self.assertTrue(sent[0].dedup.startswith("capability-scorecard-"))


if __name__ == "__main__":
    unittest.main()


class TestDagCheck(unittest.TestCase):
    def test_check_dag_detects_orphan_formulas(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "formulas").mkdir()
            (root / "orders").mkdir()
            (root / "assets").mkdir()
            (root / "formulas" / "wired-one.toml").write_text('formula = "wired-one"\n')
            (root / "formulas" / "orphan-one.toml").write_text('formula = "orphan-one"\n')
            (root / "orders" / "wired.toml").write_text('formula = "wired-one"\n')
            res = _load_scorecard().check_dag(city_dir=root)
            self.assertEqual(res["formula_count"], 2)
            self.assertEqual(res["orphan_formulas"], ["orphan-one"])
