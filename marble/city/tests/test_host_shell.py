#!/usr/bin/env python3
"""The read-only grammar of mother's forced command (ADR-0005, bead 832c.12.1).

`marble/city/assets/host-shell.sh` is the `command=` half of Marble's mother
credential. These tests run it with a fake `SSH_ORIGINAL_COMMAND` and a PATH of
stub programs, so they pin the grammar itself: which commands run, which are
refused with 96, and that every request leaves exactly one log line, both in
the file beside the install and through `logger -t marble-ro` (journald on
mother). They do not touch mother and need no key.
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


class HostShellGrammar(unittest.TestCase):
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
        # One stub per grammar verb: prints its argv and succeeds.
        for name in ("df", "free", "uptime", "uname", "systemctl",
                     "journalctl", "docker", "tail", "sudo", "cat"):
            stub = self.bin / name
            stub.write_text(f'#!/bin/sh\necho "{name} $*"\n')
            stub.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def run_wrapper(self, command, **extra):
        env = {
            "PATH": f"{self.bin}:{os.path.dirname(BASH)}:/usr/bin:/bin",
            "HOME": str(self.home),
            **extra,
        }
        if command is not None:
            env["SSH_ORIGINAL_COMMAND"] = command
        return subprocess.run([str(self.wrapper)], env=env,
                              capture_output=True, text=True, timeout=10)

    def lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def journal_lines(self):
        if not self.journal.exists():
            return []
        return self.journal.read_text().splitlines()

    def reset_log(self):
        for path in (self.log, self.journal):
            if path.exists():
                path.unlink()

    def assert_allowed(self, command, expected):
        self.reset_log()
        done = self.run_wrapper(command)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(expected, done.stdout)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn(command, self.lines()[0])
        self.assertNotIn("refused", self.lines()[0])
        self.assertEqual(len(self.journal_lines()), 1)
        self.assertIn(command, self.journal_lines()[0])
        self.assertNotIn("refused", self.journal_lines()[0])

    def assert_refused(self, command, reason):
        self.reset_log()
        done = self.run_wrapper(command)
        self.assertEqual(done.returncode, 96, done.stdout + done.stderr)
        self.assertIn("refused", done.stderr)
        self.assertIn(reason, done.stderr)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("refused", self.lines()[0])
        self.assertEqual(len(self.journal_lines()), 1)
        self.assertIn("refused", self.journal_lines()[0])

    def test_allowed_grammar(self):
        cases = [
            ("df -h", "df -h"),
            ("df -k /", "df -k /"),
            ("free -m", "free -m"),
            ("uptime", "uptime"),
            ("uname -srm", "uname -srm"),
            ("systemctl is-active container-station", "systemctl is-active"),
            ("journalctl -u container-station -n 50 --no-pager", "journalctl"),
            ("journalctl --no-pager -n 50 -u container-station", "journalctl"),
            ("docker ps", "docker ps"),
            ("docker ps -a --format json", "docker ps -a --format json"),
            ("docker ps --no-trunc --all", "docker ps --no-trunc --all"),
            ("docker logs --tail 200 gluetun", "docker logs --tail 200 gluetun"),
            ("docker logs -t gluetun --tail 1", "docker logs -t gluetun --tail 1"),
            ("tail -n 200 /var/log/messages", "tail -n 200 /var/log/messages"),
            ("tail -n 1 /var/log/kern.log", "tail -n 1 /var/log/kern.log"),
            ("cat /etc/os-release", "cat /etc/os-release"),
            ("cat /proc/loadavg", "cat /proc/loadavg"),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assert_allowed(command, expected)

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
        # wrapper logs under and write outside the volatile journal.
        rule = (WRAPPER.parents[2] / "mother" / "marble-ro.syslog-ng.conf").read_text()
        tag = re.search(r"logger -t (\S+)", WRAPPER.read_text()).group(1)
        self.assertIn(f'program("{tag}" type(string))', rule)
        self.assertIn('file("/volume1/homes/.marble-audit/marble-ro.log"', rule)
        self.assertRegex(rule, r"log \{ source\(src\); filter\(f_marble_ro\); "
                               r"destination\(d_marble_ro\); \}")

    def test_crlf_cannot_forge_a_line(self):
        forged = "2026-01-01T00:00:00Z taohansen uptime"
        for sep in ("\n", "\r", "\r\n"):
            with self.subTest(sep=repr(sep)):
                self.reset_log()
                done = self.run_wrapper(f"rm -rf /{sep}{forged}\\x")
                self.assertEqual(done.returncode, 96)
                for lines in (self.lines(), self.journal_lines()):
                    self.assertEqual(len(lines), 1, lines)
                    self.assertIn("refused", lines[0])
                    self.assertIn(forged, lines[0])
                    self.assertIn("\\\\x", lines[0])
                escaped = sep.replace("\r", "\\r").replace("\n", "\\n")
                self.assertIn(escaped + forged, self.lines()[0])

    def test_log_path_ignores_environment(self):
        elsewhere = Path(self.tmp.name) / "elsewhere.log"
        self.reset_log()
        self.run_wrapper("uptime", MARBLE_REMOTE_LOG=str(elsewhere))
        self.assertFalse(elsewhere.exists())
        self.assertEqual(len(self.lines()), 1)

    def test_refused_grammar(self):
        cases = [
            (None, "interactive shell"),
            ("", "interactive shell"),
            ("rm -rf /tmp/x", "not in the read-only grammar"),
            ("sudo systemctl restart container-station", "not in the read-only grammar"),
            ("systemctl restart container-station", "no restart"),
            ("systemctl --user is-active x", "no --user"),
            ("systemctl is-active a b", "is-active <unit>"),
            ("journalctl -u x --no-pager", "-n <1-500>"),
            ("journalctl -u x -n 0 --no-pager", "-n <1-500>"),
            ("journalctl -u x -n 501 --no-pager", "-n <1-500>"),
            ("journalctl -u x -n 10", "--no-pager"),
            ("podman ps", "not in the read-only grammar"),
            ("docker restart gluetun", "docker is limited"),
            ("docker rm -f gluetun", "docker is limited"),
            ("docker exec gluetun id", "docker is limited"),
            ("docker stop gluetun", "docker is limited"),
            ("docker compose up -d", "docker is limited"),
            ("docker ps --format {{.Names}}", "docker is limited"),
            ("docker ps -a -a", "docker is limited"),
            ("docker logs gluetun", "docker is limited"),
            ("docker logs -f --tail 10 gluetun", "docker is limited"),
            ("docker logs --tail 501 gluetun", "docker is limited"),
            ("docker logs --tail 10 a b", "docker is limited"),
            ("docker logs --tail 10 ../x", "docker is limited"),
            ("tail -n 10 /etc/shadow", "fixed list of /var/log"),
            ("tail -n 10 /var/log/auth.log", "fixed list of /var/log"),
            ("tail -f /var/log/messages", "fixed list of /var/log"),
            ("tail -n 501 /var/log/messages", "fixed list of /var/log"),
            ("tail -n 10 /var/log/messages /var/log/kern.log", "fixed list of /var/log"),
            ("cat /etc/shadow", "/etc/os-release-class"),
            ("cat /etc/passwd", "/etc/os-release-class"),
            ("df relative/path", "df takes"),
            ("uptime now", "uptime takes no arguments"),
            ("df; rm -rf /", "shell metacharacters"),
            ("uptime | cat", "shell metacharacters"),
            ("cat /etc/os-release > /tmp/x", "shell metacharacters"),
            ("echo $(id)", "shell metacharacters"),
        ]
        for command, reason in cases:
            with self.subTest(command=command):
                self.assert_refused(command, reason)

    def test_root_only_logs_are_read_through_sudo(self):
        # DSM keeps its journal and /var/log root/group-log only (bead
        # home-manager-832c.12.17), so the wrapper, not the caller, adds sudo -n
        # and the absolute binary to the argv it has already checked.
        for command, expected in (
                ("journalctl -u sshd -n 5 --no-pager",
                 "sudo -n /usr/bin/journalctl -u sshd -n 5 --no-pager"),
                ("tail -n 5 /var/log/messages",
                 "sudo -n /usr/bin/tail -n 5 /var/log/messages")):
            with self.subTest(command=command):
                done = self.run_wrapper(command)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout.strip(), expected)

    def test_other_verbs_do_not_use_sudo(self):
        for command in ("docker ps -a", "uptime", "cat /proc/loadavg"):
            with self.subTest(command=command):
                done = self.run_wrapper(command)
                self.assertFalse(done.stdout.startswith("sudo"), done.stdout)

    def test_refusal_never_runs_the_program(self):
        marker = Path(self.tmp.name) / "ran"
        stub = self.bin / "rm"
        stub.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
        stub.chmod(0o755)
        done = self.run_wrapper("rm -rf /tmp/x")
        self.assertEqual(done.returncode, 96)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
