"""Tao's standing rule (2026-12-19, #1101, #1113): the factory always runs the
latest Decapod release. The image pins it like its other tools, so the
post-update pass's factory-build step raises the pin to each new release."""
import re
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
CONTAINERFILE = CITY.parent / "Containerfile"
# The pattern factory-build.py bumps() and freshness.py read the pins with.
RELEASE = re.compile(r'https://github\.com/([\w.-]+/[\w.-]+)/releases/download/v\$\{(\w+)_VERSION\}/([^"\s]+)"')


class DecapodPin(unittest.TestCase):
    def setUp(self):
        self.text = CONTAINERFILE.read_text()

    def test_decapod_is_pinned_where_factory_build_raises_it(self):
        self.assertRegex(self.text, r"(?m)^ARG DECAPOD_VERSION=\d+\.\d+\.\d+$")
        self.assertRegex(self.text, r"(?m)^ARG DECAPOD_SHA256=[0-9a-f]{64}$")
        found = {var: repo for repo, var, _asset in RELEASE.findall(self.text)}
        self.assertEqual(found.get("DECAPOD"), "DecapodLabs/decapod")

    def test_nothing_holds_decapod_back(self):
        self.assertNotRegex(self.text, r"(?mi)^# marble-hold: decapod\b")

    def test_the_build_installs_and_runs_it(self):
        self.assertIn(" decapod agent-browser /usr/local/bin/", self.text)
        self.assertIn("decapod system version;", self.text)
        self.assertRegex(self.text, r"apt-get install[^&]*\bxz-utils\b")


if __name__ == "__main__":
    unittest.main()
