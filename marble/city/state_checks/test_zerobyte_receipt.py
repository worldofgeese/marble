#!/usr/bin/env python3
"""The receipt's artifact set names what the host dump writes (ADR-0015 step 4).

A state check: zerobyte.py's databases against host/db-backup.py in the state
repo. Moved from marble/city/tests/test_zerobyte_receipt.py (ArtifactSetTest).
"""
import importlib.util
import sys
import unittest

from state_checkout import CITY, STATE

ASSETS = CITY / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("zerobyte_receipt_state", ASSETS / "zerobyte.py")
zerobyte = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zerobyte)

spec = importlib.util.spec_from_file_location("db_backup_receipt", STATE / "host" / "db-backup.py")
db_backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(db_backup)


class ArtifactSetTest(unittest.TestCase):
    def test_the_host_dump_writes_every_live_database(self):
        self.assertEqual(set(zerobyte.DATABASES), set(db_backup.PGSQL) | set(db_backup.REDIS)
                         | set(db_backup.SQLITE))


if __name__ == "__main__":
    unittest.main()
