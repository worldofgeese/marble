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
# The directory that holds marble/: file names below are relative to it.
REPO = CITY.parents[1]

RULE = "ADR-0003 line 1: prompts carry repo content only"

# AGENTS.md and the docs are prompt text too; they live in the state repo and
# marble/city/state_checks/test_prompt_privacy.py checks them.
PROMPT_FILES = (
    "marble/city/agents/maintainer/prompt.template.md",
    "marble/city/formulas/maintenance-pass.toml",
)

# A construct that resolves a secret value into text, not a bare path. One
# alternative per tuple item, joined with "|": a missing "|" once glued the last
# two into one alternative that matched nothing (ticket home-manager-832c.10.19),
# and a missing comma would do the same, so ResolvesSecretTest has a line that
# each alternative alone must catch.
RESOLVES_SECRET = re.compile("|".join((
    r"--showsecret",
    r"\bgopass\s+show\b",
    r"\bpass\s+show\b",
    r"\b(?:cat|head|tail|less|more|base64|xxd|od|strings|sed|grep|jq|awk|diff|cut|tr)\b"
    r"[^\n]*?/run/secrets/",
    r"\$\(\s*(?:cat\s+)?<\s*/run/secrets/",
    r"\$\(\s*cat\s+[^\n]*?/run/secrets/",
    r"\{file:[^}\n]*/run/secrets/",
    r"\{\{[^}\n]*/run/secrets/",
    r"<\(\s*/run/secrets/",
    r"<\s*/run/secrets/",
    r"\bopen\(\s*[\"']/run/secrets/",
    r"\bPath\(\s*[\"']/run/secrets/[^\n]*?\.read_(?:text|bytes)\(",
)))


def prompt_files():
    """Every file in the city whose text can reach a model as a prompt."""
    files = list(CITY.glob("agents/*/prompt.template.md"))
    files += list(CITY.glob("agents/*/agent.toml"))
    files += list(CITY.glob("formulas/*.toml"))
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


class ResolvesSecretTest(unittest.TestCase):
    """One fixture line per construct, so a broken alternation fails here.

    The check reads static prompt files only. Tool output that enters a prompt
    at run time is covered by the agents' behaviour and the journal signal, not
    by this test (ADR-0003, ruling line 1)."""

    RESOLVING = (
        "podman secret inspect --showsecret k",
        "gopass show -o dev/token",
        "pass show dev/token",
        "cat /run/secrets/k",
        "base64 -d /run/secrets/k",
        "sed -n p /run/secrets/k",
        "grep . /run/secrets/k",
        "jq . /run/secrets/k",
        "awk 1 /run/secrets/k",
        "diff <(/run/secrets/a) b",
        "cmd <(/run/secrets/k)",
        "cmd < /run/secrets/k",
        "python3 - < /run/secrets/a",
        "TOKEN=$(< /run/secrets/k)",
        "TOKEN=$(cat /run/secrets/k)",
        "apiKey: {file:/run/secrets/k}",
        "{{ /run/secrets/k }}",
        "python3 -c \"print(open('/run/secrets/a').read())\"",
        "Path('/run/secrets/a').read_text()",
    )
    NAMING = (
        "Secrets are mounted at /run/secrets/<name>.",
        "Secret=omniroute_key,type=mount,target=/run/secrets/omniroute_key",
        "ls /run/secrets/",
        "podman secret ls",
        "test -s /run/secrets/k && echo present",
    )

    def test_every_construct_is_reported(self):
        for line in self.RESOLVING:
            with self.subTest(line=line):
                self.assertIsNotNone(RESOLVES_SECRET.search(line), line)

    def test_naming_a_secret_is_not_resolving_it(self):
        for line in self.NAMING:
            with self.subTest(line=line):
                self.assertIsNone(RESOLVES_SECRET.search(line), line)


if __name__ == "__main__":
    unittest.main()
