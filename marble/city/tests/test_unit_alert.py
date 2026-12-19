#!/usr/bin/env python3
"""Tests for marble/unit-alert.py and its OnFailure= wiring (bead
home-manager-832c.8.9.1, ticket #1105): a failed user service wakes Marble
with homelab.fault, and Tao hears after Marble's 30 minutes, at once when the
city does not take the fault. The alert quotes the checkpoint's own error
line, not swamp's "Command exited with code 1". The journal fixture is the forced failure of 2026-12-01 07:00:44
UTC (invocation c59deccd...), cut down. No call reaches systemd, podman or
Telegram.
"""
import importlib.util
import json
import subprocess
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("unit_alert", REPO / "marble" / "unit-alert.py")
alert = importlib.util.module_from_spec(spec)
spec.loader.exec_module(alert)

UNIT = "mother-recovery-checkpoint.service"
INVOCATION = "c59deccd0f2a4c1b9e7d6a5b4c3d2e1f"
ERROR = ('{"status": "failed", "error_type": "CheckpointError", '
         '"message": "The backup configuration differs from its approved binding"}')
SHOW = ("Result=exit-code\nExecMainStatus=1\nInvocationID=" + INVOCATION + "\n"
        "Transient=no\nActiveState=failed\n"
        "Environment=SWAMP_REPO_DIR=/home/x/swamp \"PATH=/a:/b\" ALERT_JOURNAL_TAG=mother-checkpoint\n")
JOURNAL = [
    {"SYSLOG_IDENTIFIER": "systemd", "MESSAGE": "Starting mother-recovery-checkpoint.service..."},
    {"SYSLOG_IDENTIFIER": "mother-checkpoint", "MESSAGE": ERROR},
    {"SYSLOG_IDENTIFIER": "swamp", "MESSAGE": "{"},
    {"SYSLOG_IDENTIFIER": "swamp", "MESSAGE": '  "error": "Command exited with code 1",'},
    {"SYSLOG_IDENTIFIER": "swamp", "MESSAGE": "}"},
    {"SYSLOG_IDENTIFIER": "systemd", "MESSAGE": "mother-recovery-checkpoint.service: Failed with result 'exit-code'."},
]


class FakeHost:
    """Answers the calls unit-alert makes; records them. By default the city
    does not take the fault, so the alert goes at once as it did before #1105."""

    def __init__(self, journal=JOURNAL, show=SHOW, relay_ok=True, city_takes=False, updates=(),
                 later_show=None):
        self.journal, self.show, self.relay_ok, self.calls = journal, show, relay_ok, []
        self.city_takes, self.updates, self.later_show = city_takes, list(updates), later_show
        self.shows = 0

    def __call__(self, *args, timeout=60):
        self.calls.append(args)
        if args[:3] == ("systemctl", "--user", "show"):
            self.shows += 1
            return self.later_show if self.later_show and self.shows > 1 else self.show
        if args[0] == "journalctl":
            self.assert_invocation(args)
            return "\n".join(json.dumps(e) for e in self.journal)
        if args[:2] == ("podman", "exec") and args[5:8] == ("gc", "event", "emit"):
            if not self.city_takes:
                raise RuntimeError("podman exec exited 125")
            return ""
        if args[:2] == ("podman", "exec") and args[5:7] == ("gc", "events"):
            fault = args[args.index("--payload-match") + 1].split("=", 1)[1]
            return "\n".join(json.dumps({"type": "homelab.fault.update", "payload": {"fault": fault, **u}})
                             for u in self.updates)
        if args[:2] == ("podman", "exec"):
            if not self.relay_ok:
                raise RuntimeError("podman exec exited 125")
            return ""
        if args[:3] == ("podman", "secret", "inspect"):
            return "TOKEN\n"
        raise AssertionError(f"unexpected call {args}")

    @staticmethod
    def assert_invocation(args):
        assert f"_SYSTEMD_INVOCATION_ID={INVOCATION}" in args, args

    def mails(self):
        return [c for c in self.calls if c[:2] == ("podman", "exec") and c[5:7] == ("gc", "mail")]

    def events(self, kind):
        return [c for c in self.calls if c[5:8] == ("gc", "event", "emit") and c[8] == kind]


class Clock:
    """A clock that moves only when the alert sleeps."""

    def __init__(self):
        self.now, self.slept = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Wiring(unittest.TestCase):
    def test_checkpoint_unit_alerts_on_failure_with_its_journal_tag(self):
        text = (REPO / "systemd" / "user" / UNIT).read_text()
        self.assertRegex(text, r"(?m)^OnFailure=fleet-alert@%n\.service$")
        self.assertRegex(text, r"(?m)^Environment=ALERT_JOURNAL_TAG=mother-checkpoint$")

    def test_the_tag_is_the_one_the_checkpoint_writes(self):
        runner = (REPO / "fleet-maintenance" / "mother_checkpoint.py")
        if runner.exists():  # moved here by bead home-manager-832c.8.9.2
            self.assertIn('syslog.openlog("mother-checkpoint"', runner.read_text())

    def test_alert_template_runs_the_pinned_script_with_the_instance(self):
        text = (REPO / "systemd" / "user" / "fleet-alert@.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 %h/.local/share/openclaw-host/current/marble/unit-alert.py %i",
                      text)
        self.assertRegex(text, r"(?m)^Type=oneshot$")
        self.assertNotRegex(text, r"(?m)^OnFailure=")  # an alert that fails must not alert again

    def test_every_user_service_alerts_and_the_alert_is_exempt(self):
        users = REPO / "systemd" / "user"
        wide = (users / "service.d" / "10-fleet-alert.conf").read_text()
        self.assertRegex(wide, r"(?m)^\[Unit\]$")
        self.assertRegex(wide, r"(?m)^OnFailure=fleet-alert@%n\.service$")
        # The same file name in the template's own drop-in directory replaces
        # the type-wide file, and the empty OnFailure= clears the list.
        exempt = (users / "fleet-alert@.service.d" / "10-fleet-alert.conf").read_text()
        self.assertRegex(exempt, r"(?m)^OnFailure=$")
        self.assertNotRegex(exempt, r"(?m)^OnFailure=\S")

    def test_the_alert_has_time_for_marble_and_every_send_round(self):
        text = (REPO / "systemd" / "user" / "fleet-alert@.service").read_text()
        minutes = int(re.search(r"(?m)^TimeoutStartSec=(\d+)min$", text).group(1))
        worst = alert.WINDOW + alert.POLL + 3 * alert.EVENT_TIMEOUT + alert.SEND_BUDGET + 5 * 60
        self.assertGreaterEqual(minutes * 60, worst)

    def test_checkpoint_timer_keeps_its_schedule(self):
        text = (REPO / "systemd" / "user" / "mother-recovery-checkpoint.timer").read_text()
        self.assertRegex(text, r"(?m)^OnCalendar=\*-\*-\* 00:30:00 UTC$")


class Alert(unittest.TestCase):
    def run_alert(self, host, clock=None):
        clock = clock or Clock()
        with patch.object(alert, "run", host), patch.object(alert.time, "sleep", lambda s: None), \
                patch.object(alert.socket, "gethostname", lambda: "loving-kypris"), patch("sys.stdout"):
            return alert.main(["unit-alert.py", UNIT], sleep=clock.sleep, clock=clock)

    def test_quotes_the_checkpoint_error_not_swamps_exit_line(self):
        host = FakeHost()
        self.assertEqual(self.run_alert(host), 0)
        [mail] = host.mails()
        self.assertEqual(mail[:9], ("podman", "exec", "-w", "/srv/marble/city", "marble",
                                    "gc", "mail", "send", "human"))
        subject = mail[mail.index("-s") + 1]
        body = mail[mail.index("-m") + 1]
        self.assertEqual(subject, f"Marble: loving-kypris: {UNIT} failed")
        self.assertIn(ERROR, body)
        self.assertIn("Result: exit-code, exit status 1.", body)
        self.assertNotIn("Command exited with code 1", body)
        self.assertIn(f"journalctl --user -u {UNIT} -t mother-checkpoint", body)
        dedup = mail[mail.index("--dedup") + 1]
        self.assertEqual(dedup, "fleet-alert-mother-recovery-checkpoint-service-c59deccd0f2a")

    def test_without_a_tag_quotes_the_last_lines_systemd_did_not_write(self):
        host = FakeHost(show=SHOW.replace(" ALERT_JOURNAL_TAG=mother-checkpoint", ""))
        self.assertEqual(self.run_alert(host), 0)
        body = host.mails()[0][host.mails()[0].index("-m") + 1]
        self.assertIn("Command exited with code 1", body)
        self.assertNotIn("Starting mother-recovery-checkpoint", body)

    def test_a_tagged_line_not_yet_flushed_is_waited_for(self):
        host = FakeHost()
        reads = iter([JOURNAL[:1], JOURNAL])
        original = host.__call__

        def flaky(*args, timeout=60):
            if args[0] == "journalctl":
                host.calls.append(args)
                return "\n".join(json.dumps(e) for e in next(reads))
            return original(*args, timeout=timeout)
        with patch.object(alert, "run", flaky), patch.object(alert.time, "sleep", lambda s: None), \
                patch.object(alert.socket, "gethostname", lambda: "loving-kypris"), patch("sys.stdout"):
            self.assertEqual(alert.main(["unit-alert.py", UNIT]), 0)
        self.assertIn(ERROR, host.mails()[0][host.mails()[0].index("-m") + 1])

    def test_no_tagged_line_at_all_falls_back_to_the_runs_last_lines(self):
        host = FakeHost(journal=[e for e in JOURNAL if e["SYSLOG_IDENTIFIER"] != "mother-checkpoint"])
        self.assertEqual(self.run_alert(host), 0)
        self.assertIn("Command exited with code 1", host.mails()[0][host.mails()[0].index("-m") + 1])

    def test_relay_down_sends_straight_to_telegram_without_printing_the_token(self):
        host = FakeHost(relay_ok=False)
        sent = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        def urlopen(request, timeout):
            sent.append((request.full_url, json.loads(request.data)))
            return Response()
        with patch.object(alert.urllib.request, "urlopen", urlopen), \
                patch("sys.stderr") as err:
            with patch.object(alert.socket, "gethostname", lambda: "loving-kypris"), \
                    patch("sys.stdout") as out, patch.object(alert, "run", host):
                self.assertEqual(alert.main(["unit-alert.py", UNIT]), 0)
        [(url, payload)] = sent
        self.assertEqual(url, "https://api.telegram.org/botTOKEN/sendMessage")
        self.assertEqual(payload["chat_id"], "488228716")
        self.assertIn(ERROR, payload["text"])
        printed = "".join(str(c) for c in err.write.call_args_list + out.write.call_args_list)
        self.assertNotIn("TOKEN", printed)

    def test_nothing_took_it_fails_so_the_alert_unit_shows_failed(self):
        host = FakeHost(relay_ok=False)

        def urlopen(request, timeout):
            raise alert.urllib.error.URLError("down")
        with patch.object(alert.urllib.request, "urlopen", urlopen), patch("sys.stderr"):
            self.assertEqual(self.run_alert(host), 1)

    def test_a_relay_that_timed_out_is_asked_again_with_the_same_key(self):
        # bead home-manager-832c.17: Podman stalled, the exec timed out after gc had
        # queued the mail; the next round's --dedup send finds it and succeeds.
        host = FakeHost()
        answers = [subprocess.TimeoutExpired("podman", 60), None]

        def stalled(*args, timeout=60):
            if args[5:7] == ("gc", "mail"):
                host.calls.append(args)
                answer = answers.pop(0)
                if answer:
                    raise answer
                return ""
            return host(*args, timeout=timeout)
        with patch("sys.stderr"):
            self.assertEqual(self.run_alert(stalled), 0)
        first, second = host.mails()
        self.assertEqual(first[first.index("--dedup") + 1], second[second.index("--dedup") + 1])
        self.assertFalse([c for c in host.calls if c[:3] == ("podman", "secret", "inspect")])

    def test_a_relay_that_never_answers_goes_to_telegram_on_the_last_round(self):
        host = FakeHost()
        sent = []

        def stalled(*args, timeout=60):
            if args[5:7] == ("gc", "mail"):
                host.calls.append(args)
                raise subprocess.TimeoutExpired("podman", 60)
            return host(*args, timeout=timeout)

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        def urlopen(request, timeout):
            sent.append(request.full_url)
            return Response()
        with patch.object(alert.urllib.request, "urlopen", urlopen), patch("sys.stderr"):
            self.assertEqual(self.run_alert(stalled), 0)
        self.assertEqual(len(host.mails()), alert.SEND_TRIES)
        self.assertEqual(len(sent), 1)

    def test_long_output_keeps_the_end(self):
        lines = [f"line {i} " + "x" * 80 for i in range(200)]
        subject, body = alert.message(UNIT, {"result": "exit-code", "status": "1", "invocation": "i", "tag": ""},
                                      lines, "h")
        self.assertIn("line 199", body)
        self.assertLess(len(body), alert.LIMIT + 200)

    def test_unreadable_state_still_alerts(self):
        def broken(*args, timeout=60):
            if args[0] in ("systemctl", "journalctl"):
                raise RuntimeError("systemctl --user show exited 1")
            if args[5:8] == ("gc", "event", "emit"):
                raise RuntimeError("podman exec exited 125")
            return ""
        calls = []

        def record(*args, timeout=60):
            calls.append(args)
            return broken(*args, timeout=timeout)
        with patch.object(alert, "run", record), patch.object(alert.socket, "gethostname", lambda: "k"), \
                patch("sys.stdout"):
            self.assertEqual(alert.main(["unit-alert.py", UNIT]), 0)
        [mail] = [c for c in calls if c[5:7] == ("gc", "mail")]
        self.assertIn("cannot read the unit's state or journal", mail[mail.index("-m") + 1])
        self.assertTrue(re.match(r"fleet-alert-mother-recovery-checkpoint-service-\d+$",
                                 mail[mail.index("--dedup") + 1]))


class Wakeup(unittest.TestCase):
    """ticket #1105: Marble hears first and has WINDOW to fix or explain."""

    run_alert = Alert.run_alert

    def body(self, mail):
        return mail[mail.index("-m") + 1]

    def subject(self, mail):
        return mail[mail.index("-s") + 1]

    def test_the_fault_names_the_unit_the_run_and_the_journal(self):
        host = FakeHost(city_takes=True, updates=[{"state": "fixed", "note": "restarted it"}])
        self.assertEqual(self.run_alert(host), 0)
        [fault] = host.events("homelab.fault")
        self.assertEqual(fault[fault.index("--subject") + 1], f"loving-kypris/{UNIT}")
        payload = json.loads(fault[fault.index("--payload") + 1])
        self.assertEqual(payload["fault"], "fleet-alert-mother-recovery-checkpoint-service-c59deccd0f2a")
        self.assertEqual(payload["kind"], "unit-failed")
        self.assertEqual(payload["deadline_minutes"], 30)
        self.assertIn(ERROR, payload["alert"])

    def test_a_fix_sends_a_silent_note_with_what_marble_did(self):
        host = FakeHost(city_takes=True, updates=[{"state": "working", "note": "looking"},
                                                  {"state": "fixed", "note": "restarted the binding"}],
                        later_show=SHOW.replace(INVOCATION, "f" * 32).replace("ActiveState=failed",
                                                                               "ActiveState=active"))
        self.assertEqual(self.run_alert(host), 0)
        [mail] = host.mails()
        self.assertEqual(self.subject(mail), f"[silent] Marble: loving-kypris: {UNIT} failed; Marble fixed it")
        self.assertIn("- restarted the binding", self.body(mail))
        self.assertEqual(mail[mail.index("--dedup") + 1],
                         "fleet-alert-mother-recovery-checkpoint-service-c59deccd0f2a-fixed")
        self.assertFalse(host.events("homelab.fault.escalated"))

    def test_a_fix_the_unit_does_not_show_is_not_silent(self):
        host = FakeHost(city_takes=True, updates=[{"state": "fixed", "note": "restarted it"}])
        self.assertEqual(self.run_alert(host), 0)
        [mail] = host.mails()
        self.assertEqual(self.subject(mail), f"Marble: loving-kypris: {UNIT} failed; "
                                             "Marble says it fixed it, but it still shows failed")

    def test_an_explanation_is_not_silent(self):
        host = FakeHost(city_takes=True, updates=[{"state": "explained", "note": "needs Tao's key"}])
        self.assertEqual(self.run_alert(host), 0)
        [mail] = host.mails()
        self.assertEqual(self.subject(mail), f"Marble: loving-kypris: {UNIT} failed; Marble explained it")
        self.assertIn("needs Tao's key", self.body(mail))

    def test_a_unit_that_runs_again_healthy_sends_nothing(self):
        later = SHOW.replace(INVOCATION, "f" * 32).replace("ActiveState=failed", "ActiveState=active")
        host = FakeHost(city_takes=True, later_show=later)
        clock = Clock()
        self.assertEqual(self.run_alert(host, clock), 0)
        self.assertFalse(host.mails())
        self.assertGreaterEqual(clock.now, alert.STABLE)
        self.assertLess(clock.now, alert.WINDOW)

    def test_a_oneshot_that_succeeds_again_sends_nothing_at_once(self):
        later = SHOW.replace(INVOCATION, "f" * 32).replace("ActiveState=failed", "ActiveState=inactive") \
            .replace("Result=exit-code", "Result=success")
        host = FakeHost(city_takes=True, later_show=later)
        clock = Clock()
        self.assertEqual(self.run_alert(host, clock), 0)
        self.assertFalse(host.mails())
        self.assertEqual(clock.now, 0)

    def test_a_crash_loop_is_not_a_recovery(self):
        # Restart=always: each look finds a new run that is up for a moment.
        host = FakeHost(city_takes=True)
        runs = iter(range(10 ** 6))
        original = host.__call__

        def looping(*args, timeout=60):
            if args[:3] == ("systemctl", "--user", "show") and host.shows:
                host.calls.append(args)
                host.shows += 1
                return SHOW.replace(INVOCATION, f"{next(runs):032x}").replace("ActiveState=failed",
                                                                               "ActiveState=active")
            return original(*args, timeout=timeout)
        clock = Clock()
        self.assertEqual(self.run_alert(looping, clock), 0)
        self.assertEqual(len(host.mails()), 1)
        self.assertGreaterEqual(clock.now, alert.WINDOW)

    def test_the_same_failed_run_is_not_a_recovery(self):
        host = FakeHost(city_takes=True, later_show=SHOW.replace("ActiveState=failed", "ActiveState=active"))
        clock = Clock()
        self.assertEqual(self.run_alert(host, clock), 0)
        self.assertEqual(len(host.mails()), 1)
        self.assertGreaterEqual(clock.now, alert.WINDOW)

    def test_silence_for_the_window_sends_todays_alert_with_marbles_notes(self):
        host = FakeHost(city_takes=True, updates=[{"state": "working", "note": "checked the binding"}])
        clock = Clock()
        self.assertEqual(self.run_alert(host, clock), 0)
        [mail] = host.mails()
        self.assertEqual(self.subject(mail), f"Marble: loving-kypris: {UNIT} failed")
        body = self.body(mail)
        self.assertIn(ERROR, body)
        self.assertIn("Marble had 30 minutes", body)
        self.assertIn("- checked the binding", body)
        self.assertEqual(clock.now, alert.WINDOW)
        self.assertTrue(all(s <= alert.POLL for s in clock.slept))
        [escalated] = host.events("homelab.fault.escalated")
        self.assertTrue(json.loads(escalated[escalated.index("--payload") + 1])["told"])

    def test_a_city_that_refuses_the_fault_alerts_at_once(self):
        host = FakeHost(city_takes=False)
        clock = Clock()
        self.assertEqual(self.run_alert(host, clock), 0)
        self.assertEqual(clock.now, 0)
        self.assertIn("did not take the fault", self.body(host.mails()[0]))

    def test_a_transient_unit_sends_nothing(self):
        host = FakeHost(city_takes=True, show=SHOW.replace("Transient=no", "Transient=yes"))
        self.assertEqual(self.run_alert(host), 0)
        self.assertFalse(host.mails())
        self.assertFalse(host.events("homelab.fault"))

    def test_the_alert_itself_never_alerts(self):
        host = FakeHost(city_takes=True)
        with patch("sys.stdout"):
            self.assertEqual(alert.main(["unit-alert.py", "fleet-alert@x.service.service"]), 0)
        self.assertFalse(host.calls)

    def test_long_notes_keep_the_newest(self):
        notes = [f"note {i} " + "y" * 60 for i in range(100)]
        text = alert.said(notes)
        self.assertLessEqual(len(text), alert.NOTES)
        self.assertIn("note 99", text)


if __name__ == "__main__":
    unittest.main()
