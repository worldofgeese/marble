#!/usr/bin/env python3
"""Unit tests for Queen v2 & Synology Router sovereignty (ADR-0009, epic home-manager-832c.16)."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
CHECKS = ASSETS / "checks"
sys.dont_write_bytecode = True


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tombstones = load("tombstones_mod", ASSETS / "tombstones.py")
model_outcomes = load("model_outcomes_mod", ASSETS / "model_outcomes.py")
pick_model = load("pick_model_v2", STEPS / "pick-model.py")
classify = load("classify_v2", CHECKS / "classify.py")
survey = load("survey_v2", STEPS / "survey.py")
fire_drill = load("fire_drill_v2", ASSETS / "fire-drill.py")
fleet_map = load("fleet_map_v2", ASSETS / "fleet-map.py")
router = load("router_v2", STEPS / "router.py")


class TombstonesTest(unittest.TestCase):
    def test_record_dedup_and_ttl_expiry(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tombstones.json"
            t0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
            e1 = tombstones.record_tombstone(
                "ma-1", "c1", "Float forgejo-runner", ["openclaw.quadlets"], ["forgejo-runner.service"],
                "check failed", revert_sha="abc123", ttl_days=7, path=p, now=t0,
            )
            self.assertEqual(e1["attempts"], 1)
            e2 = tombstones.record_tombstone(
                "ma-2", "c1", "Float forgejo-runner", ["openclaw.quadlets"], ["forgejo-runner.service"],
                "check failed again", revert_sha="def456", ttl_days=7, path=p, now=t0 + timedelta(hours=1),
            )
            self.assertEqual(e2["attempts"], 2)
            self.assertEqual(len(tombstones.active_tombstones(path=p, now=t0 + timedelta(days=2))), 1)
            self.assertEqual(len(tombstones.active_tombstones(path=p, now=t0 + timedelta(days=10))), 0)

    def test_capture_failed_pass(self):
        with tempfile.TemporaryDirectory() as d:
            pdir = Path(d) / "pass"
            pdir.mkdir()
            (pdir / "plan.json").write_text('{"changes": []}\n')
            dest = Path(d) / "captures"
            saved = tombstones.capture_failed_pass(pdir, "ma-99", "c1", "reverted", dest_root=dest)
            self.assertIsNotNone(saved)
            self.assertTrue((saved / "plan.json").is_file())
            self.assertTrue((saved / "capture.json").is_file())


class ModelDarwinismTest(unittest.TestCase):
    def test_repeated_reverts_demote_model(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "outcomes.json"
            model_outcomes.record_outcome("opencode/bad-free", "revert", "p1", "c1", path=p)
            model_outcomes.record_outcome("opencode/bad-free", "revert", "p2", "c1", path=p)
            model_outcomes.record_outcome("opencode/good-free", "clean", "p3", "c1", path=p)
            model_outcomes.record_outcome("opencode/good-free", "clean", "p4", "c1", path=p)
            outcomes = model_outcomes.outcome_scores(path=p)
            self.assertLess(outcomes["opencode/bad-free"]["score"], 0)
            self.assertGreater(outcomes["opencode/good-free"]["score"], 0)
            bench = {
                "opencode/bad-free": {"json_ok": True, "latency_s": 0.5},
                "opencode/good-free": {"json_ok": True, "latency_s": 1.2},
            }
            ordered = pick_model.apply_bench_order(
                ["opencode/bad-free", "opencode/good-free"], bench,
                preferred="opencode/bad-free", outcomes=outcomes,
            )
            self.assertEqual(ordered, ["opencode/good-free", "opencode/bad-free"])


class FloatingMajorTagTest(unittest.TestCase):
    def test_single_integer_major_tag_is_floating_but_exact_semver_is_not(self):
        self.assertTrue(classify.floating("13"))
        self.assertTrue(classify.floating("latest"))
        self.assertFalse(classify.floating("13.2.2"))
        self.assertFalse(classify.floating("v2.5.0"))


class CausalTriageTest(unittest.TestCase):
    def test_benign_causal_and_burst_cap(self):
        pats = [
            {"id": "1", "container": "mother/gluetun", "pattern": "| └── Restart VPN on healthcheck failure: yes", "lines": 5},
            {"id": "2", "container": "mother/tdarr", "pattern": "Auto update not supported in Docker", "lines": 3},
            {"id": "3", "container": "mother/tdarr", "pattern": "Node LovingKypris deregistered", "lines": 1},
            {"id": "4", "container": "mother/nzbget", "pattern": "warn 1", "lines": 10},
            {"id": "5", "container": "mother/nzbget", "pattern": "warn 2", "lines": 9},
            {"id": "6", "container": "mother/nzbget", "pattern": "warn 3", "lines": 8},
            {"id": "7", "container": "mother", "pattern": "disk 95%", "lines": 1, "kind": "finding"},
        ]
        # Recent kypris reboot -> tdarr deregister suppressed, nzbget capped at 2, finding kept
        kept, supp = survey.filter_mother_patterns(pats, host_uptime_s=600, max_per_service=2)
        self.assertEqual([p["id"] for p in kept], ["4", "5", "7"])
        self.assertEqual({s["reason"] for s in supp}, {"benign-noise", "causal-kypris-reboot", "service-burst-cap"})
        # Long uptime -> tdarr deregister is NOT suppressed
        kept2, _ = survey.filter_mother_patterns(pats, host_uptime_s=20000, max_per_service=2)
        self.assertIn("3", [p["id"] for p in kept2])


class FireDrillTest(unittest.TestCase):
    def test_dolt_restore_drill_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as d:
            bdir = Path(d) / "dolt-backup" / "city"
            bdir.mkdir(parents=True)
            (bdir / "manifest").write_text("ok")
            proof = Path(d) / "restore-proof.json"
            now = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
            proof.write_text(json.dumps({"ok": True, "finished": "2026-12-02T10:00:00Z"}))
            out = Path(d) / "fire-drill.json"

            def fake_run(cmd, **kw):
                if cmd[:3] == ["dolt", "backup", "restore"]:
                    (Path(kw["cwd"]) / cmd[4]).mkdir(parents=True, exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0, "restored", "")
                if cmd[:2] == ["dolt", "sql"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"rows": [{"Table": "issues"}]}), "")
                raise AssertionError(f"unexpected cmd {cmd}")

            rep = fire_drill.run_fire_drill(Path(d) / "dolt-backup", proof, out, run=fake_run, now=now)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["dolt_restore_drill"]["table_count"], 1)
            self.assertTrue(out.is_file())


class AdoptionGapsTest(unittest.TestCase):
    def test_flags_containers_without_healthcheck(self):
        hosts = {
            "loving-kypris": {"containers": [
                {"name": "marble", "status": "Up 2 hours (healthy)"},
                {"name": "vaultwarden", "status": "Up 2 hours"},
            ]},
            "mother": {"containers": [{"name": "jellyfin", "status": "Up 3 days (healthy)"}]},
        }
        gaps = fleet_map.compute_adoption_gaps(hosts)
        self.assertEqual(gaps, [{"host": "loving-kypris", "container": "vaultwarden", "gap": "missing-healthcheck"}])


class SynologyRouterTest(unittest.TestCase):
    def test_srm_client_login_dynamic_path_sid_and_findings(self):
        seen = []

        def fake_opener(req, timeout):
            url = req.full_url
            body = req.data.decode() if req.data else ""
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query or body)
            api = (qs.get("api") or [""])[0]
            method = (qs.get("method") or [""])[0]
            seen.append((req.get_method(), api, method, (qs.get("_sid") or [""])[0]))
            if api == "SYNO.API.Info":
                return json.dumps({"success": True, "data": {
                    "SYNO.Core.System": {"path": "_____abc_entry.cgi", "maxVersion": 1},
                    "SYNO.Core.Network": {"path": "_____abc_entry.cgi", "maxVersion": 1},
                    "SYNO.Core.Network.Router.ConnectionStatus": {"path": "_____abc_entry.cgi", "maxVersion": 1},
                    "SYNO.Core.Network.Tool": {"path": "_____abc_entry.cgi", "maxVersion": 1},
                    "SYNO.Wifi.Network.NetworkDisabled": {"path": "_____abc_entry.cgi", "maxVersion": 1},
                    "SYNO.Wifi.Radio.Status": {"path": "_____abc_entry.cgi", "maxVersion": 1},
                }})
            if api == "SYNO.API.Auth" and method == "login":
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual((qs.get("enable_syno_token") or [""])[0], "yes")
                return json.dumps({"success": True, "data": {"sid": "SID123", "synotoken": "TOK9"}})
            if api == "SYNO.API.Auth" and method == "logout":
                return json.dumps({"success": True, "data": {}})
            # Every post-login call MUST pass _sid=SID123
            self.assertEqual((qs.get("_sid") or [""])[0], "SID123")
            if api == "SYNO.Core.System":
                return json.dumps({"success": True, "data": {"model": "RT2600ac", "version_string": "1.3.1", "time": "2026-12-02T10:00:00Z"}})
            if api == "SYNO.Core.Network":
                return json.dumps({"success": True, "data": {"wan_ip": "192.168.0.2", "gateway": "192.168.0.1"}})
            if api == "SYNO.Core.Network.Router.ConnectionStatus":
                return json.dumps({"success": True, "data": {"ipv4_status": "disconnected"}})
            if api == "SYNO.Wifi.Network.NetworkDisabled":
                return json.dumps({"success": True, "data": {"is_disabled": True}})
            if api == "SYNO.Wifi.Radio.Status":
                return json.dumps({"success": True, "data": {"radios": [{"band": "5GHz", "channel": 108}]}})
            if api == "SYNO.Core.Network.Tool":
                return json.dumps({"success": False, "error": {"code": 4360}})
            raise AssertionError(f"unexpected {api} {method}")

        with tempfile.TemporaryDirectory() as d:
            ef = Path(d) / "router.env"
            ef.write_text("SRM_URL=http://192.168.99.1:8000\nSRM_ACCOUNT=admin\nSRM_PASSWORD=secret\n")
            data = router.collect(
                client_factory=lambda u, a, p: router.SrmClient(u, a, p, opener=fake_opener),
                env_file=ef,
                now=datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc),
            )
        self.assertTrue(data["reached"])
        self.assertTrue(data["double_nat"])
        f = router.findings(data)
        joined = "\n".join(f)
        self.assertIn("disconnected", joined)
        self.assertIn("WiFi is disabled", joined)
        self.assertIn("clock skew", joined)
        self.assertIn("DFS channel 108", joined)
        self.assertIn("upstream gateway", joined)
        # Logout was called in finally
        self.assertEqual(seen[-1][1:3], ("SYNO.API.Auth", "logout"))

    def test_router_skill_exists(self):
        skill = CITY / "skills" / "marble-router" / "SKILL.md"
        self.assertTrue(skill.is_file())
        text = skill.read_text()
        self.assertIn("enable_syno_token=yes", text)
        self.assertIn("_sid", text)


    def test_reworded_repeat_refreshes_one_tombstone(self):
        # bead home-manager-832c.17: "... container" then "... service" is one change.
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tombstones.json"
            t0 = datetime(2026, 12, 10, tzinfo=timezone.utc)
            tombstones.record_tombstone("gcg-174659", "c1", "Add health check to seekarr container",
                                        ["openclaw.quadlets"], ["seekarr.service"], "settle failed",
                                        "91f1945", path=p, now=t0)
            e2 = tombstones.record_tombstone("gcg-182551", "c1", "Add HealthCmd to seekarr service",
                                             ["openclaw.quadlets"], ["seekarr.service"], "settle failed",
                                             "abc1234", path=p, now=t0 + timedelta(hours=7))
            rows = tombstones.active_tombstones(path=p, now=t0 + timedelta(days=1))
            self.assertEqual(len(rows), 1)
            self.assertEqual(e2["attempts"], 2)
            self.assertIs(tombstones.repeat_of("Add a health check to seekarr", ["openclaw.quadlets"],
                                               "seekarr.service", rows), rows[0])
            self.assertIsNone(tombstones.repeat_of("Add health check to prowlarr container",
                                                   ["openclaw.quadlets"], ["prowlarr.service"], rows))

    def test_a_tombstone_without_expiry_lasts_the_ttl_from_its_record(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tombstones.json"
            p.write_text(json.dumps([{"title": "x", "recorded_at": "2026-12-01T00:00:00Z"},
                                     {"title": "y"}, {"title": "z", "files": 5, "units": None}]))
            now = datetime(2026, 12, 10, tzinfo=timezone.utc)
            self.assertEqual([r["title"] for r in tombstones.active_tombstones(path=p, now=now)], ["x"])
            later = now + timedelta(days=10)
            self.assertEqual(tombstones.active_tombstones(path=p, now=later), [])

    def test_tombstone_string_files_not_split_into_characters(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tombstones.json"
            entry = tombstones.record_tombstone(
                "p1", "c1", "fix survey", "marble/city/assets/steps/survey.py, marble/city/a.py",
                "openclaw-gateway.service", "reverted", path=p,
            )
            self.assertEqual(entry["files"], ["marble/city/a.py", "marble/city/assets/steps/survey.py"])
            self.assertEqual(entry["units"], ["openclaw-gateway.service"])

if __name__ == "__main__":
    unittest.main()
