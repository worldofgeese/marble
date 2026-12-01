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
            ("docker restart gluetun", "allowlist"),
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


class HostShellRestart(HostShellGrammar):
    """The one write verb: docker restart of an allowlisted, broken container
    (ADR-0005 "First remediation on mother", bead home-manager-832c.12.5.1)."""

    def setUp(self):
        super().setUp()
        self.ps = Path(self.tmp.name) / "ps"
        self.restarted = Path(self.tmp.name) / "restarted"
        docker = self.bin / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            # Builtins only: cat and tee would hit the grammar's stubs.
            'if [ "$1" = ps ]; then\n'
            f'  while IFS= read -r l; do printf "%s\\n" "$l"; done <"{self.ps}"\n'
            '  exit 0\nfi\n'
            f'echo "docker $*"; echo "docker $*" >>"{self.restarted}"\n')
        docker.chmod(0o755)
        self.set_status("Up 3 minutes (unhealthy)")

    def set_status(self, status, name="marble-canary"):
        self.ps.write_text(f"gluetun\tExited (1) 2 minutes ago\n"
                           f"{name}\t{status}\nother\tUp 2 days\n")

    def ran(self):
        return self.restarted.read_text() if self.restarted.exists() else ""

    def stamp(self, seconds_ago):
        out = subprocess.run(
            ["date", "-u", "-d", f"-{seconds_ago} seconds",
             "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def test_wrapper_holds_a_named_allowlist(self):
        self.assertRegex(WRAPPER.read_text(),
                         r"(?m)^ALLOW_RESTART=\(marble-canary\)$")

    def test_broken_allowlisted_container_is_restarted(self):
        for status in ("Up 3 minutes (unhealthy)", "Exited (1) 5 seconds ago",
                       "Exited (2) 1 hour ago"):
            with self.subTest(status=status):
                self.set_status(status)
                self.restarted.unlink(missing_ok=True)
                self.assert_allowed("docker restart marble-canary",
                                    "docker restart marble-canary")
                self.assertEqual(self.ran(), "docker restart marble-canary\n")

    def assert_not_restarted(self, command, reason):
        self.restarted.unlink(missing_ok=True)
        self.assert_refused(command, reason)
        self.assertEqual(self.ran(), "")

    def test_healthy_starting_or_deliberately_stopped_is_refused(self):
        for status in ("Up 3 minutes (healthy)", "Up 3 seconds (health: starting)",
                       "Up 2 days", "Exited (0) 1 minute ago",
                       "Exited (137) 1 minute ago", "Exited (143) 1 minute ago",
                       "Created", "Restarting (1) 2 seconds ago"):
            with self.subTest(status=status):
                self.set_status(status)
                self.assert_not_restarted("docker restart marble-canary",
                                          "not broken")

    def test_name_must_match_exactly(self):
        self.set_status("Up 3 minutes (unhealthy)", name="marble-canary-2")
        self.assert_not_restarted("docker restart marble-canary", "no container")

    def test_not_allowlisted_is_refused_even_when_broken(self):
        # gluetun is Exited (1) in the fake ps output: broken, but not listed.
        for name in ("gluetun", "transmission", "tang", "marble", "marble-canar"):
            with self.subTest(name=name):
                self.assert_not_restarted(f"docker restart {name}", "allowlist")

    def test_one_restart_per_six_hours(self):
        self.log.write_text(
            f"{self.stamp(3600)} taohansen docker restart marble-canary\n")
        self.restarted.unlink(missing_ok=True)
        done = self.run_wrapper("docker restart marble-canary")
        self.assertEqual(done.returncode, 96)
        self.assertIn("restarted within 6h", done.stderr)
        self.assertEqual(self.ran(), "")
        lines = self.lines()
        self.assertEqual(len(lines), 2)
        self.assertIn("refused: restarted within 6h", lines[1])

    def test_old_or_refused_restart_does_not_count(self):
        self.log.write_text(
            f"{self.stamp(7 * 3600)} taohansen docker restart marble-canary\n"
            f"{self.stamp(60)} taohansen docker restart marble-canary "
            "(refused: not broken)\n"
            f"{self.stamp(60)} taohansen docker restart gluetun\n")
        done = self.run_wrapper("docker restart marble-canary")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.ran(), "docker restart marble-canary\n")

    def test_restart_twice_in_a_row_refuses_the_second(self):
        first = self.run_wrapper("docker restart marble-canary")
        second = self.run_wrapper("docker restart marble-canary")
        self.assertEqual((first.returncode, second.returncode), (0, 96))
        self.assertEqual(self.ran(), "docker restart marble-canary\n")

    def test_extra_arguments_and_other_write_verbs_are_refused(self):
        cases = [
            ("docker restart", "exactly one allowlisted name"),
            ("docker restart -t 0 marble-canary", "exactly one allowlisted name"),
            ("docker restart --time 0 marble-canary", "exactly one allowlisted name"),
            ("docker restart marble-canary gluetun", "exactly one allowlisted name"),
            ("docker restart marble-canary marble-canary", "exactly one allowlisted name"),
            ("docker restart ../marble-canary", "exactly one allowlisted name"),
            ("docker stop marble-canary", "docker is limited"),
            ("docker kill marble-canary", "docker is limited"),
            ("docker rm marble-canary", "docker is limited"),
            ("docker start marble-canary", "docker is limited"),
            ("docker exec marble-canary rm /tmp/ok", "docker is limited"),
            ("docker update --restart always marble-canary", "docker is limited"),
            ("docker pull busybox", "docker is limited"),
            ("docker compose restart", "docker is limited"),
        ]
        for command, reason in cases:
            with self.subTest(command=command):
                self.assert_not_restarted(command, reason)

    # The inherited grammar tests run again with this class's docker stub;
    # skip the ones whose expectations depend on the plain echo stub.
    test_allowed_grammar = None
    test_other_verbs_do_not_use_sudo = None


if __name__ == "__main__":
    unittest.main()
