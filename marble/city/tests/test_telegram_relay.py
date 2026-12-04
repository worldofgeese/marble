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
        def send(token, text, silent, **_kwargs):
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


class RichFormattingTest(unittest.TestCase):
    def test_model_switch_uses_collapsible_table_and_rich_html(self):
        subj = "Marble: passes moved to Marble free combo on the OmniRoute gateway"
        body = (
            "Pass gcg-36865 runs on omniroute/marble-free, a free model on the OmniRoute gateway. "
            "What the pick found: "
            "omniroute/groq/openai/gpt-oss-120b: cannot serve a session: takes at most 8000 prompt tokens. "
            "opencode/seaglass-alpha-free: no answer within 60s. "
            "One limit covers every free model of OpenCode Zen, so the pick skips the others. "
            "When DeepSeek on OpenCode Zen answers again, passes go back to it."
        )
        rich, plain, silent, effect = relay.rich_of(mail("gm-sw", subject=subj, body=body))
        self.assertFalse(silent)
        self.assertIsNone(effect)
        self.assertIn("<h3>🔄 Marble", rich)
        self.assertIn("<mark>Marble free combo", rich)
        self.assertIn("<details><summary>🧪 Why 1 other free model(s) were skipped (+1 below session floor)</summary>", rich)
        self.assertIn("<table bordered striped compact>", rich)
        self.assertIn("1 catalog model(s) permanently below OpenCode", rich)
        self.assertIn("When DeepSeek on OpenCode Zen answers again", rich)
        self.assertIn("<footer>", rich)

    def test_pass_report_rich_html_includes_checkboxes_button_and_party_effect(self):
        body = "\n".join([
            "Pass gcg-36865 on opencode/deepseek-v4.1-flash-free: https://marble.hound-celsius.ts.net/city/marble/runs/gcg-36865",
            "",
            "Changes:",
            "- docs: Fix tags. Commit https://paphos/commit/abcdef123456. Settle: healthy.",
            "  Plan: Keep AGENTS.md accurate.",
            "",
            "Restore test: ok, 7 dumps restored.",
        ])
        rich, plain, silent, effect = relay.rich_of(
            mail("gm-ok", subject="[silent] Marble: Report for pass gcg-36865", body=body)
        )
        self.assertTrue(silent)
        self.assertEqual(effect, relay.EFFECT_PARTY)
        self.assertIn("<h3>🚀 Marble", rich)
        self.assertIn('<input type="checkbox" checked>', rich)
        self.assertIn('<tg-button type="url" style="primary"', rich)
        self.assertIn("💾 <b>Backups</b>", rich)

    def test_send_falls_back_to_send_message_when_rich_fails(self):
        import urllib.error
        calls = []
        def fake_post(token, method, body_dict):
            calls.append((method, body_dict))
            if method == "sendRichMessage":
                raise urllib.error.HTTPError("https://api.telegram.org/x", 400, "Bad Request", {}, None)
            return True
        with mock.patch.object(relay, "_post_telegram", fake_post):
            self.assertTrue(relay.send("tok", "Marble: hi", False, rich_html="<p>hi</p>"))
        self.assertEqual([c[0] for c in calls], ["sendRichMessage", "sendMessage"])

