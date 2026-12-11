"""Host units run a pinned commit, not the ~/openclaw-config working tree
(bead home-manager-832c.11.18).

The backup, watchdog, dead-man and /tmp-cleaning units used to start their
scripts from the live checkout, so an uncommitted file there (home-manager-9nkl)
or a pull caught half-way changed what they ran. marble/host-pin.sh writes one
commit with `git archive` to ~/.local/share/openclaw-host/<sha>/ and points
`current` at it; every deploy runs it after the fast-forward.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
STEPS = REPO / "marble" / "city" / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.path.insert(0, str(STEPS.parent))
import deploy  # noqa: E402

PIN = REPO / "marble" / "host-pin.sh"
PINNED = "%h/.local/share/openclaw-host/current/"
UNITS = {
    "db-logical-backup.service": "marble/db-backup.py",
    "db-restore-test.service": "marble/db-backup.py",
    "marble-watchdog.service": "marble/marble-watchdog.py",
    "deadman-heartbeat.service": "marble/city/assets/deadman-ping.py",
    "fleet-tmp-clean.service": "systemd/tmpfiles/fleet-tmp.conf",
    # home-manager-832c.11.18.1: reads nothing from the checkout.
    "garage-image-update.service": "garage/update-image.sh",
    "tincan-image-update.service": "tincan/update-image.sh",
}
# Kept on the checkout on purpose (bead home-manager-832c.11.18.1): the .build
# units and blot/build.sh build from the tree; factory-upgrade.py fast-forwards
# the checkout and starts marble-upgrade@ without pinning, so the pin would lag.
CHECKOUT_UNITS = ("rebuild-local-images.service", "marble-upgrade@.service")
AGENTS = REPO / "AGENTS.md"
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}


class PinnedUnitsTest(unittest.TestCase):
    def test_host_units_run_the_pinned_copy_not_the_checkout(self):
        for unit, rel in UNITS.items():
            with self.subTest(unit=unit):
                text = (REPO / "systemd" / "user" / unit).read_text()
                starts = re.findall(r"^ExecStart=(.*)$", text, re.M)
                self.assertTrue(any(PINNED + rel in s for s in starts), starts)
                self.assertFalse([s for s in starts if "openclaw-config/" in s], starts)
                self.assertTrue((REPO / rel).is_file(), rel)

    def test_the_units_kept_on_the_checkout_are_named_with_their_reason(self):
        text = AGENTS.read_text()
        section = text.split("### Host units run a pinned commit", 1)[1].split("\n### ", 1)[0]
        for unit in CHECKOUT_UNITS:
            with self.subTest(unit=unit):
                self.assertIn("%h/openclaw-config/",
                              (REPO / "systemd" / "user" / unit).read_text())
                self.assertIn(f"`{unit.removesuffix('.service')}`", section)

    def test_every_manual_deploy_recipe_pins_right_after_the_pull(self):
        # The bundle deploy recipe in AGENTS.md is what a human runs; without the
        # pin step the host units keep running the previous commit.
        blocks = re.findall(r"```bash\n(.*?)```", AGENTS.read_text(), re.S)
        deploys = [b for b in blocks if "podman quadlet install openclaw.quadlets" in b
                   and "git pull --ff-only" in b]
        self.assertTrue(deploys)
        for block in deploys:
            lines = block.splitlines()
            pull = next(i for i, l in enumerate(lines) if "git pull --ff-only" in l)
            self.assertIn("marble/host-pin.sh", lines[pull] + "\n" + lines[pull + 1])

    def test_the_deploy_still_knows_which_unit_reads_a_changed_script(self):
        for unit, rel in UNITS.items():
            with self.subTest(unit=unit):
                self.assertIn(unit, deploy.units_reading([rel], stack_root=REPO))

    def test_every_deploy_pins_the_pulled_commit_before_it_installs(self):
        cases = {"docs": (["README.md"], []),
                 "units": (["systemd/user/marble-watchdog.service"], ["marble-watchdog.service"]),
                 "bundle": (["openclaw.quadlets"], ["radicale.service"])}
        for name, (paths, units) in cases.items():
            with self.subTest(case=name):
                lines = deploy.host_script(paths, units, stack_root=REPO).splitlines()
                pull = lines.index("git pull -q --ff-only || exit 10")
                pin = next(i for i, l in enumerate(lines) if "marble/host-pin.sh" in l)
                self.assertEqual(pin, pull + 1)
                self.assertIn("git show HEAD:marble/host-pin.sh", lines[pin])
                self.assertTrue(lines[pin].endswith("|| exit 14"))

    def test_a_failed_pin_fails_the_deploy(self):
        proc = subprocess.CompletedProcess([], 14, b"", b"tar: short read")
        with mock.patch.object(deploy, "host", return_value=proc):
            err = deploy.deploy(["README.md"], [])
        self.assertIn("marble/host-pin.sh", err)
        self.assertIn("tar: short read", err)


class HostPinScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup, tmp)
        self.home = Path(tmp.name)
        self.repo = self.home / "openclaw-config"
        self.root = self.home / ".local" / "share" / "openclaw-host"
        self.env = {**os.environ, **GIT_ENV, "HOME": str(self.home)}
        self.env.pop("OPENCLAW_REPO", None)
        self.env.pop("OPENCLAW_PIN_ROOT", None)
        (self.repo / "marble").mkdir(parents=True)
        (self.repo / "marble" / "host-pin.sh").write_bytes(PIN.read_bytes())
        self.git("init", "-q")
        self.commit("v1")

    def _cleanup(self, tmp):
        subprocess.run(["chmod", "-R", "u+w", tmp.name], capture_output=True)
        tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, body):
        (self.repo / "marble" / "job.py").write_text(body + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", body)
        return self.git("rev-parse", "HEAD")

    def pin(self, *args, **env):
        return subprocess.run(["bash", str(PIN), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def test_a_dirty_checkout_does_not_change_what_the_units_run(self):
        sha = self.git("rev-parse", "HEAD")
        (self.repo / "marble" / "job.py").write_text("hand edit\n")
        (self.repo / "check-logseq-sync.cjs").write_text("stray\n")
        # The deploy's own step, as the host runs it after the fast-forward.
        proc = subprocess.run(["bash", "-c", f"set -u\ncd ~/openclaw-config\n{deploy.PIN_STEP}"],
                              env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        current = self.root / "current"
        self.assertEqual(os.readlink(current), sha)
        self.assertEqual((current / "marble" / "job.py").read_text(), "v1\n")
        self.assertFalse((current / "check-logseq-sync.cjs").exists())
        self.assertEqual((current / ".pinned-sha").read_text().strip(), sha)
        self.assertIn(sha, (self.root / "history").read_text())
        if os.geteuid() != 0:
            with self.assertRaises(PermissionError):
                (current / "marble" / "job.py").write_text("edit in the pin\n")

    def test_check_says_whether_the_pin_is_the_checkout_head(self):
        self.assertEqual(self.pin("--check").returncode, 1)
        self.assertEqual(self.pin().returncode, 0)
        self.assertEqual(self.pin("--check").returncode, 0)
        self.commit("v2")
        self.assertEqual(self.pin("--check").returncode, 1)

    def test_a_new_pin_moves_current_and_old_pins_are_pruned(self):
        shas = [self.git("rev-parse", "HEAD")]
        for body in ("v2", "v3"):
            shas.append(self.commit(body))
        for sha in shas:
            proc = self.pin(sha, OPENCLAW_PIN_KEEP="2")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), f"pinned {sha}")
        self.assertEqual(os.readlink(self.root / "current"), shas[-1])
        self.assertEqual((self.root / "current" / "marble" / "job.py").read_text(), "v3\n")
        kept = sorted(p.name for p in self.root.iterdir() if re.fullmatch(r"[0-9a-f]{40}", p.name))
        self.assertEqual(kept, sorted(shas[1:]))
        self.assertEqual(len((self.root / "history").read_text().splitlines()), 3)
        # Pinning the current commit again is a no-op apart from the history.
        self.assertEqual(self.pin(shas[-1]).returncode, 0)
        self.assertEqual(os.readlink(self.root / "current"), shas[-1])

    def test_an_unknown_commit_pins_nothing(self):
        proc = self.pin("0" * 40)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((self.root / "current").exists())


if __name__ == "__main__":
    unittest.main()
