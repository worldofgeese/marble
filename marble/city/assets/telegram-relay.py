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



def _friendly_model(raw):
    raw = (raw or "").strip()
    if not raw or raw == "no model":
        return "no model"
    slug = raw.rsplit("/", 1)[-1]
    return slug.replace("-", " ").title()


def _parse_changes(block_lines):
    """Split the Changes: section into (did_items, skipped_or_undone_items)."""
    entries = []
    cur = None
    for line in block_lines:
        if line.startswith("- "):
            if cur:
                entries.append(cur)
            cur = {"head": line[2:].strip(), "plan": []}
        elif cur is not None and line.strip():
            s = line.strip()
            if s.startswith("Plan:"):
                s = s[5:].strip()
            cur["plan"].append(s)
    if cur:
        entries.append(cur)

    did, not_done = [], []
    for e in entries:
        head = e["head"]
        plan = " ".join(e["plan"]).strip()
        if head.lower() == "none":
            continue
        if head.startswith("Not deployed:"):
            reason = head[len("Not deployed:"):].strip()
            if "No new factory image to rehearse" in reason:
                continue  # routine no-op, don't clutter the chat
            not_done.append((reason, plan))
        elif "Undone in " in head:
            not_done.append((head, plan))
        else:
            did.append((head, plan))
    return did, not_done


def _first_sentence(text, limit=180):
    text = " ".join((text or "").split())
    if not text:
        return ""
    for sep in (". ", "! ", "? "):
        idx = text.find(sep)
        if 0 < idx <= limit:
            return text[: idx + 1]
    return text if len(text) <= limit else text[: limit - 1] + "…"


def conversational_report(subject, body):
    """Turn Marble's structured pass report into a warm, conversational Telegram chat message."""
    if not (subject.startswith("Marble: Report for pass ") or subject.startswith("Marble: Report for request ")
            or subject.startswith("Report for pass ") or subject.startswith("Report for request ")):
        return None

    lines = body.splitlines()
    pass_id, model, run_url, request_line = "", "", "", ""
    changes_lines = []
    in_changes = False
    failed_text = ""
    preexisting = ""
    stalled = ""
    claims = ""
    restore = ""
    new_issues = ""
    self_filed = ""
    findings = []

    for line in lines:
        s = line.strip()
        if s.startswith("Pass ") and ": http" in s:
            head, _, url = s.rpartition(": ")
            run_url = url.strip()
            parts = head.split(" on ", 1)
            pass_id = parts[0].replace("Pass ", "").strip()
            model = parts[1].strip() if len(parts) > 1 else ""
            in_changes = False
            continue
        if s.startswith("Request ") and not request_line:
            request_line = s
            continue
        if s == "Changes:":
            in_changes = True
            continue
        if in_changes:
            if not s:
                in_changes = False
            else:
                changes_lines.append(line)
            continue
        if s.startswith("Failed: "):
            failed_text = s[len("Failed: "):].strip()
        elif s.startswith("Already failed before the pass began"):
            preexisting = s
        elif s.startswith("The model stopped answering"):
            stalled = s
        elif s.startswith("Left alone as another agent's claim:"):
            claims = s
        elif s.startswith("Restore test:"):
            restore = s[len("Restore test:"):].strip()
        elif s.startswith("New log patterns:"):
            new_issues = s[len("New log patterns:"):].strip()
        elif s.startswith("Self-filed requests:"):
            self_filed = s[len("Self-filed requests:"):].strip()
        elif s.startswith("- Findings:"):
            val = s[len("- Findings:"):].strip()
            if val and val.lower() != "none.":
                findings.append(val)

    did, not_done = _parse_changes(changes_lines)

    out = []
    opener = f"Marble: Hey Tao — I just wrapped up pass {pass_id}"
    if model:
        opener += f" (using {_friendly_model(model)})"
    opener += "."
    if request_line:
        opener += f" {request_line}"
    out.append(opener)

    # 1. What I did and why
    if did:
        bits = ["Here's what I did and why:"]
        for head, plan in did:
            why = _first_sentence(plan)
            bits.append(f"• {head}" + (f" — {why}" if why else ""))
        out.append("\n".join(bits))
    else:
        out.append("I didn't ship any changes this pass.")

    # 2. What I didn't do / rolled back and why
    skipped_bits = []
    for head, plan in not_done:
        why = _first_sentence(plan)
        skipped_bits.append(f"• {head}" + (f" ({why})" if why else ""))
    if claims:
        skipped_bits.append(f"• {claims}")
    if preexisting:
        skipped_bits.append(f"• {preexisting}")
    if skipped_bits:
        out.append("Here's what I skipped or rolled back and why:\n" + "\n".join(skipped_bits))

    # 3. Where I need your help
    help_bits = []
    if failed_text:
        help_bits.append(f"• A step failed: {failed_text}")
    if stalled:
        help_bits.append(f"• {stalled}")
    for f in findings:
        help_bits.append(f"• Host/archive finding: {f}")
    if help_bits:
        out.append("Here's where I could use your help:\n" + "\n".join(help_bits))
    else:
        out.append("Nothing needs your help right now — everything else looks healthy.")

    # 4. Brief health & follow-up pulse + run link
    pulse = []
    if restore:
        pulse.append(f"Backups: {restore}")
    if self_filed:
        pulse.append(f"I filed {self_filed.split(' ', 1)[0]} follow-up request(s) for myself.")
    if new_issues:
        count = len([x for x in new_issues.rstrip(".").split(",") if x.strip()])
        pulse.append(f"Logged {count} new log pattern issue(s) on Forgejo.")
    if pulse:
        out.append(" ".join(pulse))
    if run_url:
        out.append(f"Full details: {run_url}")

    return "\n\n".join(out)


def text_of(mail):
    subject = (mail.get("subject") or mail.get("title") or "").strip()
    body = (mail.get("body") or mail.get("message") or "").strip()
    silent = subject.startswith(SILENT)
    if silent:
        subject = subject[len(SILENT):].strip()
    conv = conversational_report(subject, body)
    text = conv if conv is not None else "\n\n".join(part for part in (subject, body) if part)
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
