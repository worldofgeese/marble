#!/usr/bin/env python3
"""Tests for mother's read-only survey (bead home-manager-832c.12.3, ADR-0005).

A fake `run` stands in for `ssh mother`: the outputs are the shapes DSM 7.4.1
printed on 2026-12-01. Nothing touches a host or the network.
"""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

import mother  # noqa: E402
from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402

spec = importlib.util.spec_from_file_location("survey_mother", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)

VERSION = 'majorversion="7"\nproductversion="7.4.1"\nos_name="DSM"\nbuildnumber="90080"\nsmallfixnumber="2"\n'
MEMINFO = ("MemTotal:       16234496 kB\nMemFree:          301056 kB\n"
           "MemAvailable:   13503488 kB\nSwapTotal:       2097148 kB\nSwapFree:        1011712 kB\n")
CPUINFO = "processor\t: 0\nmodel name\t: Intel(R) Celeron(R) CPU J3355\n\nprocessor\t: 1\n"
DF = {"/": "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
           "/dev/md0 2385528 1514116 754628 67% /\n",
      "/volume1": "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                  "/dev/vg1000/lv 17134026240 9663676416 7301349376 58% /volume1\n"}


DOCKER_PS = "".join(json.dumps(row) + "\n" for row in (
    {"Names": "gluetun", "State": "running", "Status": "Up 6 hours (healthy)"},
    {"Names": "sonarr", "State": "running", "Status": "Up 30 hours"},
    {"Names": "tang", "State": "running", "Status": "Up 2 days"}))
DOCKER_COMPOSE = json.dumps([
    {"Name": "docker", "Status": "running(12)",
     "ConfigFiles": "/var/services/homes/taohansen/docker/docker-compose.yml"}
])


def dsm(journal=None, units=None, load="4.69 5.17 4.27 2/1493 16112\n", docker=DOCKER_PS,
        compose=DOCKER_COMPOSE, logs=None, messages="Dec  1 06:00:01 mother syslog: ok\n"):
    units, logs = units or {}, logs or {}
    calls = []

    def run(command):
        calls.append(command)
        argv = command.split()
        if command == "cat /etc/VERSION":
            return 0, VERSION, ""
        if command == "cat /proc/uptime":
            return 0, "700000.12 900000.00\n", ""
        if command == "cat /proc/loadavg":
            return 0, load, ""
        if command == "cat /proc/cpuinfo":
            return 0, CPUINFO, ""
        if command == "cat /proc/meminfo":
            return 0, MEMINFO, ""
        if argv[0] == "df":
            return 0, DF[argv[-1]], ""
        if argv[:2] == ["systemctl", "is-active"]:
            state = units.get(argv[2], "active")
            return (0 if state == "active" else 3), state + "\n", ""
        if command == mother.CONTAINERS:
            return 0, docker, ""
        if command == mother.COMPOSE:
            return 0, compose, ""
        if argv[:3] == ["docker", "logs", "--tail"] and len(argv) == 5:
            log = logs.get(argv[4], "listening on :8080\n")
            return (1, "", f"Error: No such container: {argv[4]}\n") if log is None else (0, log, "")
        if argv[:2] == ["tail", "-n"] and argv[3] == mother.MESSAGES:
            return (1, "", "sudo: a password is required\n") if messages is None else (0, messages, "")
        if argv[0] == "journalctl":
            if journal is None:  # DSM: the reason on stderr, the marker on stdout
                return 0, "-- No entries --\n", "No journal files were found.\n"
            return 0, journal, ""
        return 96, "", "marble: refused: not in the grammar\n"
    return run, calls


class Collect(unittest.TestCase):
    def test_every_command_is_in_the_grammar(self):
        run, calls = dsm()
        data, journals = mother.collect(run)
        self.assertTrue(data["reached"])
        self.assertEqual(data["refused"], 0)
        self.assertTrue(all(c["exit"] in (0, 3) for c in data["commands"]))
        allowed = ("cat /", "df -P -k /", "systemctl is-active ", "journalctl -u ",
                   "docker ps -a --format json", "docker compose ls --format json",
                   "docker logs --tail 200 ", "tail -n 200 /var/log/messages")
        self.assertTrue(all(c.startswith(allowed) for c in calls), calls)
        self.assertFalse(any(c.startswith("podman") for c in calls))
        self.assertIn("docker ps -a --format json", calls)
        self.assertIn("docker compose ls --format json", calls)
        self.assertEqual(set(journals), {"gluetun", "sonarr", "tang", "messages"})

    def test_parses_dsm_output(self):
        data, _ = mother.collect(dsm()[0])
        self.assertEqual(data["version"], "DSM 7.4.1-90080 Update 2")
        self.assertEqual(data["cpus"], 2)
        self.assertEqual(data["load"], [4.69, 5.17, 4.27])
        self.assertEqual(data["disks"]["/"]["used_pct"], 67)
        self.assertEqual(data["units"]["sshd"], "active")
        self.assertEqual(set(data["journal"].values()), {"unreadable"})
        self.assertEqual([c["name"] for c in data["containers"]], ["gluetun", "sonarr", "tang"])
        self.assertEqual(data["containers"][0]["status"], "Up 6 hours (healthy)")

    def test_container_listing_failure_is_named_not_guessed(self):
        data, _ = mother.collect(dsm(docker="not json\n")[0])
        self.assertIn("not surveyed", data["containers"])
        run = dsm()[0]
        data, _ = mother.collect(lambda c: (96, "", "refused\n") if c.startswith("docker") else run(c))
        self.assertEqual(data["containers"], "not surveyed (`docker ps -a --format json` exit 96)")
        self.assertEqual(mother.findings(dict(data, load=None)), [])

    def test_connection_failure_stops_and_is_recorded(self):
        calls = []

        def run(command):
            calls.append(command)
            return 255, "", "ssh: connect to host mother port 22: Connection refused\n"
        data, journals = mother.collect(run)
        self.assertFalse(data["reached"])
        self.assertEqual(len(calls), 1)
        self.assertIn("Connection refused", data["error"])
        self.assertEqual(mother.findings(data), [])
        self.assertIn("not reached", mother.lines(data)[0])

    def test_refusal_is_counted(self):
        def run(command):
            return 96, "", "marble: refused: grammar changed\n"
        data, _ = mother.collect(run)
        self.assertEqual(data["refused"], len(data["commands"]))

    def test_budget_skips_rather_than_waits(self):
        ticks = iter(range(0, 10000, 50))
        data, _ = mother.collect(dsm()[0], clock=lambda: next(ticks))
        self.assertTrue(any(c.get("skipped") == "budget" for c in data["commands"]))
        self.assertIn("skipped (time budget)", mother.reach_line(data))


class Ssh(unittest.TestCase):
    """mother.ssh() goes through the ssh adapter (timeout(1) on mother)."""

    def test_output_and_exit_status_pass_through(self):
        peer = FakeRemotePeer(default=CommandResult(3, b"caf\xc3\xa9\n", b"warn"))
        self.assertEqual(mother.ssh("cat /etc/VERSION", peer=peer), (3, "caf\u00e9\n", "warn"))
        self.assertEqual(peer.calls, [("mother", "cat /etc/VERSION")])
        self.assertEqual((peer.options[0]["timeout"], peer.options[0]["text"]), (mother.CALL_TIMEOUT, False))

    def test_journalctl_and_tail_carry_the_shims_sudo(self):
        peer = FakeRemotePeer(default=CommandResult(0, b"", b""))
        for command in ("journalctl -u sshd -n 200 --no-pager", "tail -n 200 /var/log/messages",
                        "docker logs --tail 200 plex"):
            mother.ssh(command, peer=peer)
        self.assertEqual([c for _, c in peer.calls], [
            "sudo -n journalctl -u sshd -n 200 --no-pager", "sudo -n tail -n 200 /var/log/messages",
            "docker logs --tail 200 plex"])

    def test_a_timeout_or_no_ssh_has_no_exit_status_but_unreachable_keeps_255(self):
        cases = ((CommandResult(124, b"", b"", kind="timed_out"), (None, "", "timed out after 15s")),
                 (CommandResult(127, b"", b"No such file", kind="unreachable"), (None, "", "No such file")),
                 (CommandResult(255, b"", b"refused"), (255, "", "refused")))
        for result, want in cases:
            with self.subTest(rc=result.rc):
                self.assertEqual(mother.ssh("cat /proc/uptime", peer=FakeRemotePeer(default=result)), want)


class Findings(unittest.TestCase):
    def test_load_and_units(self):
        data, _ = mother.collect(dsm(units={"nginx": "failed"})[0])
        self.assertEqual(mother.findings(data), ["unit nginx is not active",
                                                 "15-minute load average above 2 per CPU"])

    def test_stopped_and_unhealthy_containers(self):
        docker = DOCKER_PS + json.dumps({"Names": "radarr", "State": "exited",
                                         "Status": "Exited (1) 2 hours ago"}) + "\n" + \
            json.dumps({"Names": "jellyfin", "State": "running",
                        "Status": "Up 2 days (unhealthy)"}) + "\n"
        data, _ = mother.collect(dsm(docker=docker, load="0.1 0.1 0.1 1/1 1\n")[0])
        self.assertEqual(mother.findings(data), ["container jellyfin is unhealthy",
                                                 "container radarr is not running"])
        text = "\n".join(mother.lines(data))
        self.assertIn("Containers: 4 of 5 running (1 healthy); jellyfin Up 2 days (unhealthy); "
                      "radarr Exited (1) 2 hours ago.", text)

    def test_healthy_host_has_none(self):
        data, _ = mother.collect(dsm(load="0.50 0.40 0.30 1/100 1\n")[0])
        self.assertEqual(mother.findings(data), [])


class Survey(unittest.TestCase):
    def test_findings_and_journal_patterns_become_patterns(self):
        journal = "Dec 01 06:46:21 mother dockerd[123]: level=error msg=boom\nDec 01 ok line\n"
        run, _ = dsm(journal=journal, load="0.1 0.1 0.1 1/1 1\n", units={"nginx": "failed"})
        with tempfile.TemporaryDirectory() as d:
            data, patterns = survey.survey_mother(Path(d), lambda: mother.collect(run))
            self.assertTrue((Path(d) / "mother" / "sshd.log").exists())
        findings = [p for p in patterns if p.get("kind") == "finding"]
        logs = [p for p in patterns if p.get("kind") != "finding"]
        self.assertEqual([p["pattern"] for p in findings], ["unit nginx is not active"])
        self.assertEqual(len(logs), len(mother.UNITS))
        self.assertTrue(all(p["container"].startswith("mother/") for p in logs))
        self.assertEqual(data["problem_lines"], len(mother.UNITS))
        self.assertEqual(survey.unsurveyed(data), ())
        self.assertTrue(survey.issue_for(findings[0])["title"].startswith("Finding on mother: unit nginx"))

    def test_collect_exception_does_not_raise(self):
        def boom():
            raise RuntimeError("no ssh")
        with tempfile.TemporaryDirectory() as d:
            data, patterns = survey.survey_mother(Path(d), boom)
        self.assertFalse(data["reached"])
        self.assertEqual(patterns, [])
        self.assertEqual(survey.unsurveyed(data), ("Finding on mother: ", "Log pattern in mother/"))
        self.assertEqual(json.loads(survey.reach_metadata(data))["reached"], False)

    def test_unreached_mother_keeps_its_issues_open(self):
        issue = {"number": 7, "state": "open", "title": "Finding on mother: unit nginx is not active",
                 "body": "<!-- marble-pattern: v1:aaaaaaaaaaaaaaaa -->"}
        history = [{"pass": "p", "file": "f", "ids": set()}] * 10 + \
            [{"pass": "old", "file": "g", "ids": {"v1:aaaaaaaaaaaaaaaa"}}]
        closes, _ = survey.stale_actions([issue], [], history)
        self.assertEqual([a["action"] for a in closes], ["close"])
        kept, _ = survey.stale_actions([issue], [], history, ("Finding on mother: ",))
        self.assertEqual(kept, [])


class Logs(unittest.TestCase):
    """bead home-manager-832c.12.16.1: container logs and /var/log/messages."""

    def test_container_logs_and_messages_become_patterns(self):
        run, calls = dsm(journal="ok\n", load="0.1 0.1 0.1 1/1 1\n", logs={
            "sonarr": "[Warn] DiskSpaceService: Unable to get free space for: /data\n",
            "gluetun": "2026-12-01T06:00:00Z ERROR [vpn] connection lost\n"},
            messages="2026-12-01T06:46:21+01:00 mother kernel: [123.4] ata1: failed command: READ\n")
        with tempfile.TemporaryDirectory() as d:
            data, patterns = survey.survey_mother(Path(d), lambda: mother.collect(run))
            self.assertTrue((Path(d) / "mother" / "sonarr.log").exists())
            self.assertTrue((Path(d) / "mother" / "messages.log").exists())
        self.assertIn("docker logs --tail 200 sonarr", calls)
        self.assertIn("tail -n 200 /var/log/messages", calls)
        keys = {p["container"] for p in patterns}
        self.assertEqual(keys, {"mother/sonarr", "mother/gluetun", "mother/messages"})
        self.assertEqual(data["problem_lines"], 3)
        self.assertEqual(set(data["logs"].values()), {"read"})
        self.assertEqual(survey.unsurveyed(data), ())
        text = "\n".join(mother.lines(data))
        self.assertIn("Logs: read 4 of 4 (last 200 lines of 3 container logs and "
                      "/var/log/messages).", text)
        self.assertIn("Log patterns: 3 problem lines, 3 patterns.", text)

    def test_unread_log_keeps_its_issues_open(self):
        run, _ = dsm(journal="ok\n", logs={"tang": None}, messages=None)
        data, journals = mother.collect(run)
        self.assertEqual(data["logs"]["tang"], "exit 1")
        self.assertEqual(data["logs"]["messages"], "exit 1")
        self.assertNotIn("tang", journals)
        self.assertEqual(set(survey.unsurveyed(data)),
                         {"Log pattern in mother/tang:", "Log pattern in mother/messages:"})

    def test_logs_come_after_health_and_the_budget_skips_them(self):
        ticks = iter([0] * 18 + [100] * 50)  # start + 17 health, compose and journal commands
        data, journals = mother.collect(dsm()[0], clock=lambda: next(ticks))
        self.assertIn("version", data)
        self.assertEqual(set(data["journal"].values()), {"unreadable"})
        self.assertEqual(set(data["logs"].values()), {"skipped"})
        self.assertEqual(journals, {})
        self.assertEqual(len(survey.unsurveyed(data)), len(mother.UNITS) + 4)

    def test_container_named_like_a_unit_gets_its_own_key(self):
        docker = json.dumps({"Names": "nginx", "State": "running", "Status": "Up"}) + "\n" + \
            json.dumps({"Names": "bad name", "State": "running", "Status": "Up"}) + "\n"
        run, calls = dsm(docker=docker)
        data, journals = mother.collect(run)
        self.assertIn("docker-nginx", journals)
        self.assertNotIn("nginx", journals)
        self.assertFalse(any("bad name" in c for c in calls))

    def test_a_lab_run_id_is_not_part_of_the_key(self):
        # E11: every download-lab run opened new issues for the same lines (#1190-#1193).
        a, b = "download-lab-042e1257bf8948ca931437a4bb560370", "download-lab-" + "f" * 32
        docker = "".join(json.dumps({"Names": f"{run}-nzb", "State": "running", "Status": "Up"}) + "\n"
                         for run in (a, b))
        warn = "ArticleCache is set too low\n"
        run, calls = dsm(docker=docker, logs={f"{a}-nzb": "a " + warn, f"{b}-nzb": "b " + warn})
        data, journals = mother.collect(run)
        self.assertIn(f"docker logs --tail 200 {a}-nzb", calls)
        self.assertEqual(data["logs"]["download-lab-<run>-nzb"], "read")
        self.assertEqual(journals["download-lab-<run>-nzb"], "a " + warn + "b " + warn)
        self.assertEqual(mother.log_key("download-lab-tmp-nzb"), "download-lab-tmp-nzb")

    def test_connection_lost_marks_the_rest_not_read(self):
        run = dsm()[0]
        data, _ = mother.collect(lambda c: (255, "", "broken pipe\n") if c.startswith("docker logs")
                                 else run(c))
        self.assertEqual(data["logs"]["gluetun"], "not read")
        self.assertEqual(data["logs"]["tang"], "not read")
        self.assertIn("Log pattern in mother/tang:", survey.unsurveyed(data))


class Lines(unittest.TestCase):
    def test_report_section(self):
        data, _ = mother.collect(dsm()[0])
        data["findings"] = [{"text": "15-minute load average above 2 per CPU", "issue": 12}]
        out = mother.lines(data, lambda n: f"https://forgejo/issues/{n}")
        text = "\n".join(out)
        self.assertTrue(out[0].startswith("mother (DSM 7.4.1-90080 Update 2)"))
        self.assertIn("load 4.69, 5.17, 4.27 on 2 CPUs", text)
        self.assertIn("/volume1 58% used", text)
        self.assertIn("Containers: 3 of 3 running (1 healthy).", text)
        self.assertIn("Journal: not readable", text)
        self.assertIn("(https://forgejo/issues/12)", text)
        self.assertIn("0 refused", out[-1])
        self.assertIn("marble-ro", out[-1])

    def test_missing_record(self):
        self.assertEqual(mother.lines(None), ["mother: not surveyed this pass."])

    def test_report_reads_the_survey_record(self):
        rspec = importlib.util.spec_from_file_location("report_mother", STEPS / "report.py")
        report = importlib.util.module_from_spec(rspec)
        rspec.loader.exec_module(report)
        data, _ = mother.collect(dsm()[0])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(report.mother_lines(d), ["mother: not surveyed this pass."])
            (Path(d) / "survey").mkdir()
            (Path(d) / "survey" / "mother.json").write_text(json.dumps(
                dict(data, findings=[{"text": "x", "issue": 5}])))
            out = report.mother_lines(d)
        self.assertTrue(out[0].startswith("mother (DSM"))
        self.assertIn("/issues/5)", "\n".join(out))


if __name__ == "__main__":
    unittest.main()
