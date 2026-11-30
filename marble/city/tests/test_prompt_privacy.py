#!/usr/bin/env python3
"""A prompt carries repository content and never a secret value (ADR-0003).

Tao's ruling of 2026-11-30 lets prompt-logging and prompt-training providers
receive repository content. That is safe only because of line 1 the ruling
states: a model prompt may carry repository content and nothing else. No secret
value, Podman secret, Forgejo/npm/API token, SSH key or host credential may ever
be resolved into prompt text.

This check is deliberately narrow. It does not search the whole tree: files such
as `marble/city/opencode.json` and `marble/city/assets/steps/pick-model.py`
legitimately name `/run/secrets/<name>` to mount or read a credential for
themselves, and that is not prompt text. It reads only the files that become a
prompt -- the maintainer's `prompt.template.md`, the agent `nudge` and start
command, the formula step descriptions, and `AGENTS.md`, the manual the
maintainer is told to search -- and looks for a construct that turns a secret
into text, not for the path alone. `AGENTS.md` legitimately says where secrets
live; naming a path is not resolving a value.
"""
import re
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
REPO = CITY.parents[1]

RULE = "ADR-0003 line 1: prompts carry repo content only"

PROMPT_FILES = (
    "AGENTS.md",
    "marble/city/agents/maintainer/prompt.template.md",
    "marble/city/formulas/maintenance-pass.toml",
)

# A construct that resolves a secret value into text, not a bare path.
RESOLVES_SECRET = re.compile(
    r"--showsecret"
    r"|\bgopass\s+show\b"
    r"|\bpass\s+show\b"
    r"|\b(?:cat|head|tail|less|more|base64|xxd|od|strings)\b[^\n]*?/run/secrets/"
    r"|\$\(\s*(?:cat\s+)?<\s*/run/secrets/"
    r"|\$\(\s*cat\s+[^\n]*?/run/secrets/"
    r"|\{file:[^}\n]*/run/secrets/"
    r"|\{\{[^}\n]*/run/secrets/"
    r"|<\(\s*/run/secrets/"
    r"<\s*/run/secrets/"
)


def prompt_files():
    """Every checked-in file whose text can reach a model as a prompt."""
    files = list(CITY.glob("agents/*/prompt.template.md"))
    files += list(CITY.glob("agents/*/agent.toml"))
    files += list(CITY.glob("formulas/*.toml"))
    files.append(REPO / "AGENTS.md")
    return sorted(path for path in files if path.is_file())


def offending_lines(path):
    """(line number, matched text) for each secret-resolving construct."""
    found = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if path.suffix == ".toml" and line.lstrip().startswith("#"):
            continue  # a comment is not prompt text
        match = RESOLVES_SECRET.search(line)
        if match:
            found.append((number, match.group(0)))
    return found


class PromptPrivacyTest(unittest.TestCase):
    def test_prompt_files_never_resolve_a_secret(self):
        paths = prompt_files()
        covered = {path.relative_to(REPO).as_posix() for path in paths}
        missing = sorted(set(PROMPT_FILES) - covered)
        self.assertEqual([], missing, "the prompt files moved; this check now sees nothing")

        failures = []
        for path in paths:
            for number, text in offending_lines(path):
                failures.append(
                    f"{path.relative_to(REPO)}:{number}: {text!r} ({RULE})")
        self.assertEqual([], failures, "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
