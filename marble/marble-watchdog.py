#!/usr/bin/env python3
"""Marble's watchdog: tell Tao when the factory has gone quiet.

Spec: Forgejo issue #27, "Watchdog" (decided in issues #9 and #11, built in
#37). marble-watchdog.timer runs this every hour on loving-kypris, outside
the factory container. It speaks when:

- no pass has reached its last step (the `count` step) for 24 hours. A pass
  whose model pick failed ends early and doesn't count, and neither does a pass
  whose model stopped answering (marble.stalled, issue #228), so a long
  free-model outage counts as no pass;
- `human` mail has waited unsent for an hour (the relay isn't sending);
- it can't reach the factory (`podman exec marble` fails or hangs).

Each problem gets one loud message, a repeat each day while it lasts, and one
silent message when it clears. While the factory is unreachable, the other two
problems keep their state. It sends with `sendMessage` through @mother6000bot,
with the token from the Podman secret, never through Marble's relay. It never
restarts the factory: from outside, a stuck pass looks like a long migration.

State: $STATE_DIRECTORY/state.json (~/.local/state/marble-watchdog). A
message that Telegram didn't take is sent again on the next run, and the unit
fails. Rehearsal only: MARBLE_WATCHDOG_NOW=<ISO time> sets the clock.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHAT_ID = "488228716"
SECRET = "factory_telegram_bot_token"
CONTAINER = "marble"
CITY = "/srv/marble/city"
RUN_PAGE = "https://marble.hound-celsius.ts.net/city/marble/runs/"
STALE = timedelta(hours=24)
MAIL_WAIT = timedelta(hours=1)
REPEAT = timedelta(hours=24)
TIMEOUT = 90  # seconds per call into the factory
STATE = Path(os.environ.get("STATE_DIRECTORY")
             or Path.home() / ".local/state/marble-watchdog") / "state.json"


class Unreachable(Exception):
    pass


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def show(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def factory(*args):
    """Run a command in the city and return its JSON output."""
    try:
        out = subprocess.run(
            ["podman", "exec", "-w", CITY, CONTAINER, *args],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Unreachable(f"`{args[0]}` in the container did not answer in {TIMEOUT} s")
    if out.returncode != 0:
        why = (out.stderr.strip().splitlines() or [f"exit {out.returncode}"])[-1][:200]
        raise Unreachable(f"`{args[0]}` in the container failed: {why}")
    try:
        return json.loads(out.stdout or "null")
    except ValueError:
        raise Unreachable(f"`{args[0]}` in the container gave no JSON")


def last_finished_pass():
    """(root, time) of the newest pass that reached its count step with a model."""
    steps = factory("bd", "list", "--all", "--json", "--limit", "0",
                    "--metadata-field", "marble.step=count") or []
    done = [s for s in steps if s.get("status") == "closed" and s.get("closed_at")
            and (s.get("metadata") or {}).get("gc.outcome") == "pass"]
    for step in sorted(done, key=lambda s: parse_time(s["closed_at"]), reverse=True):
        root = (step.get("metadata") or {}).get("gc.root_bead_id")
        if not root:
            continue
        shown = factory("bd", "show", root, "--json")
        shown = shown[0] if isinstance(shown, list) and shown else shown or {}
        meta = shown.get("metadata") or {}
        if not (meta.get("marble.failure") or meta.get("marble.stalled")):
            return root, parse_time(step["closed_at"])
    return None, None


def unsent_mail():
    data = factory("gc", "mail", "inbox", "human", "--json") or {}
    return [m for m in data.get("messages", []) if not m.get("read")]


def check(now):
    """{problem: (loud text, silent text when it clears)} for what can be checked."""
    try:
        root, finished = last_finished_pass()
        mail = unsent_mail()
    except Unreachable as e:
        return {"unreachable": (
            f"Marble: the watchdog cannot reach the factory: {e}. The watchdog does not "
            "restart the factory. Run `systemctl --user status marble` on loving-kypris.",
            "Marble: the watchdog reaches the factory again.")}
    found = {"unreachable": None, "stale": None, "mail": None}
    if finished is None or now - finished >= STALE:
        since = f"since {show(finished)} ({RUN_PAGE}{root})" if finished else "so far"
        found["stale"] = (
            f"Marble: no pass finished {since}. A pass that ends early "
            "because no free model is left does not count.",
            "Marble: passes finish again.")
    waiting = [m for m in mail if now - parse_time(m["created_at"]) >= MAIL_WAIT]
    if waiting:
        oldest = min(parse_time(m["created_at"]) for m in waiting)
        found["mail"] = (
            f"Marble: {len(waiting)} message(s) for you wait unsent since "
            f"{show(oldest)}, because the telegram-relay order does not send them.",
            "Marble: the relay sends your messages again.")
    return found


def send(token, text, silent):
    payload = json.dumps({
        "chat_id": CHAT_ID,
        "text": text,
        "disable_notification": silent,
        "link_preview_options": {"is_disabled": True},
    }).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response).get("ok") is True
    except (urllib.error.URLError, OSError, ValueError) as e:
        # Never print the request URL: it carries the bot token.
        reason = getattr(e, "code", None) or type(e).__name__
        print(f"marble-watchdog: Telegram did not take the message ({reason})", file=sys.stderr)
        return False


def bot_token():
    out = subprocess.run(
        ["podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}", SECRET],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def run(now, state, found, send_message):
    """Send what `found` calls for; return False if a message wasn't taken."""
    ok = True
    for problem, texts in found.items():
        seen = state.get(problem)
        if texts and (not seen or now - parse_time(seen["sent"]) >= REPEAT):
            if send_message(texts[0], False):
                state[problem] = {"since": seen["since"] if seen else now.isoformat(),
                                  "sent": now.isoformat(), "clear": texts[1]}
                print(f"marble-watchdog: {problem}: loud message sent")
            else:
                ok = False
        elif texts:
            print(f"marble-watchdog: {problem}: still, said at {seen['sent']}")
        elif seen:
            if send_message(seen["clear"], True):
                del state[problem]
                print(f"marble-watchdog: {problem}: cleared, silent message sent")
            else:
                ok = False
    return ok


def main():
    now = (parse_time(os.environ["MARBLE_WATCHDOG_NOW"]) if os.environ.get("MARBLE_WATCHDOG_NOW")
           else datetime.now(timezone.utc))
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    found = check(now)
    if not any(found.values()) and not state:
        print("marble-watchdog: all well")
        return 0
    token = bot_token()
    ok = run(now, state, found, lambda text, silent: send(token, text, silent))
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1) + "\n")
    tmp.replace(STATE)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
