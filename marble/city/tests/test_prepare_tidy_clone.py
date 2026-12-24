"""prepare.tidy_clone keeps the shared clone clean and current (stray edits
from model sessions blocked its fast-forward on 2026-12-21 and 2026-12-22)."""
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
spec = importlib.util.spec_from_file_location("prepare_tidy", STEPS / "prepare.py")
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


def sh(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class TidyCloneTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.origin, self.clone = tmp / "origin", tmp / "clone"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.origin)], check=True)
        for r in (self.origin,):
            sh(r, "config", "user.email", "t@example.org"); sh(r, "config", "user.name", "t")
        (self.origin / "a.py").write_text("one\n")
        sh(self.origin, "add", "a.py"); sh(self.origin, "commit", "-qm", "one")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        sh(self.clone, "config", "user.email", "t@example.org"); sh(self.clone, "config", "user.name", "t")
        (self.origin / "a.py").write_text("two\n")
        sh(self.origin, "commit", "-qam", "two")
        sh(self.clone, "fetch", "-q", "origin")

    def test_a_clean_lagging_clone_fast_forwards(self):
        note = prepare.tidy_clone(str(self.clone), "gcg-1")
        self.assertIn("fast-forwarded", note)
        self.assertEqual((self.clone / "a.py").read_text(), "two\n")

    def test_stray_staged_edits_are_stashed_not_lost(self):
        (self.clone / "a.py").write_text("two\n")
        sh(self.clone, "add", "a.py")
        (self.clone / "untracked.txt").write_text("keep\n")
        note = prepare.tidy_clone(str(self.clone), "gcg-2")
        self.assertIn("stashed", note)
        self.assertIn("fast-forwarded", note)
        self.assertIn("marble prepare gcg-2", sh(self.clone, "stash", "list"))
        self.assertEqual(sh(self.clone, "rev-parse", "HEAD"), sh(self.origin, "rev-parse", "HEAD"))
        self.assertTrue((self.clone / "untracked.txt").exists())

    def test_a_clean_current_clone_is_left_alone(self):
        sh(self.clone, "merge", "-q", "--ff-only", "origin/main")
        self.assertEqual(prepare.tidy_clone(str(self.clone), "gcg-3"), "")
        self.assertEqual(sh(self.clone, "stash", "list"), "")

    def test_diverged_clone_with_stray_marble_change_is_reset_and_ref_kept(self):
        # advance origin so clone is behind
        (self.origin / "a.py").write_text("three\n")
        sh(self.origin, "commit", "-qam", "three")
        sh(self.clone, "fetch", "-q", "origin")
        # make a stray local commit on the clone that carries a Marble-Change trailer
        (self.clone / "stray.txt").write_text("stray\n")
        sh(self.clone, "add", "stray.txt")
        subprocess.run(["git", "-C", str(self.clone), "commit", "-qm", "stray change",
                        "-m", "Marble-Change: gcg-618486/c3"], check=True)
        stray_head = sh(self.clone, "rev-parse", "HEAD")
        note = prepare.tidy_clone(str(self.clone), "gcg-633248")
        self.assertIn("saved stray Marble-Change commit(s)", note)
        self.assertIn("reset main to origin/main", note)
        self.assertEqual(sh(self.clone, "rev-parse", "HEAD"), sh(self.origin, "rev-parse", "HEAD"))
        self.assertEqual(sh(self.clone, "rev-parse", "refs/marble/stray/gcg-633248"), stray_head)
        self.assertNotIn("stray.txt", sh(self.clone, "ls-files"))


if __name__ == "__main__":
    unittest.main()
