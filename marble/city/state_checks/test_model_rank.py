"""The omniroute-admin@ unit mounts what the ranking applier reads (ADR-0015 step 4).

A state check: Marble's model-rank applier against the real systemd user unit.
Moved from marble/city/tests/test_model_rank.py (class Wiring).
"""
import unittest

from state_checkout import STATE


class Wiring(unittest.TestCase):
    def test_the_admin_unit_mounts_the_password_the_applier_needs(self):
        # Bead home-manager-832c.10.23: the applier runs in omniroute-admin@,
        # which Marble starts herself, so re-ranking needs no human and the pass
        # container holds no admin credential.
        unit = (STATE / "systemd" / "user" / "omniroute-admin@.service").read_text()
        self.assertIn("--secret omniroute_initial_password,type=mount,uid=1000,gid=1000,"
                      "mode=0400", unit)
        self.assertIn("omniroute_admin.py serve %i", unit)
        self.assertIn("Type=oneshot", unit)


if __name__ == "__main__":
    unittest.main()
