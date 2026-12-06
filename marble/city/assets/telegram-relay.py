#!/usr/bin/env python3
"""Marble's relay: send unread `human` mail to Tao on Telegram.

Spec: Forgejo issue #27, "Messages" (decided in issue #9). The
telegram-relay exec order runs this every 5 minutes, with no model. Each
unread mail in the `human` mailbox becomes one rich message to chat
488228716 through @mother6000bot via Telegram Bot API 10.5 `sendRichMessage`
(with graceful fallback to `sendMessage`), and is marked read only after
Telegram accepts it. The relay never polls the bot.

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
import html
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import budget, deadline  # noqa: E402

CHAT_ID = "488228716"
TOKEN_FILE = "/run/secrets/factory_telegram_bot_token"
SILENT = "[silent]"
PREFIX = "Marble:"
LIMIT = 4096  # Telegram sendMessage maximum length
RICH_LIMIT = 32768  # Telegram sendRichMessage maximum UTF-8 length
ORDER_TIMEOUT = 120  # orders/telegram-relay.toml timeout
GC_TIMEOUT = 20  # one gc mail call
SEND_TIMEOUT = 30  # one Telegram API call
EFFECT_PARTY = "5046509860389126442"  # 🎉 celebration effect (private chats)

_URL_RE = re.compile(r"https?://[^\s<>()]+")
_CODE_TOKEN_RE = re.compile(
    r"(?<!\w)(?:gcg-\d+|ma-[a-z0-9]+|[a-z0-9_.-]+\.(?:service|timer|py|toml|json|sh|md)|"
    r"(?:opencode|omniroute)/[A-Za-z0-9_./@-]+)(?!\w)"
)


def gc(*args):
    cwd = None if os.environ.get("GC_CITY") else ("/srv/marble/city" if os.path.isdir("/srv/marble/city") else None)
    return subprocess.run(["gc", *args], check=True, capture_output=True, text=True,
                          cwd=cwd, timeout=budget(GC_TIMEOUT)).stdout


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


def _esc(text):
    return html.escape(str(text or ""), quote=True)


def _inline_html(text):
    """Escape text for Telegram Rich HTML and style inline code tokens and URLs."""
    raw = str(text or "")
    out = []
    pos = 0
    for m in _URL_RE.finditer(raw):
        out.append(_style_code(_esc(raw[pos:m.start()])))
        url = m.group(0).rstrip(".,);:")
        trail = m.group(0)[len(url):]
        label = url.rsplit("/", 1)[-1] or url
        if "/commit/" in url:
            label = f"commit {label[:9]}"
        elif "/issues/" in url:
            label = f"issue #{label}"
        elif "/runs/" in url:
            label = f"run {label}"
        out.append(f'<a href="{_esc(url)}">{_esc(label)}</a>{_esc(trail)}')
        pos = m.end()
    out.append(_style_code(_esc(raw[pos:])))
    return "".join(out)


def _style_code(escaped_text):
    return _CODE_TOKEN_RE.sub(lambda m: f"<code>{m.group(0)}</code>", escaped_text)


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


def _parse_pass_report(subject, body):
    """Extract structured sections from a pass/request report, or return None."""
    if not (subject.startswith("Marble: Report for pass ") or subject.startswith("Marble: Report for request ")
            or subject.startswith("Report for pass ") or subject.startswith("Report for request ")):
        return None

    lines = body.splitlines()
    data = {
        "pass_id": "", "model": "", "run_url": "", "request_line": "",
        "changes_lines": [], "failed_text": "", "preexisting": "",
        "stalled": "", "claims": "", "restore": "", "new_issues": "",
        "self_filed": "", "findings": [],
    }
    in_changes = False
    for line in lines:
        s = line.strip()
        if s.startswith("Pass ") and ": http" in s:
            head, _, url = s.rpartition(": ")
            data["run_url"] = url.strip()
            parts = head.split(" on ", 1)
            data["pass_id"] = parts[0].replace("Pass ", "").strip()
            data["model"] = parts[1].strip() if len(parts) > 1 else ""
            in_changes = False
            continue
        if s.startswith("Request ") and not data["request_line"]:
            data["request_line"] = s
            continue
        if s == "Changes:":
            in_changes = True
            continue
        if in_changes:
            if not s:
                in_changes = False
            else:
                data["changes_lines"].append(line)
            continue
        if s.startswith("Failed: "):
            data["failed_text"] = s[len("Failed: "):].strip()
        elif s.startswith("Already failed before the pass began"):
            data["preexisting"] = s
        elif s.startswith("The model stopped answering"):
            data["stalled"] = s
        elif s.startswith("Left alone as another agent's claim:"):
            data["claims"] = s
        elif s.startswith("Restore test:"):
            data["restore"] = s[len("Restore test:"):].strip()
        elif s.startswith("New log patterns:"):
            data["new_issues"] = s[len("New log patterns:"):].strip()
        elif s.startswith("Self-filed requests:"):
            data["self_filed"] = s[len("Self-filed requests:"):].strip()
        elif s.startswith("- Findings:"):
            val = s[len("- Findings:"):].strip()
            if val and val.lower() != "none.":
                data["findings"].append(val)

    did, not_done = _parse_changes(data["changes_lines"])
    data["did"] = did
    data["not_done"] = not_done
    return data


def conversational_report(subject, body):
    """Turn Marble's structured pass report into a warm, conversational plain-text message."""
    d = _parse_pass_report(subject, body)
    if d is None:
        return None

    out = []
    opener = f"Marble: Hey Tao — I just wrapped up pass {d['pass_id']}"
    if d["model"]:
        opener += f" (using {_friendly_model(d['model'])})"
    opener += "."
    if d["request_line"]:
        opener += f" {d['request_line']}"
    out.append(opener)

    if d["did"]:
        bits = ["Here's what I did and why:"]
        for head, plan in d["did"]:
            why = _first_sentence(plan)
            bits.append(f"• {head}" + (f" — {why}" if why else ""))
        out.append("\n".join(bits))
    else:
        out.append("I didn't ship any changes this pass.")

    skipped_bits = []
    for head, plan in d["not_done"]:
        why = _first_sentence(plan)
        skipped_bits.append(f"• {head}" + (f" ({why})" if why else ""))
    if d["claims"]:
        skipped_bits.append(f"• {d['claims']}")
    if d["preexisting"]:
        skipped_bits.append(f"• {d['preexisting']}")
    if skipped_bits:
        out.append("Here's what I skipped or rolled back and why:\n" + "\n".join(skipped_bits))

    help_bits = []
    if d["failed_text"]:
        help_bits.append(f"• A step failed: {d['failed_text']}")
    if d["stalled"]:
        help_bits.append(f"• {d['stalled']}")
    for f in d["findings"]:
        help_bits.append(f"• Host/archive finding: {f}")
    if help_bits:
        out.append("Here's where I could use your help:\n" + "\n".join(help_bits))
    else:
        out.append("Nothing needs your help right now — everything else looks healthy.")

    pulse = []
    if d["restore"]:
        pulse.append(f"Backups: {d['restore']}")
    if d["self_filed"]:
        pulse.append(f"I filed {d['self_filed'].split(' ', 1)[0]} follow-up request(s) for myself.")
    if d["new_issues"]:
        count = len([x for x in d["new_issues"].rstrip(".").split(",") if x.strip()])
        pulse.append(f"Logged {count} new log pattern issue(s) on Forgejo.")
    if pulse:
        out.append(" ".join(pulse))
    if d["run_url"]:
        out.append(f"Full details: {d['run_url']}")

    return "\n\n".join(out)


def _footer_html():
    now = int(time.time())
    return f'<footer>🤖 Marble · <tg-time unix="{now}" format="wDT">just now</tg-time></footer>'


def _rich_pass_report(subject, body):
    """Render a pass report as Telegram Bot API 10.5 Rich HTML."""
    d = _parse_pass_report(subject, body)
    if d is None:
        return None, None

    has_help = bool(d["failed_text"] or d["stalled"] or d["findings"])
    badge = "⚠️" if has_help else ("🚀" if d["did"] else "✨")
    parts = [f"<h3>{badge} Marble · Pass <code>{_esc(d['pass_id'] or 'update')}</code></h3>"]

    opener = f"Hey Tao — I just wrapped up pass <code>{_esc(d['pass_id'])}</code>"
    if d["model"]:
        opener += f" on <b>{_esc(_friendly_model(d['model']))}</b>"
    opener += "."
    if d["request_line"]:
        opener += f" {_inline_html(d['request_line'])}"
    parts.append(f"<p>{opener}</p>")

    if d["did"]:
        items = []
        for head, plan in d["did"]:
            why = _first_sentence(plan)
            line = f'<input type="checkbox" checked><b>{_inline_html(head)}</b>'
            if why:
                line += f" — {_inline_html(why)}"
            items.append(f"<li>{line}</li>")
        parts.append("<h4>✅ What I did and why</h4><ul>" + "".join(items) + "</ul>")
    else:
        parts.append("<p>😌 <i>No changes shipped this pass — everything stayed steady.</i></p>")

    skipped = []
    for head, plan in d["not_done"]:
        why = _first_sentence(plan)
        line = _inline_html(head) + (f" <i>({_inline_html(why)})</i>" if why else "")
        skipped.append(f"<li>{line}</li>")
    if d["claims"]:
        skipped.append(f"<li>{_inline_html(d['claims'])}</li>")
    if d["preexisting"]:
        skipped.append(f"<li>{_inline_html(d['preexisting'])}</li>")
    if skipped:
        parts.append(
            f"<details><summary>⏭️ What I skipped or rolled back ({len(skipped)})</summary>"
            f"<ul>{''.join(skipped)}</ul></details>"
        )

    help_items = []
    if d["failed_text"]:
        help_items.append(f"<li><b>Step failed:</b> {_inline_html(d['failed_text'])}</li>")
    if d["stalled"]:
        help_items.append(f"<li>{_inline_html(d['stalled'])}</li>")
    for f in d["findings"]:
        help_items.append(f"<li><b>Finding:</b> {_inline_html(f)}</li>")
    if help_items:
        parts.append(
            "<h4>🆘 Where I could use your help</h4>"
            f"<blockquote><ul>{''.join(help_items)}</ul></blockquote>"
        )
    else:
        parts.append("<p>💚 <b>All clear</b> — nothing needs your help right now.</p>")

    rows = []
    if d["restore"]:
        rows.append(f"<tr><td>💾 <b>Backups</b></td><td>{_inline_html(d['restore'])}</td></tr>")
    if d["self_filed"]:
        n = d["self_filed"].split(" ", 1)[0]
        rows.append(f"<tr><td>📝 <b>Self-filed</b></td><td>{_esc(n)} follow-up request(s)</td></tr>")
    if d["new_issues"]:
        n = len([x for x in d["new_issues"].rstrip(".").split(",") if x.strip()])
        rows.append(f"<tr><td>🔎 <b>Log patterns</b></td><td>{n} new issue(s) on Forgejo</td></tr>")
    if rows:
        parts.append("<hr/><table bordered striped compact>" + "".join(rows) + "</table>")

    if d["run_url"]:
        parts.append(
            '<tg-button-row align="left">'
            f'<tg-button type="url" style="primary" url="{_esc(d["run_url"])}">🔎 Open pass run</tg-button>'
            "</tg-button-row>"
        )
    parts.append(_footer_html())

    effect = EFFECT_PARTY if (d["did"] and not has_help) else None
    return "\n".join(parts), effect


def _rich_model_switch(subject, body):
    """Render model-switch notices with a clean summary and collapsible skipped-model table."""
    clean_subj = subject[len(PREFIX):].strip() if subject.startswith(PREFIX) else subject
    if not (clean_subj.startswith("passes moved to ") or clean_subj.startswith("passes are back on ")):
        return None

    is_back = clean_subj.startswith("passes are back on ")
    target = clean_subj[len("passes are back on " if is_back else "passes moved to "):].strip()
    emoji = "✨" if is_back else "🔄"
    verb = "Back on" if is_back else "Switched to"

    parts = [f"<h3>{emoji} Marble · {verb} <mark>{_esc(target)}</mark></h3>"]

    if "What the pick found:" in body:
        lead, rest = body.split("What the pick found:", 1)
        lead = lead.strip()
        tail_notes = []
        for marker in ("When DeepSeek", "One limit covers"):
            if marker in rest:
                idx = rest.index(marker)
                tail_notes.append(rest[idx:].strip())
                rest = rest[:idx].strip()
        # Split individual model rejection sentences like "omniroute/foo: reason."
        entries = re.findall(r"((?:omniroute|opencode)/[^\s:]+):\s*(.+?)(?=(?:\s+(?:omniroute|opencode)/[^\s:]+:)|$)", rest)
        summary_p = _inline_html(lead)
        if tail_notes:
            # Put the "When DeepSeek..." reassurance right in the main paragraph
            reassure = [t for t in tail_notes if t.startswith("When ")]
            if reassure:
                summary_p += " " + _inline_html(reassure[0])
                tail_notes = [t for t in tail_notes if t not in reassure]
        parts.append(f"<p>Hey Tao — {summary_p}</p>")

        if entries:
            transient = [(m, r) for m, r in entries if "cannot serve a session" not in r.lower()]
            under_spec = [(m, r) for m, r in entries if "cannot serve a session" in r.lower()]
            drawer_bits = []
            if transient:
                rows = ["<tr><th>Model</th><th>Why skipped</th></tr>"]
                for mod, reason in transient:
                    short_mod = mod.replace("omniroute/", "").replace("opencode/", "")
                    rows.append(
                        f"<tr><td><code>{_esc(short_mod)}</code></td>"
                        f"<td>{_esc(reason.strip().rstrip('.'))}</td></tr>"
                    )
                drawer_bits.append(f"<table bordered striped compact>{''.join(rows)}</table>")
            if under_spec:
                drawer_bits.append(
                    f"<p><i>+ {len(under_spec)} catalog model(s) permanently below OpenCode's session token floor.</i></p>"
                )
            for note in tail_notes:
                drawer_bits.append(f"<p><i>{_inline_html(note)}</i></p>")
            if transient:
                label = f"🧪 Why {len(transient)} other free model(s) were skipped"
                if under_spec:
                    label += f" (+{len(under_spec)} below session floor)"
            else:
                label = f"🧪 {len(under_spec)} catalog model(s) below session token floor"
            parts.append(f"<details><summary>{label}</summary>{''.join(drawer_bits)}</details>")
    else:
        parts.append(f"<p>Hey Tao — {_inline_html(body)}</p>")

    parts.append(_footer_html())
    return "\n".join(parts)


def _rich_generic(subject, body):
    """Render alerts, recoveries, and general notices with Rich HTML and expressive emoji."""
    clean_subj = subject[len(PREFIX):].strip() if subject.startswith(PREFIX) else subject
    low = (clean_subj + " " + body).lower()
    if any(k in low for k in ("fail", "broken", "error", "stale", "stopped", "refused")):
        emoji = "🚨"
    elif any(k in low for k in ("passes again", "recovered", "healthy", "fixed", "ok")):
        emoji = "✅"
    else:
        emoji = "💬"

    parts = [f"<h3>{emoji} Marble · {_esc(clean_subj or 'Update')}</h3>"]
    urls = _URL_RE.findall(body)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    for p in paragraphs:
        if p.startswith("{") and p.endswith("}"):
            parts.append(f"<details><summary>📋 Details</summary><pre>{_esc(p)}</pre></details>")
        else:
            parts.append(f"<p>{_inline_html(p)}</p>")

    run_urls = [u.rstrip(".,);:") for u in urls if "/runs/" in u]
    if run_urls:
        parts.append(
            '<tg-button-row align="left">'
            f'<tg-button type="url" style="primary" url="{_esc(run_urls[0])}">🔎 Open pass run</tg-button>'
            "</tg-button-row>"
        )
    parts.append(_footer_html())
    return "\n".join(parts)


def text_of(mail):
    subject = (mail.get("subject") or mail.get("title") or "").strip()
    raw_body = (mail.get("body") or mail.get("message") or "").strip()
    body, _ = extract_photo_paths(raw_body)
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


def rich_of(mail):
    """Return (rich_html, plain_fallback, silent, effect_id) for Telegram Bot API 10.5."""
    plain, silent = text_of(mail)
    subject = (mail.get("subject") or mail.get("title") or "").strip()
    body = (mail.get("body") or mail.get("message") or "").strip()
    if subject.startswith(SILENT):
        subject = subject[len(SILENT):].strip()

    rich, effect = _rich_pass_report(subject, body)
    if rich is None:
        rich = _rich_model_switch(subject, body)
    if rich is None:
        rich = _rich_generic(subject, body)
    if len(rich.encode("utf-8")) > RICH_LIMIT:
        rich = None  # let send() use safe plain fallback
    return rich, plain, silent, effect


PHOTO_DIRECTIVE_RE = re.compile(r"^\[photo:\s*([^\]]+)\]\s*$", re.IGNORECASE)
ALLOWED_PHOTO_ROOT = Path("/srv/marble/state")
ALLOWED_PHOTO_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def extract_photo_paths(body, allowed_root: Path = ALLOWED_PHOTO_ROOT):
    """Strip [photo: <path>] lines from mail body and return (cleaned_body, valid_paths)."""
    cleaned = []
    photos = []
    root = Path(allowed_root).resolve()
    for line in (body or "").splitlines():
        m = PHOTO_DIRECTIVE_RE.match(line.strip())
        if not m:
            cleaned.append(line)
            continue
        raw = m.group(1).strip()
        try:
            p = Path(raw).resolve()
            if p.suffix.lower() in ALLOWED_PHOTO_EXTS and (p == root or root in p.parents):
                photos.append(p)
        except OSError:
            pass
    return "\n".join(cleaned).strip(), photos


def _post_telegram_photo(token, photo_path: Path, caption: str = "", silent: bool = False):
    boundary = "----MarblePhotoBoundary7f9a2c"
    parts = []
    fields = {"chat_id": CHAT_ID, "disable_notification": "true" if silent else "false"}
    if caption:
        fields["caption"] = caption[:1024]
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8")
        )
    data_bytes = Path(photo_path).read_bytes()
    ctype = "image/png" if photo_path.suffix.lower() == ".png" else "image/jpeg"
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"{photo_path.name}\"\r\n"
        f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        + data_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    payload = b"".join(parts)
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=payload,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=budget(SEND_TIMEOUT)) as response:
        return json.load(response).get("ok") is True


def _post_telegram(token, method, body_dict):
    payload = json.dumps(body_dict).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=budget(SEND_TIMEOUT)) as response:
        return json.load(response).get("ok") is True


def send(token, text, silent, rich_html=None, effect_id=None, photo_paths=None):
    if rich_html:
        req = {
            "chat_id": CHAT_ID,
            "rich_message": {"html": rich_html},
            "disable_notification": silent,
        }
        if effect_id:
            req["message_effect_id"] = effect_id
        sent = False
        try:
            sent = _post_telegram(token, "sendRichMessage", req)
        except urllib.error.HTTPError:
            sent = False  # fall back cleanly to sendMessage so mail is never lost
        if not sent:
            sent = _post_telegram(token, "sendMessage", {
                "chat_id": CHAT_ID,
                "text": text,
                "disable_notification": silent,
                "link_preview_options": {"is_disabled": True},
            })
    else:
        sent = _post_telegram(token, "sendMessage", {
            "chat_id": CHAT_ID,
            "text": text,
            "disable_notification": silent,
            "link_preview_options": {"is_disabled": True},
        })
    if sent and photo_paths:
        for p in photo_paths:
            if Path(p).is_file():
                try:
                    _post_telegram_photo(token, Path(p), silent=silent)
                except (urllib.error.URLError, OSError, ValueError):
                    pass
    return sent


_DEFAULT_SEND = send


def main():
    with open(TOKEN_FILE, encoding="utf-8") as f:
        token = f.read().strip()
    failed = 0
    for mail in unread_human_mail():
        mail_id = mail.get("id")
        _, photo_paths = extract_photo_paths((mail.get("body") or mail.get("message") or "").strip())
        rich_html, text, silent, effect_id = rich_of(mail)
        try:
            gc("mail", "mark-read", mail_id)
        except (subprocess.SubprocessError, OSError) as e:
            print(f"telegram-relay: {mail_id} not sent: it cannot be marked read ({failure(e)}). "
                  "It waits for the next run", file=sys.stderr)
            failed += 1
            continue
        try:
            ok = (send(token, text, silent, rich_html=rich_html, effect_id=effect_id, photo_paths=photo_paths)
                  if send is _DEFAULT_SEND else send(token, text, silent))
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
