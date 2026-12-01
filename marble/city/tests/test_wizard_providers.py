#!/usr/bin/env python3
"""The free-provider wizard asks for permission it can actually use.

Bead home-manager-48is. The Cloudflare stage (omniroute/wizard-free-providers.sh,
added by ad3306b) asked the owner for **Workers AI: Read**. Read lists models
but cannot run inference: every `ai/run` call answers `401 code 10000`. The
group that works is **Workers AI Write** (`bacc64e0f6c34fc0883a1223f938a104`);
there is no Workers AI "Run" group, and "AI Gateway Run" is a different product.

The same stage validated with `/user/tokens/verify`, which answers 401
"Invalid API Token" for every ACCOUNT-OWNED token because it accepts user
tokens only. A token that worked was therefore reported as invalid, which is
what misled the f214830 run. Validation is now a one-token `ai/run` call and
the status code is all that is reported.

These checks keep both regressions out: asking for Read again, and trusting
`/user/tokens/verify` again. They also hold the stage list: SambaNova was
deleted on purpose (the key was valid but every chat model answered 402
`PAYMENT_METHOD_REQUIRED` with `balance_units: 0`, and ADR-0003 forbids paid
inference), so the declared stage count must match the stages written.
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
WIZARD = REPO / "omniroute" / "wizard-free-providers.sh"
README = REPO / "omniroute" / "README.md"
BASH = shutil.which("bash") or "/bin/bash"

WRITE_GROUP_ID = "bacc64e0f6c34fc0883a1223f938a104"
PROBE_PATH = "ai/run/@cf/meta/llama-3.2-3b-instruct"
PROBE_BODY = '{"prompt":"Say OK","max_tokens":4}'

# Every declared stage, in order, after SambaNova and GitHub Models were removed.
STAGES = [
    "Preflight: reach $KYPRIS",
    "Groq: verify the key already stored",
    "Google AI Studio: Gemini API key",
    "Cloudflare Workers AI: account id + token",
    "Cohere: trial API key",
    "Kilo (optional)",
    "Finish",
]


def wizard_text():
    return WIZARD.read_text()


def source_helpers(script):
    """Load the wizard's functions without running run_wizard.

    The file ends with `run_wizard "$@"; exit`, so it cannot be sourced whole.
    Everything above the `run_wizard() {` line is library and helpers, and the
    last helper is closed, so cutting there leaves a file bash can load.
    """
    lines = script.splitlines()
    cut = next(i for i, line in enumerate(lines) if line.startswith("run_wizard() {"))
    return "\n".join(lines[:cut] + [""])


class CloudflareStage(unittest.TestCase):
    def setUp(self):
        self.text = wizard_text()

    def test_asks_for_workers_ai_write(self):
        self.assertIn("Workers AI Write", self.text)
        self.assertIn(WRITE_GROUP_ID, self.text)

    def test_never_asks_for_workers_ai_read(self):
        # Instructions the owner follows must name Write and nothing else.
        # Prose explaining why Read is wrong is allowed elsewhere in the file.
        for line in self.text.splitlines():
            if re.match(r'\s*(step|say) "', line) and "Workers AI" in line:
                self.assertNotIn("Read", line, line)

    def test_validates_with_a_one_token_run(self):
        self.assertIn(PROBE_PATH, self.text)
        self.assertIn(PROBE_BODY, self.text)

    def test_never_validates_with_user_tokens_verify(self):
        # The comment beside the probe explains why the endpoint is not used;
        # what must never come back is a request to it.
        for line in self.text.splitlines():
            if "user/tokens/verify" in line:
                self.assertNotIn("probe ", line)
                self.assertNotIn("https://", line)

    def test_permission_group_fallback_is_the_published_write_id(self):
        self.assertIn('WORKERS_AI_WRITE_GROUP="' + WRITE_GROUP_ID + '"', self.text)


class GroupSelection(unittest.TestCase):
    """cf_write_group_id picks Write, never the Read group."""

    def select(self, groups):
        lib = source_helpers(wizard_text())
        script = lib + '\nprintf "%s" "$JSON" | cf_write_group_id\n'
        result = subprocess.run([BASH, "-c", script], input="",
                                capture_output=True, text=True, timeout=60,
                                env={**os.environ, "JSON": json.dumps(groups)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_prefers_write_over_read_even_when_read_is_listed_first(self):
        groups = [
            {"id": "read-id", "name": "Workers AI Read"},
            {"id": WRITE_GROUP_ID, "name": "Workers AI Write"},
        ]
        self.assertEqual(self.select(groups), WRITE_GROUP_ID)

    def test_only_write_is_selected(self):
        self.assertEqual(self.select([{"id": "read-id", "name": "Workers AI Read"}]), "")


class SambaNovaRemoved(unittest.TestCase):
    def test_wizard_has_no_sambanova_stage(self):
        self.assertNotIn("sambanova", wizard_text().lower())

    def test_readme_has_no_sambanova_secret(self):
        self.assertNotIn("omniroute_sambanova_key", README.read_text())


class GitHubModelsRemoved(unittest.TestCase):
    # GitHub Models was retired upstream on 2026-07-30 (bead home-manager-832c.10.14).
    def test_wizard_has_no_github_models_stage(self):
        text = wizard_text()
        self.assertNotIn("models.github.ai", text)
        self.assertNotIn("omniroute_github_models_key", text)

    def test_readme_has_no_github_models_secret(self):
        self.assertNotIn("omniroute_github_models_key", README.read_text())


class StageList(unittest.TestCase):
    def test_declared_total_matches_the_stages_written(self):
        text = wizard_text()
        declared = int(re.findall(r"^TOTAL_STAGES=(\d+)$", text, re.M)[-1])
        written = re.findall(r'^stage "([^"]+)"', text, re.M)
        self.assertEqual(written, STAGES)
        self.assertEqual(declared, len(written))

    def test_stage_headings_are_numbered_in_order(self):
        numbers = [int(n) for n in re.findall(r"^# ── Stage (\d+) ·", wizard_text(), re.M)]
        self.assertEqual(numbers, list(range(1, len(STAGES) + 1)))


class CloudflareDocs(unittest.TestCase):
    def test_readme_names_write(self):
        text = README.read_text()
        self.assertIn("Workers AI: Write", text)
        self.assertNotIn("Workers AI: Read**", text)
        self.assertNotIn("Workers AI: Read,", text)

    def test_readme_records_the_probe(self):
        self.assertIn(PROBE_PATH, README.read_text())


if __name__ == "__main__":
    unittest.main()
