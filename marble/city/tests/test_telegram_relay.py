"""assets/telegram-relay.py: one mail is one message, never two (bead
home-manager-832c.11.15; the order of mark-read and send is 832c.11.13).

The `human` mailbox is a fixture that remembers what was marked read, and the
relay runs against it twice, as the order does every 5 minutes. No gc, no
Telegram.
"""
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("telegram_relay_dup_test", ASSETS / "telegram-relay.py")
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)


class Mailbox:
    def __init__(self, *mail, fail=()):
        self.mail = {m["id"]: dict(m) for m in mail}
        self.fail = set(fail)

    def gc(self, *args):
        if args[:2] == ("mail", "inbox"):
            return json.dumps(list(self.mail.values()))
        verb, mail_id = args[1], args[2]
        if verb in self.fail:
            raise subprocess.CalledProcessError(1, ["gc", *args], stderr="store busy")
        self.mail[mail_id]["read"] = verb == "mark-read"
        return ""


def mail(mail_id, subject="hello", body="world", read=False):
    return {"id": mail_id, "subject": subject, "body": body, "read": read}


class NoDuplicate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = Path(tmp.name) / "token"
        self.token.write_text("not-a-real-token\n")
        self.sent = []

    def run_relay(self, box, accept=lambda text: True):
        def send(token, text, silent):
            self.sent.append((text, silent))
            return accept(text)
        with mock.patch.object(relay, "gc", box.gc), mock.patch.object(relay, "send", send), \
                mock.patch.object(relay, "TOKEN_FILE", str(self.token)), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return relay.main()

    def test_a_sent_mail_is_not_sent_again_on_the_next_run(self):
        box = Mailbox(mail("gm-1"), mail("gm-2", subject="[silent] quiet"))
        self.assertEqual(self.run_relay(box), 0)
        self.assertEqual(self.run_relay(box), 0)
        self.assertEqual(self.sent, [("Marble: hello\n\nworld", False), ("Marble: quiet\n\nworld", True)])

    def test_a_read_mail_is_never_sent(self):
        self.assertEqual(self.run_relay(Mailbox(mail("gm-1", read=True))), 0)
        self.assertEqual(self.sent, [])

    def test_a_mail_whose_mark_read_keeps_failing_is_never_sent(self):
        box = Mailbox(mail("gm-1"), fail={"mark-read"})
        for _ in range(3):
            self.assertEqual(self.run_relay(box), 1)
        self.assertEqual(self.sent, [])

    def test_a_refused_mail_is_sent_once_more_and_then_not_again(self):
        box = Mailbox(mail("gm-1"))
        answers = iter([False, True])
        self.run_relay(box, accept=lambda text: next(answers))
        self.run_relay(box, accept=lambda text: next(answers))
        self.run_relay(box)
        self.assertEqual(len(self.sent), 2)

    def test_a_refused_mail_that_cannot_be_put_back_is_not_resent(self):
        box = Mailbox(mail("gm-1"), fail={"mark-unread"})
        self.assertEqual(self.run_relay(box, accept=lambda text: False), 1)
        self.run_relay(box)
        self.assertEqual(len(self.sent), 1)


class Text(unittest.TestCase):
    def test_prefix_silence_and_length(self):
        self.assertEqual(relay.text_of(mail("x", subject="Marble: hi", body="")), ("Marble: hi", False))
        text, silent = relay.text_of(mail("x", subject="[silent]", body="y" * 5000))
        self.assertTrue(silent)
        self.assertEqual(len(text), relay.LIMIT)
        self.assertTrue(text.startswith("Marble: y") and text.endswith("…"))

    def test_a_failure_never_names_the_url(self):
        import urllib.error
        e = urllib.error.URLError("https://api.telegram.org/botSECRET/sendMessage")
        self.assertNotIn("SECRET", relay.failure(e))


if __name__ == "__main__":
    unittest.main()


class ConversationalReportTest(unittest.TestCase):
    def test_pass_report_renders_conversational_sections(self):
        body = "\n".join([
            "Pass gcg-30700 on opencode/seaglass-alpha-free: https://marble.hound-celsius.ts.net/city/marble/runs/gcg-30700",
            "",
            "Changes:",
            "- Not deployed: No new factory image to rehearse (factory-build built none).",
            "- docs: Correct stale tags. Commit https://paphos/commit/abc. Settle: healthy.",
            "  Plan: Update AGENTS.md so the doc matches the bundle.",
            "- Not deployed: Fix cloudflared health check: not deployed: removes a health check.",
            "  Plan: cloudflared has no shell.",
            "",
            "Failed: verify: Unhealthy containers: cloudflared.",
            "",
            "Restore test: ok, 7 dumps restored on 2026-12-04 04:21 UTC (1 h old).",
            "",
            "paphos (Forgejo 17.0.2):",
            "- Findings: marble-jsonl-archive has had no backup commit for 12 hours.",
        ])
        text, silent = relay.text_of(mail("gm-rep", subject="[silent] Marble: Report for pass gcg-30700", body=body))
        self.assertTrue(silent)
        self.assertTrue(text.startswith("Marble: Hey Tao"))
        self.assertIn("Here's what I did and why:", text)
        self.assertIn("Correct stale tags", text)
        self.assertIn("Here's what I skipped or rolled back and why:", text)
        self.assertIn("Fix cloudflared health check", text)
        self.assertIn("Here's where I could use your help:", text)
        self.assertIn("Unhealthy containers: cloudflared", text)
        self.assertIn("marble-jsonl-archive", text)
        self.assertIn("https://marble.hound-celsius.ts.net/city/marble/runs/gcg-30700", text)
        self.assertNotIn("No new factory image to rehearse", text)
