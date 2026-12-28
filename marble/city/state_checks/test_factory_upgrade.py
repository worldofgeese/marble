#!/usr/bin/env python3
"""The factory rehearsal and image match the real marble quadlet (ADR-0015 step 4).

A state check: factory-upgrade.py's rehearsal and marble/Containerfile against
the bundle. Moved from marble/city/tests/test_factory_upgrade.py.
"""
import importlib.util
import re
import sys
import unittest

from state_checkout import CITY, MARBLE, STATE

STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("factory_upgrade_state", STEPS / "factory-upgrade.py")
factory_upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(factory_upgrade)

REHEARSE = factory_upgrade.REHEARSE


class QuadletMatch(unittest.TestCase):
    def test_rehearsal_mounts_the_same_forgejo_secret_as_the_quadlet(self):
        # The quadlet mounts marble_forgejo_admin_token at marble_forgejo_token;
        # the old marble_forgejo_token secret is revoked and removed (bead
        # home-manager-832c.12.25.1), so naming it would fail podman run.
        quadlets = (STATE / "openclaw.quadlets").read_text()
        self.assertIn("Secret=marble_forgejo_admin_token,type=mount,target=marble_forgejo_token,",
                      quadlets)
        start = REHEARSE.split("start() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("--secret marble_forgejo_admin_token,target=marble_forgejo_token,", start)
        self.assertNotRegex(start, r"--secret marble_forgejo_token,")

    def test_the_quadlet_uses_the_image_entrypoint_after_the_split(self):
        # ADR-0015: the state checkout no longer carries the image sources.
        containerfile = (MARBLE / "Containerfile").read_text()
        entrypoint = re.search(r'^ENTRYPOINT \["([^"]+)"\]', containerfile, re.M).group(1)
        quadlets = (STATE / "openclaw.quadlets").read_text()
        self.assertEqual(entrypoint, "/usr/local/bin/marble-entrypoint")
        self.assertIn(f"COPY entrypoint.sh {entrypoint}\n", containerfile)
        self.assertNotIn(":" + entrypoint + ":", quadlets)
        self.assertIn("Environment=MARBLE_SRC_SLUG=kypris/marble", quadlets)


if __name__ == "__main__":
    unittest.main()
