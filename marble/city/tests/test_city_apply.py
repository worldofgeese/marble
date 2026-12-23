#!/usr/bin/env python3
"""Behaviour of marble/city-apply.sh against real checkouts.

The 2026-11-28 incident: the live city ran an old factory-upgrade.py because
city-apply.sh changed into the shared factory clone, which lagged main. These
tests make a stale clone and a newer worktree, then prove the applied files are
the worktree's and that `--check` sees drift (ticket home-manager-832c.5.3).

Only git, install, cmp and stat are real; `gc` is a stub on PATH.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "city-apply.sh"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Rehearsal", "GIT_AUTHOR_EMAIL": "rehearsal@example.invalid",
    "GIT_COMMITTER_NAME": "Rehearsal", "GIT_COMMITTER_EMAIL": "rehearsal@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV})
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stderr}")
    return proc.stdout.strip()


def write(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mode is not None:
        path.chmod(mode)


class Rehearsal:
    """An origin, a stale clone, and a newer worktree of the same history."""

    def __init__(self, root):
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir(parents=True)
        gc = self.bin / "gc"
        gc.write_text("#!/bin/sh\nexit 0\n")
        gc.chmod(0o755)

        origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True,
                       env={**os.environ, **GIT_ENV})
        self.work = root / "work"
        subprocess.run(["git", "clone", "-q", str(origin), str(self.work)], check=True,
                       env={**os.environ, **GIT_ENV}, capture_output=True, text=True)
        self.city_file = self.work / "marble/city/city.toml"
        self.step_file = self.work / "marble/city/assets/steps/thing.py"
        write(self.city_file, "version = 1\n")
        write(self.step_file, "OLD = True\n")
        write(self.work / "marble/city-apply.sh", SCRIPT.read_text(), mode=0o755)
        self.commit(self.work, "v1")
        git(self.work, "push", "-q", "origin", "HEAD:main")

        self.stale = self.clone("stale")
        self.newer = self.clone("newer")
        write(self.newer / "marble/city/assets/steps/thing.py", "NEW = True\n")
        write(self.newer / "marble/city/orders/new.toml", "kind = 'order'\n")
        self.commit(self.newer, "v2")

    def clone(self, name):
        path = self.root / name
        subprocess.run(["git", "clone", "-q", "-b", "main", str(self.root / "origin.git"), str(path)],
                       check=True, env={**os.environ, **GIT_ENV})
        return path

    def commit(self, repo, message):
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", message)

    def run(self, script_repo, city, *args, src=None, sha=None):
        env = {k: v for k, v in os.environ.items() if k not in ("MARBLE_SRC", "MARBLE_SRC_SHA")}
        env.update(MARBLE_CITY=str(city), PATH=f"{self.bin}:{env['PATH']}")
        if src is not None:
            env["MARBLE_SRC"] = str(src)
        if sha is not None:
            env["MARBLE_SRC_SHA"] = sha
        return subprocess.run(["bash", str(script_repo / "marble/city-apply.sh"), *args],
                              cwd=str(self.root), env=env, capture_output=True, text=True)


class CityApplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.r = Rehearsal(self.root)
        self.city = self.root / "city"

    def test_stale_clone_applies_the_newer_worktree(self):
        # Run the stale clone's own script, the way deploy used to: only the
        # explicit source makes it apply the pushed commit.
        out = self.r.run(self.r.stale, self.city, src=self.r.newer,
                         sha=git(self.r.newer, "rev-parse", "HEAD"))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((self.city / "assets/steps/thing.py").read_text(), "NEW = True\n")
        self.assertTrue((self.city / "orders/new.toml").exists())
        self.assertEqual((self.city / "city.toml").read_text(), "version = 1\n")

        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("no drift", check.stdout)

    def test_an_apply_whose_reload_failed_is_applied_again(self):
        """A failed gc reload once left the files in place and the manifest
        written, so the next apply saw no drift and never reloaded."""
        gc = self.r.bin / "gc"
        gc.write_text("#!/bin/sh\nexit 1\n")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertNotEqual(out.returncode, 0)
        self.assertTrue((self.city / ".marble-applied.applying").exists())
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 1)
        self.assertIn("PARTIAL", check.stdout)
        gc.write_text("#!/bin/sh\necho reloaded\nexit 0\n")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("reloaded", out.stdout)
        self.assertFalse((self.city / ".marble-applied.applying").exists())
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertIn("no drift", check.stdout)
    def test_a_manifest_path_outside_the_city_is_never_removed(self):
        outside = self.root / "outside.txt"
        outside.write_text("keep\n")
        self.r.run(self.r.stale, self.city, src=self.r.newer)
        manifest = self.city / ".marble-applied"
        manifest.write_text(manifest.read_text() + "../outside.txt\n" + str(outside) + "\n")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(outside.exists())
    def test_the_manifest_records_the_source_commit(self):
        head = git(self.r.newer, "rev-parse", "HEAD")
        self.r.run(self.r.stale, self.city, src=self.r.newer, sha=head)
        first = (self.city / ".marble-applied").read_text().splitlines()[0]
        self.assertEqual(first, f"# source {head}")

    def test_drift_after_the_apply_fails_the_check_loudly(self):
        self.r.run(self.r.stale, self.city, src=self.r.newer)
        write(self.city / "assets/steps/thing.py", "HAND EDIT\n")
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 1)
        self.assertIn("DRIFT    assets/steps/thing.py", check.stdout)
        self.assertNotIn("no drift", check.stdout)

    def test_an_untracked_file_left_in_the_city_is_drift(self):
        self.r.run(self.r.stale, self.city, src=self.r.newer)
        (self.city / "orders/new.toml").unlink()
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 1)
        self.assertIn("DRIFT    orders/new.toml", check.stdout)

    def test_a_second_apply_reports_nothing_to_apply(self):
        self.r.run(self.r.stale, self.city, src=self.r.newer)
        again = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("nothing to apply", again.stdout)

    def test_the_source_defaults_to_the_script_checkout(self):
        out = self.r.run(self.r.newer, self.city)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((self.city / "assets/steps/thing.py").read_text(), "NEW = True\n")

    def test_a_source_at_another_commit_is_refused_with_both_shas(self):
        newer = git(self.r.newer, "rev-parse", "HEAD")
        stale = git(self.r.stale, "rev-parse", "HEAD")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer, sha=stale)
        self.assertEqual(out.returncode, 3)
        self.assertIn(f"is at {newer}", out.stderr)
        self.assertIn(f"not the pushed commit {stale}", out.stderr)
        self.assertFalse((self.city / "assets/steps/thing.py").exists())

    def test_a_source_that_is_not_a_git_checkout_is_refused(self):
        not_git = self.root / "not-git"
        write(not_git / "marble/city/city.toml", "version = 9\n")
        out = self.r.run(self.r.stale, self.city, src=not_git)
        self.assertEqual(out.returncode, 2)
        self.assertIn("not a git checkout", out.stderr)
        self.assertFalse(self.city.exists())


    def test_uncommitted_edits_are_not_applied(self):
        """A dirty tracked file and an untracked one: the commit is applied, and
        the manifest names exactly the committed files (home-manager-832c.5.10)."""
        head = git(self.r.newer, "rev-parse", "HEAD")
        write(self.r.newer / "marble/city/assets/steps/thing.py", "DIRTY = True\n")
        write(self.r.newer / "marble/city/orders/stray.toml", "kind = 'stray'\n")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer, sha=head)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("uncommitted changes", out.stderr)
        self.assertEqual((self.city / "assets/steps/thing.py").read_text(), "NEW = True\n")
        self.assertFalse((self.city / "orders/stray.toml").exists())
        listed = (self.city / ".marble-applied").read_text().splitlines()
        committed = git(self.r.newer, "ls-tree", "-r", "--name-only", head, "marble/city").splitlines()
        self.assertEqual(listed, [f"# source {head}"] + [p[len("marble/city/"):] for p in committed])
        # --check compares the live city with the commit, not with the dirty tree.
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("no drift", check.stdout)

    def test_check_sees_live_drift_that_the_dirty_tree_shares(self):
        head = git(self.r.newer, "rev-parse", "HEAD")
        self.r.run(self.r.stale, self.city, src=self.r.newer, sha=head)
        write(self.r.newer / "marble/city/assets/steps/thing.py", "DIRTY = True\n")
        write(self.city / "assets/steps/thing.py", "DIRTY = True\n")
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn("DRIFT    assets/steps/thing.py", check.stdout)

    def test_a_rotation_change_says_a_restart_is_needed(self):
        head = git(self.r.newer, "rev-parse", "HEAD")
        self.r.run(self.r.stale, self.city, src=self.r.newer, sha=head)
        write(self.r.newer / "marble/city/city.toml",
              "version = 1\n[events.rotation]\nmax_size = 10\n")
        self.r.commit(self.r.newer, "v3")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer,
                         sha=git(self.r.newer, "rev-parse", "HEAD"))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("restart needed", out.stdout)
        again = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertNotIn("restart needed", again.stdout)

    def test_modes_match_a_checkout(self):
        write(self.r.newer / "marble/city/assets/run.sh", "#!/bin/sh\n", mode=0o755)
        self.r.commit(self.r.newer, "v3")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertEqual(out.returncode, 0, out.stderr)
        for rel in ("assets/run.sh", "city.toml"):
            self.assertEqual(oct((self.city / rel).stat().st_mode & 0o777),
                             oct((self.r.newer / "marble/city" / rel).stat().st_mode & 0o777))

    def test_a_large_city_keeps_every_tracked_file(self):
        """More tracked names than a pipe holds: the old `printf | grep -q` lookup
        got SIGPIPE under pipefail and removed a tracked file it matched early."""
        many = self.r.newer / "marble/city/assets/many"
        for i in range(400):
            write(many / f"{i:04d}-{'x' * 200}.toml", "")
        self.r.commit(self.r.newer, "v3")
        first = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertEqual(first.returncode, 0, first.stderr)
        again = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertNotIn("removed", again.stdout)
        self.assertTrue((self.city / "assets/many" / f"0000-{'x' * 200}.toml").exists())
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertIn("no drift", check.stdout)


    def test_opencode_json_ignores_runtime_mcp_projection_and_mode(self):
        """gc reload merges pack mcp/*.toml into opencode.json and chmods it 0600;
        city-apply --check must not flag that as drift, while real config drift still fails."""
        write(self.r.newer / "marble/city/opencode.json",
              '{"model": "{file:/srv/marble/model}", "mcp": {"cloudflare": {"enabled": true}}}\n')
        self.r.commit(self.r.newer, "v3")
        out = self.r.run(self.r.stale, self.city, src=self.r.newer)
        self.assertEqual(out.returncode, 0, out.stderr)
        # Simulate gc reload projecting ketch MCP and setting mode 0600.
        live = self.city / "opencode.json"
        live.write_text(
            '{"mcp": {"cloudflare": {"enabled": true}, "ketch": {"enabled": true}}, '
            '"model": "{file:/srv/marble/model}"}\n',
            encoding="utf-8",
        )
        live.chmod(0o600)
        check = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("no drift", check.stdout)
        # Changing a non-mcp key must still be caught as drift.
        live.write_text('{"model": "tampered", "mcp": {}}\n', encoding="utf-8")
        drift = self.r.run(self.r.stale, self.city, "--check", src=self.r.newer)
        self.assertEqual(drift.returncode, 1)
        self.assertIn("DRIFT    opencode.json", drift.stdout)

if __name__ == "__main__":
    unittest.main()
