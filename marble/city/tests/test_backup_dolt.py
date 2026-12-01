"""assets/backup-dolt.sh: the host timer's Dolt backup fails unless every scope
synced (bead home-manager-832c.11.15).

A stub `gc` on PATH answers `gc order run mol-dog-backup`; MARBLE_CITY points the
script at a temporary city. Nothing runs an order.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "backup-dolt.sh"


class BackupDolt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.city = self.dir / "city"
        self.city.mkdir()

    def run_script(self, output, code=0):
        (self.dir / "out").write_text(output)
        gc = self.bin / "gc"
        gc.write_text("#!/usr/bin/env bash\n"
                      f'printf "%s %s\\n" "$PWD" "$*" > "{self.dir}/called"\n'
                      f'cat "{self.dir}/out"\nexit {code}\n')
        gc.chmod(0o755)
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", MARBLE_CITY=str(self.city))
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True,
                              timeout=30)

    def test_every_scope_synced_passes(self):
        proc = self.run_script("hq: ok\noc: ok\nmol-dog-backup: synced: 2/2 scopes\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("synced: 2/2", proc.stdout)
        cwd, args = (self.dir / "called").read_text().split(" ", 1)
        self.assertEqual(cwd, str(self.city))
        self.assertEqual(args.strip(), "order run mol-dog-backup")

    def test_one_scope_missing_fails(self):
        proc = self.run_script("synced: 1/2 scopes\n")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not every scope synced (1/2)", proc.stderr)

    def test_the_last_summary_counts(self):
        proc = self.run_script("synced: 2/2\nretry\nsynced: 1/2\n")
        self.assertEqual(proc.returncode, 1)

    def test_fewer_than_two_scopes_fails(self):
        proc = self.run_script("synced: 1/1\n")
        self.assertEqual(proc.returncode, 1)

    def test_no_summary_fails(self):
        proc = self.run_script("done\n")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no summary", proc.stderr)

    def test_a_failing_order_fails_with_its_output(self):
        proc = self.run_script("dolt: store locked\n", code=3)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("store locked", proc.stderr)


if __name__ == "__main__":
    unittest.main()
