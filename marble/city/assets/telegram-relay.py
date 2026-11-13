#!/usr/bin/env python3
"""Marble's relay: send unread `human` mail to Tao on Telegram.

Spec: Forgejo issue #27, "Messages" (decided in issue #9). The
telegram-relay exec order runs this every 5 minutes, with no model. Each
unread mail in the `human` mailbox becomes one sendMessage to chat
488228716 through @mother6000bot, and is marked read only after Telegram
accepts it. The relay never polls the bot. If Telegram is down, the mail
waits for the next run; a crash between sending and marking can send one
message twice.

A mail whose subject starts with "[silent]" is sent without sound
(disable_notification). Everything else makes a sound, Gas City's own
escalations included. Every message starts with "Marble:".
"""
import json
import subprocess
import sys
import urllib.error
import urllib.request

CHAT_ID = "488228716"
TOKEN_FILE = "/run/secrets/factory_telegram_bot_token"
SILENT = "[silent]"
PREFIX = "Marble:"
LIMIT = 4096  # Telegram's maximum message length


def gc(*args):
    return subprocess.run(["gc", *args], check=True, capture_output=True, text=True).stdout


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
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response).get("ok") is True


def main():
    with open(TOKEN_FILE, encoding="utf-8") as f:
        token = f.read().strip()
    failed = 0
    for mail in unread_human_mail():
        mail_id = mail.get("id")
        text, silent = text_of(mail)
        try:
            ok = send(token, text, silent)
        except (urllib.error.URLError, OSError, ValueError) as e:
            # Never print the request URL: it carries the bot token.
            reason = getattr(e, "code", None) or type(e).__name__
            print(f"telegram-relay: {mail_id} not sent ({reason}). It waits for the next run", file=sys.stderr)
            failed += 1
            continue
        if not ok:
            print(f"telegram-relay: {mail_id} refused by Telegram. It waits for the next run", file=sys.stderr)
            failed += 1
            continue
        gc("mail", "mark-read", mail_id)
        print(f"telegram-relay: sent {mail_id} ({'silent' if silent else 'loud'})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
