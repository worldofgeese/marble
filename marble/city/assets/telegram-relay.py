#!/usr/bin/env python3
"""Marble's relay: send unread `human` mail to Tao on Telegram.

Spec: Forgejo issue #27, "Messages" (decided in issue #9). The
telegram-relay exec order runs this every 5 minutes, with no model. Each
unread mail in the `human` mailbox becomes one sendMessage to chat
488228716 through @mother6000bot, and is marked read only after Telegram
accepts it. The relay never polls the bot.

A mail is marked read before it is sent, and marked unread again when Telegram
does not take it, so it waits for the next run (bead home-manager-832c.11.13).
Sending first and marking after sent the message again on every run while
`gc mail mark-read` failed. Now a mark-read that fails sends nothing; the cost
is the other way round: a mail Telegram refused and that cannot be marked
unread is not resent, and the relay says so on stderr (the mail itself stays
in the `human` mailbox). Every call is bounded, and all of them together fit
the order's 120 s (workflows.deadline).

A mail whose subject starts with "[silent]" is sent without sound
(disable_notification). Everything else makes a sound, Gas City's own
escalations included. Every message starts with "Marble:".
"""
import json
import subprocess
import sys
import urllib.error
import urllib.request

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import budget, deadline  # noqa: E402

CHAT_ID = "488228716"
TOKEN_FILE = "/run/secrets/factory_telegram_bot_token"
SILENT = "[silent]"
PREFIX = "Marble:"
LIMIT = 4096  # Telegram's maximum message length
ORDER_TIMEOUT = 120  # orders/telegram-relay.toml timeout
GC_TIMEOUT = 20  # one gc mail call
SEND_TIMEOUT = 30  # one sendMessage


def gc(*args):
    return subprocess.run(["gc", *args], check=True, capture_output=True, text=True,
                          timeout=budget(GC_TIMEOUT)).stdout


def failure(e):
    """A short reason, never the request URL: that carries the bot token."""
    if isinstance(e, subprocess.TimeoutExpired):
        return f"no answer within {e.timeout:.0f} s"
    return str(getattr(e, "code", None) or getattr(e, "returncode", None) or type(e).__name__)


def unread_human_mail():
    out = gc("mail", "inbox", "human", "--json").strip()
    data = json.loads(out) if out else []
    if isinstance(data, dict):
        data = data.get("messages") or data.get("items") or []
    return [m for m in data if not m.get("read")]


def text_of(mail):
    subject = (mail.get("subject") or mail.get("title") or "").strip()
    body = (mail.get("body") or mail.get("message") or "").strip()
    silent = subject.startswith(SILENT)
    if silent:
        subject = subject[len(SILENT):].strip()
    text = "\n\n".join(part for part in (subject, body) if part)
    if not text.startswith(PREFIX):
        text = f"{PREFIX} {text}"
    if len(text) > LIMIT:
        text = text[: LIMIT - 1] + "…"
    return text, silent


def send(token, text, silent):
    payload = json.dumps({
        "chat_id": CHAT_ID,
        "text": text,
        "disable_notification": silent,
        "link_preview_options": {"is_disabled": True},
    }).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=budget(SEND_TIMEOUT)) as response:
        return json.load(response).get("ok") is True


def main():
    with open(TOKEN_FILE, encoding="utf-8") as f:
        token = f.read().strip()
    failed = 0
    for mail in unread_human_mail():
        mail_id = mail.get("id")
        text, silent = text_of(mail)
        try:
            gc("mail", "mark-read", mail_id)
        except (subprocess.SubprocessError, OSError) as e:
            print(f"telegram-relay: {mail_id} not sent: it cannot be marked read ({failure(e)}). "
                  "It waits for the next run", file=sys.stderr)
            failed += 1
            continue
        try:
            ok = send(token, text, silent)
            reason = "refused by Telegram"
        except (urllib.error.URLError, OSError, ValueError) as e:  # TimeoutError is an OSError
            ok, reason = False, f"not sent ({failure(e)})"
        if ok:
            print(f"telegram-relay: sent {mail_id} ({'silent' if silent else 'loud'})")
            continue
        failed += 1
        try:
            gc("mail", "mark-unread", mail_id)
            print(f"telegram-relay: {mail_id} {reason}. It waits for the next run", file=sys.stderr)
        except (subprocess.SubprocessError, OSError) as e:
            print(f"telegram-relay: {mail_id} {reason} and cannot be marked unread ({failure(e)}): "
                  "it is not resent; read it with gc mail read", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
