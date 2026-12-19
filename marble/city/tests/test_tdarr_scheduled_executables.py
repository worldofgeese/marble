import os
from pathlib import Path
import shlex
import tomllib
import unittest

CITY = Path(__file__).resolve().parents[1]


class ScheduledExecutableTests(unittest.TestCase):
    def test_tdarr_exec_orders_can_run_their_scripts(self):
        orders = list((CITY / "orders").glob("tdarr-*.toml"))
        self.assertTrue(orders)
        for order in orders:
            with self.subTest(order=order.name):
                config = tomllib.loads(order.read_text())["order"]
                command = shlex.split(config.get("exec", ""))
                if command and command[0].startswith("assets/"):
                    script = CITY / command[0]
                    self.assertTrue(script.is_file())
                    self.assertTrue(script.stat().st_mode & 0o111, str(script))
                    self.assertTrue(os.access(script, os.X_OK), str(script))


if __name__ == "__main__":
    unittest.main()
