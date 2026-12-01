"""marble/entrypoint.sh: every start sets the identity and the supervisor config
idempotently, a Forgejo login that fails never stops the factory, and the
command runs last (bead home-manager-832c.11.15).

Stub git, dolt, fj and install on PATH record what the script asks; HOME is a
temporary directory. The stub fj never reads its stdin, so no secret is read;
where /run/secrets is not mounted the login fails, which is the "Forgejo
unreachable" path.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "entrypoint.sh"

STUB = """#!/usr/bin/env bash
printf '%s\\n' "$(basename "$0") $*" >> "$LOG"
"""
INSTALL = STUB + """
[ "$1" = -d ] && mkdir -p "${@: -1}"
exit 0
"""
DOLT = STUB + """
store="$STATE/dolt"; touch "$store"
case "$3" in
  --get) v=$(grep "^$4=" "$store" | cut -d= -f2-); [ -n "$v" ] && echo "$v" || exit 1 ;;
  --unset) grep -v "^$4=" "$store" > "$store.new" || true; mv "$store.new" "$store" ;;
  --add) echo "$4=$5" >> "$store" ;;
esac
"""


class Entrypoint(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.home = self.dir / "home"
        self.home.mkdir()
        self.log = self.dir / "log"
        for name, body in (("git", STUB), ("fj", STUB + "exit ${FJ_EXIT:-0}\n"),
                           ("install", INSTALL), ("dolt", DOLT)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)

    def start(self, *command, fj_exit=0):
        self.log.write_text("")
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", HOME=str(self.home),
                   LOG=str(self.log), STATE=str(self.dir), FJ_EXIT=str(fj_exit))
        return subprocess.run(["bash", str(SCRIPT), *command], env=env, capture_output=True,
                              text=True, timeout=60)

    def calls(self, tool):
        return [line.split(" ", 1)[1] for line in self.log.read_text().splitlines()
                if line.split(" ", 1)[0] == tool]

    def test_the_command_runs_last_with_its_arguments(self):
        proc = self.start("echo", "supervisor", "run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], "supervisor run")

    def test_the_identity_and_credential_helper(self):
        self.start("true")
        git = self.calls("git")
        self.assertIn("config --global user.name Marble", git)
        self.assertIn("config --global beads.role maintainer", git)
        helper = next(c for c in git if "credential.https://" in c)
        self.assertIn("cat /run/secrets/marble_forgejo_token", helper)  # read at use time

    def test_dolt_config_is_written_once(self):
        self.start("true")
        self.assertEqual(len([c for c in self.calls("dolt") if " --add " in c]), 4)
        self.start("true")
        self.assertEqual([c for c in self.calls("dolt") if " --add " in c], [])

    def test_a_failed_forgejo_login_does_not_stop_the_start(self):
        proc = self.start("echo", "started", fj_exit=1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("fj login failed", proc.stderr)
        self.assertEqual(proc.stdout.strip(), "started")

    def test_the_supervisor_config_is_installed_private(self):
        self.start("true")
        self.assertIn(f"-m 0600 /etc/marble/supervisor.toml {self.home}/.gc/supervisor.toml",
                      self.calls("install"))
        link = self.home / ".local/share/Cyborus/forgejo-cli/data/keys.json"
        self.assertEqual(os.readlink(link), "../../../forgejo-cli/keys.json")

    def test_a_failing_step_stops_the_start(self):
        (self.bin / "git").write_text("#!/usr/bin/env bash\nexit 1\n")
        proc = self.start("echo", "started")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("started", proc.stdout)


if __name__ == "__main__":
    unittest.main()
