#!/usr/bin/env python3
"""AGENTS.md and the docs never resolve a secret into prompt text (ADR-0003).

A state check (ADR-0015 step 4): the maintainer is told to search AGENTS.md
and the docs, so they are prompt text too. The rule and its pattern live in
marble/city/tests/test_prompt_privacy.py; this check runs them on the state
repo's docs. It returns to marble/city/tests when the docs move (step 6).
"""
import importlib.util
import unittest

from state_checkout import CITY, STATE

spec = importlib.util.spec_from_file_location("city_test_prompt_privacy", CITY / "tests" / "test_prompt_privacy.py")
city = importlib.util.module_from_spec(spec)
spec.loader.exec_module(city)


def doc_files():
    """The state repo's files the maintainer reads as a manual."""
    files = [STATE / "AGENTS.md", STATE / "docs" / "ARCHITECTURE.md"]
    files += list((STATE / "docs" / "runbooks").glob("*.md"))
    return sorted(path for path in files if path.is_file())


class DocsPrivacyTest(unittest.TestCase):
    def test_docs_never_resolve_a_secret(self):
        paths = doc_files()
        self.assertIn(STATE / "AGENTS.md", paths, "AGENTS.md moved; this check now sees nothing")
        failures = []
        for path in paths:
            for number, text in city.offending_lines(path):
                failures.append(f"{path.relative_to(STATE)}:{number}: {text!r} ({city.RULE})")
        self.assertEqual([], failures, "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
