#!/usr/bin/env python3
"""Tests for Marble's native Gas City self-expansion and ADR-0007 reach."""
import sys
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
TESTS = CITY / "tests"
sys.path.insert(0, str(STEPS))
sys.path.insert(0, str(TESTS))
sys.dont_write_bytecode = True

import mother  # noqa: E402
import test_prompt_privacy  # noqa: E402

SKILLS = {
    "marble-self-expand": CITY / "skills" / "marble-self-expand" / "SKILL.md",
    "marble-gascity-native": CITY / "skills" / "marble-gascity-native" / "SKILL.md",
}


class NativeSkillsTest(unittest.TestCase):
    def test_native_city_skills_have_valid_frontmatter_and_no_secret_resolution(self):
        for name, path in SKILLS.items():
            with self.subTest(skill=name):
                self.assertTrue(path.is_file(), f"missing native city skill: {path}")
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("---\n"), f"{name}: missing YAML frontmatter")
                self.assertIn(f"\nname: {name}\n", text)
                self.assertIn("\ndescription: ", text)
                offending = test_prompt_privacy.offending_lines(path)
                self.assertEqual([], offending, f"{name} resolved a secret: {offending}")

    def test_self_expand_skill_gives_concrete_adr0007_and_bead_commands(self):
        text = SKILLS["marble-self-expand"].read_text(encoding="utf-8")
        for needle in (
            "ADR-0007",
            "ADR-0006",
            "ssh mother",
            "ssh paphos",
            "docker compose ls --format json",
            "bd list --status open --label marble-self --json",
            "bd create --type task --label marble-self",
        ):
            self.assertIn(needle, text)

    def test_gascity_native_skill_documents_v2_builtins_and_agentic_first(self):
        text = SKILLS["marble-gascity-native"].read_text(encoding="utf-8")
        for needle in (
            'formula_compiler = ">=2.0.0"',
            "[steps.check]",
            "[steps.retry]",
            "[steps.on_complete]",
            "[upstreams.<name>]",
            "gc skill list",
            "gc formula show",
            "gc order check",
            "gc sling",
            "gc worktree",
        ):
            self.assertIn(needle, text)

    def test_no_hardcoded_python_gap_filer(self):
        self.assertFalse((STEPS / "self_expand.py").exists())
        report_text = (STEPS / "report.py").read_text(encoding="utf-8")
        self.assertNotIn("self_expand", report_text)


class PromptAndFormulaReachTest(unittest.TestCase):
    def test_maintainer_prompt_wires_native_skills_and_adr0007_reach(self):
        text = (CITY / "agents" / "maintainer" / "prompt.template.md").read_text(encoding="utf-8")
        self.assertIn("ADR-0007", text)
        self.assertIn("ssh mother", text)
        self.assertIn("ssh paphos", text)
        self.assertIn("marble-self-expand", text)
        self.assertIn("marble-gascity-native", text)
        self.assertIn("bd list --status open --label marble-self --json", text)
        self.assertIn("bd create --type task --label marble-self", text)
        self.assertNotIn("cannot reach mother except read-only", text.lower())

    def test_maintenance_pass_classify_wires_skills_and_drops_readonly_ban(self):
        text = (CITY / "formulas" / "maintenance-pass.toml").read_text(encoding="utf-8")
        self.assertIn("ADR-0007", text)
        self.assertIn("marble-self-expand", text)
        self.assertIn("marble-gascity-native", text)
        self.assertIn("bd create --type task --label marble-self", text)
        self.assertNotIn("read-only, so plan no change on mother", text)


class MotherComposeRenderingTest(unittest.TestCase):
    def test_lines_include_compose_stacks_and_drop_read_only_header(self):
        report = {
            "reached": True,
            "containers": {"total": 2, "not_running": [], "unhealthy": []},
            "compose": [
                {
                    "name": "docker",
                    "status": "running(12)",
                    "config_files": "/var/services/homes/taohansen/docker/docker-compose.yml",
                }
            ],
            "journal": {"entries": 0},
            "refused": [],
        }
        rendered = "\n".join(mother.lines(report))
        self.assertIn("mother:", rendered)
        self.assertNotIn("read only", rendered)
        self.assertIn("- Compose: docker (running(12), /var/services/homes/taohansen/docker/docker-compose.yml).", rendered)


if __name__ == "__main__":
    unittest.main()
