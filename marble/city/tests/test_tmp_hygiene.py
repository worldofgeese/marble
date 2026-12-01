#!/usr/bin/env python3
"""The suite leaves nothing in /tmp (ticket home-manager-832c.11.28.3.1).

Each gate run on loving-kypris left ~45 tmpXXXXXXXX dirs: tests made them with
tempfile.mkdtemp() and never removed them, and /tmp is a tmpfs. A directory a
test makes with mkdtemp() is removed by an addCleanup on the very next line, so
a failing assertion still cleans up. TemporaryDirectory cleans up by itself.
"""
import re
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
MKDTEMP = re.compile(r"\btempfile\.mkdtemp\(")


def unremoved(text):
    """Line numbers of mkdtemp() calls without an addCleanup on the next line."""
    lines = text.splitlines()
    return [i + 1 for i, line in enumerate(lines)
            if MKDTEMP.search(line) and not line.lstrip().startswith("#")
            and not (i + 1 < len(lines) and "addCleanup(shutil.rmtree" in lines[i + 1])]


class MkdtempTest(unittest.TestCase):
    def test_every_mkdtemp_in_the_suite_is_removed(self):
        found = {path.name: unremoved(path.read_text())
                 for path in sorted(TESTS.glob("test_*.py")) if path != Path(__file__).resolve()}
        self.assertEqual({name: lines for name, lines in found.items() if lines}, {})

    def test_the_check_catches_a_bare_mkdtemp(self):
        self.assertEqual(unremoved("        root = Path(tempfile.mkdtemp())\n        x = 1\n"), [1])
        self.assertEqual(unremoved(
            "        root = Path(tempfile.mkdtemp())\n"
            "        self.addCleanup(shutil.rmtree, root, ignore_errors=True)\n"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
