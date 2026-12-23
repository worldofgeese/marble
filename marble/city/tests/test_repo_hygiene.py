#!/usr/bin/env python3
"""Ignored build output is never another agent's claim (Forgejo #249, part 1).

Pass ma-mhcc reported that it left
`marble/city/assets/steps/__pycache__/survey.cpython-314.pyc` alone as a claim
of another agent. No agent worked on it: the file was untracked build output
and `.gitignore` held no rule for it. The rule is committed now, and the claim
readers drop any path git calls ignored, so neither a missing nor a stray
ignore rule can turn a cache file into a claim.

The ignore test runs in a clone of this repository, so it proves the rule is
committed and not only present in the working tree. In a copy without git
history (a `git archive` extract) there is nothing to clone, so it is skipped.
"""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
REPO = CITY.parents[1]
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

# A unique module name: other tests load _common.py into the same interpreter.
spec = importlib.util.spec_from_file_location("common_hygiene", STEPS / "_common.py")
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)
spec = importlib.util.spec_from_file_location("context_hygiene", STEPS / "context.py")
context = importlib.util.module_from_spec(spec)
spec.loader.exec_module(context)

STRAY = "marble/city/assets/steps/__pycache__/survey.cpython-314.pyc"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, timeout=120)


class IgnoreRuleTest(unittest.TestCase):
    @unittest.skipUnless((REPO / ".git").exists(), "not a git checkout (git archive extract)")
    def test_stray_bytecode_is_ignored_and_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "openclaw-config"
            made = subprocess.run(["git", "clone", "-q", str(REPO), str(clone)],
                                  capture_output=True, text=True, timeout=300)
            self.assertEqual(made.returncode, 0, made.stderr)
            stray = clone / STRAY
            stray.parent.mkdir(parents=True)
            stray.write_text("")
            status = git(clone, "status", "--porcelain", "--untracked-files=all")
            self.assertEqual(status.stdout.strip(), "", "the cache file shows in git status")
            ignored = git(clone, "check-ignore", "-v", STRAY)
            self.assertEqual(ignored.returncode, 0, "no ignore rule names the cache file")
            self.assertIn("__pycache__/", ignored.stdout)


class ClaimTest(unittest.TestCase):
    def test_ignored_entries_are_not_claims(self):
        status = ["!! marble/city/assets/steps/__pycache__/",
                  "?? marble/city/assets/steps/__pycache__/x.cpython-314.pyc",
                  " M marble/city/city.toml",
                  "?? notes.md"]
        self.assertEqual(common.claims(status, ["AGENTS.md"]),
                         ["AGENTS.md", "marble/city/city.toml", "notes.md"])

    def test_uncommitted_and_ahead_files_stay_claims(self):
        status = ["?? new-step.py", " M deleted-or-renamed -> moved.toml"]
        self.assertEqual(common.claims(status, ["ahead.md"]),
                         ["ahead.md", "moved.toml", "new-step.py"])

    def test_a_quoted_path_is_unquoted(self):
        status = ['?? "caf\\303\\251.txt"', '?? "a\\"b.txt"', '?? "plain name.txt"',
                  'R  "old name.txt" -> "new name.txt"']
        self.assertEqual(common.claims(status),
                         ['a"b.txt', "café.txt", "new name.txt", "plain name.txt"])

    def test_context_gathers_the_ignored_entries_it_drops(self):
        self.assertIn("--ignored=matching", context.GATHER)


if __name__ == "__main__":
    unittest.main(verbosity=2)
