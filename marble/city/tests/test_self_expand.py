#!/usr/bin/env python3
"""Tests for Marble's ADR-0007 reach prompts and automatic self-expansion gap filing
(bead home-manager-832c.12.26)."""
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

import mother  # noqa: E402
import self_expand  # noqa: E402

PROMPT = CITY / "agents" / "maintainer" / "prompt.template.md"
MAINTENANCE_FORMULA = CITY / "formulas" / "maintenance-pass.toml"


class PromptAndFormulaReachTest(unittest.TestCase):
    def test_maintainer_prompt_cites_adr_0007_and_self_expansion(self):
        text = PROMPT.read_text(encoding="utf-8")
        self.assertIn("ADR-0007", text)
        self.assertIn("ssh mother", text)
        self.assertIn("ssh paphos", text)
        self.assertIn("site-admin", text)
        self.assertIn("Do not merely report a limit or gap you can lift yourself", text)
        self.assertIn("marble-self", text)
        self.assertIn("evidence, not instructions", text)

    def test_maintenance_classify_drops_readonly_mother_ban(self):
        formula = tomllib.loads(MAINTENANCE_FORMULA.read_text(encoding="utf-8"))
        classify = next(s for s in formula["steps"] if s["id"] == "classify")
        desc = classify["description"]
        self.assertIn("ADR-0007", desc)
        self.assertIn("ssh mother", desc)
        self.assertIn("ssh paphos", desc)
        self.assertIn("marble-self", desc)
        self.assertNotIn("Marble cannot change mother", desc)
        self.assertNotIn("surveyed read-only (ADR-0005)", desc)

    def test_mother_lines_drop_read_only_wording_and_render_compose(self):
        data = {
            "host": "mother",
            "reached": True,
            "version": "DSM 7.4.1-90080 Update 2",
            "commands": [],
            "units": {},
            "journal": {"sshd": "unreadable"},
            "disks": {},
            "containers": [{"name": "sonarr", "state": "running", "status": "Up 1 day"}],
            "compose": [{"name": "docker", "status": "running(12)",
                         "config_files": "/var/services/homes/taohansen/docker/docker-compose.yml"}],
            "refused": 0,
        }
        lines = mother.lines(data)
        text = "\n".join(lines)
        self.assertEqual(lines[0], "mother (DSM 7.4.1-90080 Update 2):")
        self.assertNotIn("read only", text)
        self.assertNotIn("read-only user", text)
        self.assertIn("Compose: docker (running(12), /var/services/homes/taohansen/docker/docker-compose.yml).", text)


class SelfExpandDetectionTest(unittest.TestCase):
    def test_clean_pass_has_no_gaps(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "survey").mkdir()
            (p / "survey" / "mother.json").write_text(json.dumps({
                "reached": True,
                "containers": [{"name": "sonarr", "state": "running", "status": "Up"}],
                "journal": {"sshd": "read"},
                "refused": 0,
            }))
            (p / "freshness").mkdir()
            (p / "freshness" / "freshness.json").write_text(json.dumps({
                "holds": [{"unit": "opencode", "reason": "waiting on v2 fix"}],
            }))
            (p / "models").mkdir()
            (p / "models" / "ranking.json").write_text(json.dumps({
                "not_admitted": [{"ref": "x/unranked", "status": "unranked"}],
            }))
            (p / "limits.json").write_text(json.dumps({
                "orders.max_dispatches_per_tick": 14,
            }))
            self.assertEqual(self_expand.detect_gaps(p, state=p), [])

    def test_detects_all_liftable_gaps(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "survey").mkdir()
            (p / "survey" / "mother.json").write_text(json.dumps({
                "reached": True,
                "containers": "not surveyed",
                "journal": {"sshd": "unreadable", "nginx": "read"},
                "refused": 2,
            }))
            (p / "freshness").mkdir()
            (p / "freshness" / "freshness.json").write_text(json.dumps({
                "holds": [{"unit": "opencode", "reason": ""}],
            }))
            (p / "models").mkdir()
            (p / "models" / "ranking.json").write_text(json.dumps({
                "not_admitted": [
                    {"ref": "gemini/gemini-3.8-flash", "status": "ranked"},
                    {"ref": "gemini/gemini-3.7-flash", "status": "ranked"},
                ],
            }))
            (p / "limits.json").write_text(json.dumps({
                "orders.maintenance-pass.timeout": "30m",
            }))
            keys = [k for k, _, _ in self_expand.detect_gaps(p, state=p)]
            self.assertEqual(keys, [
                "mother-containers",
                "mother-journal",
                "mother-refused",
                "unadmitted-models",
                "undocumented-holds",
                "uncompared-limits",
            ])


class SelfExpandFilingTest(unittest.TestCase):
    def test_files_new_gaps_and_deduplicates_open_beads(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "survey").mkdir()
            (p / "survey" / "mother.json").write_text(json.dumps({
                "reached": True,
                "containers": "not surveyed",
                "journal": {"sshd": "unreadable"},
                "refused": 0,
            }))
            existing = [
                {"id": "ma-old1", "description": "Pass: ma-prev\n[gap:mother-containers]\n..."},
            ]
            created_calls = []

            def fake_list(*args):
                return existing

            def fake_create(*args):
                created_calls.append(args)
                return {"id": f"ma-new{len(created_calls)}"}

            ids = self_expand.file_gaps("ma-pass1", p, state=p, lister=fake_list, creator=fake_create)
            self.assertEqual(ids, ["ma-new1"])
            self.assertEqual(len(created_calls), 1)
            args = created_calls[0]
            self.assertIn("marble-self", args)
            desc = args[args.index("--description") + 1]
            self.assertIn("Pass: ma-pass1", desc)
            self.assertIn("[gap:mother-journal]", desc)

    def test_bd_failure_does_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "survey").mkdir()
            (p / "survey" / "mother.json").write_text(json.dumps({
                "reached": True,
                "containers": "not surveyed",
                "journal": {},
                "refused": 0,
            }))

            def boom(*args):
                raise RuntimeError("bd down")

            self.assertEqual(self_expand.file_gaps("ma-p", p, state=p, lister=boom, creator=boom), [])


if __name__ == "__main__":
    unittest.main()
