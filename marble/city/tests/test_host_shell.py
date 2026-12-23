#!/usr/bin/env python3
"""Marble's login shim on mother logs, it does not filter (ADR-0007, bead 832c.12.23).

`marble/city/assets/host-shell.sh` is the `command=` half of Marble's mother
credential. Since ADR-0007 it runs every request unchanged, interactive logins
included, after writing one log line to the file beside the install and through
`logger -t marble-ro` (journald on mother, copied durably by syslog-ng). These
tests run it with a fake `SSH_ORIGINAL_COMMAND` and a PATH of stub programs, so
they need neither mother nor a key.
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[1] / "assets" / "host-shell.sh"
BASH = shutil.which("bash") or "/bin/bash"


class HostShellLogsWithoutFiltering(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.home = root / "home"
        # Installed the way mother has it: ~/.local/bin/marble-host-shell.sh,
        # which fixes the log at ~/marble-remote.log.
        install = self.home / ".local" / "bin"
        install.mkdir(parents=True)
        self.wrapper = install / "marble-host-shell.sh"
        shutil.copy2(WRAPPER, self.wrapper)
        self.log = self.home / "marble-remote.log"
        self.journal = root / "journal"
        logger = self.bin / "logger"
        logger.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{self.journal}"\n')
        logger.chmod(0o755)
        for name in ("journalctl", "tail", "systemctl", "uptime"):
            stub = self.bin / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*"\n')
            stub.chmod(0o755)
        sudo = self.bin / "sudo"
        sudo.write_text('#!/bin/sh\necho "sudo $*"\n[ "$1" = -n ] && shift\nexec "$@"\n')
        sudo.chmod(0o755)
        # Minimal sysbin with standard tools but never a real host `docker`,
        # so the test exercises MARBLE_DOCKER_BIN_DIR even on hosts with docker on PATH.
        self.sysbin = root / "sysbin"
        self.sysbin.mkdir()
        for tool in ("bash", "sh", "tr", "cat", "date", "id", "echo", "printf", "sed", "env", "dirname", "true", "wc", "head", "grep"):
            for d in (os.path.dirname(BASH), "/usr/bin", "/bin"):
                cand = Path(d) / tool
                if cand.exists() and not (self.sysbin / tool).exists():
                    (self.sysbin / tool).symlink_to(cand)
                    break
        # DSM's ContainerManager directory, off PATH; the shim appends it.
        self.docker_dir = root / "containermanager"
        self.docker_dir.mkdir()
        docker = self.docker_dir / "docker"
        docker.write_text('#!/bin/sh\necho "docker $*"\n')
        docker.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def run_wrapper(self, command, stdin=None, **extra):
        env = {
            "PATH": f"{self.bin}:{self.sysbin}",
            "HOME": str(self.home),
            "MARBLE_DOCKER_BIN_DIR": str(self.docker_dir),
            **extra,
        }
        if command is not None:
            env["SSH_ORIGINAL_COMMAND"] = command
        return subprocess.run([str(self.wrapper)], env=env, input=stdin,
                              capture_output=True, text=True, timeout=10)

    def lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def journal_lines(self):
        return self.journal.read_text().splitlines() if self.journal.exists() else []

    def reset_log(self):
        for path in (self.log, self.journal):
            if path.exists():
                path.unlink()

    def assert_ran_and_logged(self, command, expected_stdout):
        self.reset_log()
        done = self.run_wrapper(command)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(expected_stdout, done.stdout)
        for lines in (self.lines(), self.journal_lines()):
            self.assertEqual(len(lines), 1, lines)
            self.assertIn(command.replace("\n", "\\n"), lines[0])

    def test_arbitrary_commands_run_unchanged(self):
        # Pipes, redirection, writes, restarts: whatever the owner's key could run.
        out = Path(self.tmp.name) / "written"
        cases = [
            ("echo hello | tr a-z A-Z", "HELLO"),
            (f"echo data > {out} && cat {out}", "data"),
            ("docker restart gluetun", "docker restart gluetun"),
            ("systemctl restart nginx", "systemctl restart nginx"),
            ("sudo -n true && echo root-ok", "root-ok"),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assert_ran_and_logged(command, expected)

    def test_exit_status_is_the_commands(self):
        self.assertEqual(self.run_wrapper("exit 7").returncode, 7)
        self.assertEqual(len(self.lines()), 1)

    def test_stdin_reaches_the_command(self):
        done = self.run_wrapper("wc -c", stdin="x" * 200000)
        self.assertEqual(done.stdout.strip(), "200000")

    def test_survey_compatibility_reads_root_only_logs_through_sudo(self):
        # mother.py (pre-ADR-0007) sends bare journalctl/tail; DSM keeps both root-only.
        for command in ("journalctl -u sshd -n 50 --no-pager",
                        "tail -n 20 /var/log/messages"):
            with self.subTest(command=command):
                done = self.run_wrapper(command)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(f"sudo -n {command}", done.stdout)

    def test_other_commands_do_not_gain_sudo(self):
        done = self.run_wrapper("uptime")
        self.assertNotIn("sudo", done.stdout)

    def test_docker_found_off_path(self):
        self.assert_ran_and_logged("docker ps -a --format json",
                                   "docker ps -a --format json")

    def test_interactive_login_is_logged(self):
        self.reset_log()
        done = self.run_wrapper(None, stdin="echo inside\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("inside", done.stdout)
        self.assertIn("<interactive shell>", self.lines()[0])
        self.assertIn("<interactive shell>", self.journal_lines()[0])

    def test_an_interactive_command_line_is_redacted_and_escaped(self):
        """PROMPT_COMMAND once wrote each interactive line raw: a key typed
        in a login shell reached the journal (papercut #11)."""
        self.reset_log()
        shell = ("set -o history; history -s 'env SWAMP_API_KEY=abcdefghijklmnop1234 run'; "
                 'eval "$PROMPT_COMMAND"\n')
        done = self.run_wrapper(None, stdin=shell)
        self.assertEqual(done.returncode, 0, done.stderr)
        logged = "\n".join(self.lines() + self.journal_lines())
        self.assertIn("shell: env SWAMP_API_KEY=<redacted> run", logged)
        self.assertNotIn("abcdefghijklmnop1234", logged)
    def test_the_shell_line_mode_escapes_a_forged_line(self):
        self.reset_log()
        done = subprocess.run([str(self.wrapper), "--log-shell-line"], capture_output=True, text=True,
                              env={"PATH": f"{self.bin}:{self.sysbin}", "HOME": str(self.home),
                                   "MARBLE_SHELL_LINE": "ls\n2026-01-01T00:00:00Z root forged"},
                              timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("shell: ls\\n2026-01-01", self.lines()[0])
    def test_log_line_shape(self):
        self.run_wrapper("uptime")
        ts, user, command = self.lines()[0].split(" ", 2)
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertTrue(user)
        self.assertEqual(command, "uptime")

    def test_journal_tag(self):
        self.run_wrapper("uptime")
        self.assertRegex(self.journal_lines()[0],
                         r"^-t marble-ro -p auth\.info -- \S+ uptime$")

    def test_durable_copy_keeps_the_journal_tag(self):
        # DSM journald is volatile; mother's syslog-ng rule is the durable copy
        # (bead home-manager-832c.12.12.1), so it must select the tag the
        # shim logs under and write outside the volatile journal.
        rule = (WRAPPER.parents[2] / "mother" / "marble-ro.syslog-ng.conf").read_text()
        tag = re.search(r"logger -t (\S+)", WRAPPER.read_text()).group(1)
        self.assertIn(f'program("{tag}" type(string))', rule)
        self.assertIn('file("/volume1/homes/.marble-audit/marble-ro.log"', rule)

    def test_crlf_cannot_forge_a_line(self):
        forged = "2026-01-01T00:00:00Z taohansen uptime"
        for sep in ("\n", "\r\n"):
            with self.subTest(sep=repr(sep)):
                self.reset_log()
                self.run_wrapper(f"true{sep}{forged}\\x")
                for lines in (self.lines(), self.journal_lines()):
                    self.assertEqual(len(lines), 1, lines)
                    self.assertIn(forged, lines[0])
                    self.assertIn("\\\\x", lines[0])
                escaped = sep.replace("\r", "\\r").replace("\n", "\\n")
                self.assertIn(escaped + forged, self.lines()[0])

    def test_secrets_are_redacted_in_the_log_but_the_command_runs_unchanged(self):
        # 2026-12-21: `env SWAMP_API_KEY=swamp_... swamp ...` put the key in the journal.
        cmd = ("SWAMP_API_KEY=swamp_jaQLAhVRwQgHQLMCuMgGq; env GH_TOKEN='ghp_abcdefghijklmnop1234' "
               "SWAMP_API_KEY_FILE=/home/x/.config/swamp/key printf '%s\\n' \"$SWAMP_API_KEY\"; "
               "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz' x sk-ant-api03-abcdefghijklmnopqrstu")
        result = self.run_wrapper(cmd)
        self.assertIn("swamp_jaQLAhVRwQgHQLMCuMgGq", result.stdout)
        for log in (self.log.read_text(), self.journal.read_text()):
            for secret in ("jaQLAhVRwQgHQLMCuMgGq", "abcdefghijklmnop1234", "abcdefghijklmnopqrstuvwxyz",
                           "api03-abcdefghijklmnopqrstu"):
                self.assertNotIn(secret, log)
            self.assertIn("SWAMP_API_KEY=<redacted>", log)
            self.assertIn("SWAMP_API_KEY_FILE=/home/x/.config/swamp/key", log)
            self.assertIn("Bearer <redacted>", log)

    def test_log_path_ignores_environment(self):
        elsewhere = Path(self.tmp.name) / "elsewhere.log"
        self.reset_log()
        self.run_wrapper("uptime", MARBLE_REMOTE_LOG=str(elsewhere))
        self.assertFalse(elsewhere.exists())
        self.assertEqual(len(self.lines()), 1)

    def test_logged_before_it_runs(self):
        # The line exists even when the command never returns cleanly.
        self.reset_log()
        self.run_wrapper("kill -9 $$")
        self.assertEqual(len(self.lines()), 1)


if __name__ == "__main__":
    unittest.main()
