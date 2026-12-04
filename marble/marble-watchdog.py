#!/usr/bin/env python3
"""Marble's watchdog: tell Tao when the factory has gone quiet.

Spec: Forgejo issue #27, "Watchdog" (decided in issues #9 and #11, built in
#37). marble-watchdog.timer runs this every hour on loving-kypris, outside
the factory container. It speaks when:

- no pass has finished for 24 hours. A pass is finished when it reached its
  last step (the `count` step) and its root closed with gc.outcome = pass and
  no marble.failure. A pass whose model pick failed ends early and doesn't
  count, and neither does a pass whose model stopped answering (marble.stalled,
  issue #228), so a long free-model outage counts as no pass;
- the last 2 scheduled passes (opened by the controller) both failed;
- a pass or other workflow has been open for 6 hours (a hung pass blocks the
  next scheduled slots);
- a scheduled pass window (the pre-update-pass and post-update-pass orders'
  order-check.py window, read from marble/city/orders) closed without its pass
  starting: no root of the formula was created inside it (bead
  home-manager-832c.11.17.1; ma-h3jwh, open 18 h, ate the 2026-11-27 22:00
  window unseen). It names the workflows that were open then;
- `human` mail has waited unsent for an hour (the relay isn't sending);
- it can't reach the factory (`podman exec marble` fails or hangs);
- the off-host dead-man checker (Cloudflare Worker kypris-deadman, AGENTS.md
  "Dead-man heartbeat") last ran its 5-minute cron over 30 minutes ago, or
  its GET /status failed on 2 runs in a row (Worker deleted, or the bot
  token changed so its HMAC no longer matches): nothing else watches the
  watcher (bead home-manager-832c.12.6.2).

Each problem gets one loud message, a repeat each day while it lasts, and one
silent message when it clears. While the factory is unreachable, the other two
problems keep their state. It sends with `sendMessage` through @mother6000bot,
with the token from the Podman secret, never through Marble's relay. It never
restarts the factory: from outside, a stuck pass looks like a long migration.

State: $STATE_DIRECTORY/state.json (~/.local/state/marble-watchdog). A
message that Telegram didn't take is sent again on the next run, and the unit
fails. Rehearsal only: MARBLE_WATCHDOG_NOW=<ISO time> sets the clock, and the
watchdog reads the history as it stood then. `--dry-run` prints what it would
say and sends and saves nothing.
"""
import hashlib
import hmac
import json
import os
import shlex
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHAT_ID = "488228716"
SECRET = "factory_telegram_bot_token"
CONTAINER = "marble"
CITY = "/srv/marble/city"
RUN_PAGE = "https://marble.hound-celsius.ts.net/city/marble/runs/"
DEADMAN_NOTIFY_URL = os.environ.get("MARBLE_DEADMAN_NOTIFY_URL",
    "https://kypris-deadman.crimson-thunder-f4a5.workers.dev/notify")
DEADMAN_MESSAGE = b"deadman-heartbeat"
STALE = timedelta(hours=24)
OPEN_TOO_LONG = timedelta(hours=6)
FAILS_IN_A_ROW = 2
SCHEDULED = ("pre-update-pass", "post-update-pass", "maintenance-pass")
ORDERS = Path(__file__).resolve().parent / "city" / "orders"
MAIL_WAIT = timedelta(hours=1)
REPEAT = timedelta(hours=24)
TIMEOUT = 90  # seconds per call into the factory
DEADMAN_URL = "https://kypris-deadman.crimson-thunder-f4a5.workers.dev"
DEADMAN_STALE = timedelta(minutes=30)  # six missed */5 cron runs
DEADMAN_FAILS = 2  # runs in a row whose GET /status failed
DEADMAN_MISSES = "deadman-misses"  # state key: that count, not a problem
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


def as_of(beads, now):
    """The beads as they stood at `now`: later ones dropped, later closes undone."""
    seen = []
    for bead in beads:
        if not bead.get("created_at") or parse_time(bead["created_at"]) > now:
            continue
        ct = closed_at(bead)
        if ct and parse_time(ct) > now:
            bead = dict(bead, status="in_progress", closed_at=None, updated_at=None,
                        metadata={k: v for k, v in (bead.get("metadata") or {}).items()
                                  if k != "gc.outcome"})
        seen.append(bead)
    return seen


def list_all(metadata_field):
    """List beads across all city stores (work + rigs + infra graph) via gc ready."""
    seen = {}
    for status in ("open", "in_progress", "closed"):
        for bead in factory("gc", "ready", "--status", status, "--json", "--limit", "0",
                            "--metadata-field", metadata_field) or []:
            seen[bead["id"]] = bead
    return list(seen.values())


def history(now):
    """(count steps, workflow roots) as they stood at `now`."""
    steps = list_all("marble.step=count")
    roots = list_all("gc.kind=workflow")
    return as_of(steps, now), as_of(roots, now)


def closed_at(bead):
    """Close timestamp of a closed bead; gc ready omits closed_at and exposes updated_at."""
    if bead.get("status") != "closed":
        return None
    return bead.get("closed_at") or bead.get("updated_at") or bead.get("created_at")


def closed(bead):
    return bool(closed_at(bead))


def failed(root):
    """A closed root that did not pass."""
    meta = root.get("metadata") or {}
    return closed(root) and (meta.get("gc.outcome") != "pass" or bool(meta.get("marble.failure")))


def finished(root):
    """A closed root that passed with a model that kept answering."""
    return closed(root) and not failed(root) and not (root.get("metadata") or {}).get("marble.stalled")


def last_finished_pass(steps, roots):
    """(root, time) of the newest pass that reached its count step and passed."""
    by_id = {r.get("id"): r for r in roots}
    passes = []
    for step in steps:
        root = by_id.get((step.get("metadata") or {}).get("gc.root_bead_id"))
        if (closed(step) and (step.get("metadata") or {}).get("gc.outcome") == "pass"
                and root and finished(root)):
            passes.append((parse_time(closed_at(root)), root["id"]))
    if not passes:
        return None, None
    when, root = max(passes)
    return root, when


def open_too_long(roots, now):
    """Workflow roots open for OPEN_TOO_LONG or more, oldest first."""
    old = [r for r in roots if not closed(r)
           and now - parse_time(r["created_at"]) >= OPEN_TOO_LONG]
    return sorted(old, key=lambda r: r["created_at"])


def failing_in_a_row(roots):
    """The last FAILS_IN_A_ROW scheduled passes if all of them failed, else []."""
    scheduled = sorted(
        (r for r in roots if closed(r) and r.get("created_by") == "controller"
         and ((r.get("metadata") or {}).get("gc.formula_name") or r.get("title")) in SCHEDULED),
        key=lambda r: r["created_at"])[-FAILS_IN_A_ROW:]
    if len(scheduled) == FAILS_IN_A_ROW and all(failed(r) for r in scheduled):
        return scheduled
    return []


def windows(orders=ORDERS):
    """(formula, HH:MM from, HH:MM until) of each enabled scheduled pass order,
    from the same order-check.py arguments the city fires them by."""
    for path in sorted(Path(orders).glob("*.toml")):
        order = tomllib.loads(path.read_text()).get("order", {})
        args = shlex.split(order.get("check", ""))
        if order.get("enabled", True) and len(args) == 6 and args[1].endswith("order-check.py") \
                and args[2] == "pass":
            yield args[3], args[4], args[5]


def at_clock(day, hhmm):
    h, m = map(int, hhmm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def missed_windows(roots, now, schedule):
    """[(formula, window start, window end, roots open then)] for each
    scheduled window whose last close is at or before `now` and that saw no
    root of its formula start inside it."""
    missed = []
    for formula, start, until in schedule:
        end = at_clock(now, until)
        if end > now:
            end -= timedelta(days=1)
        begin = at_clock(end, start)
        if any(((r.get("metadata") or {}).get("gc.formula_name") or r.get("title")) == formula
               and begin <= parse_time(r["created_at"]) < end for r in roots):
            continue
        busy = [r for r in roots if parse_time(r["created_at"]) < end
                and not (closed(r) and parse_time(closed_at(r)) <= begin)]
        missed.append((formula, begin, end, sorted(busy, key=lambda r: r["created_at"])))
    return missed


def unsent_mail():
    data = factory("gc", "mail", "inbox", "human", "--json") or {}
    return [m for m in data.get("messages", []) if not m.get("read")]


def check(now):
    """{problem: (loud text, silent text when it clears)} for what can be checked."""
    try:
        steps, roots = history(now)
        mail = unsent_mail()
    except Unreachable as e:
        return {"unreachable": (
            f"Marble: the watchdog cannot reach the factory: {e}. The watchdog does not "
            "restart the factory. Run `systemctl --user status marble` on loving-kypris.",
            "Marble: the watchdog reaches the factory again.")}
    found = {"unreachable": None, "stale": None, "failing": None, "open": None, "mail": None}
    root, finished = last_finished_pass(steps, roots)
    if finished is None or now - finished >= STALE:
        since = f"since {show(finished)} ({RUN_PAGE}{root})" if finished else "so far"
        found["stale"] = (
            f"Marble: no pass finished {since}. A pass that fails, or ends early "
            "because no free model is left, does not count.",
            "Marble: passes finish again.")
    fails = failing_in_a_row(roots)
    if fails:
        latest_reason = ((fails[-1].get("metadata") or {}).get("marble.failure_reason") or "").strip()
        reason_suffix = f" Latest failure: {latest_reason}." if latest_reason else ""
        found["failing"] = (
            f"Marble: the last {len(fails)} scheduled passes failed: "
            + ", ".join(f"{r.get('title')} {show(parse_time(r['created_at']))} "
                        f"({RUN_PAGE}{r['id']})" for r in fails) + "." + reason_suffix,
            "Marble: a scheduled pass passes again.")
    hung = open_too_long(roots, now)
    if hung:
        oldest = hung[0]
        hours = (now - parse_time(oldest["created_at"])).total_seconds() / 3600
        found["open"] = (
            f"Marble: {oldest.get('title')} has been open for {hours:.0f} h, since "
            f"{show(parse_time(oldest['created_at']))} ({RUN_PAGE}{oldest['id']}). "
            "While it is open, scheduled passes do not start. The watchdog does not stop it."
            + (f" {len(hung) - 1} more workflow(s) are open over "
               f"{OPEN_TOO_LONG.total_seconds() / 3600:.0f} h." if len(hung) > 1 else ""),
            "Marble: no workflow is open too long any more.")
    schedule = list(windows())
    for formula, _, _ in schedule:
        found[f"missed-{formula}"] = None
    for formula, begin, end, busy in missed_windows(roots, now, schedule):
        found[f"missed-{formula}"] = (
            f"Marble: the {formula} window {begin.strftime('%Y-%m-%d %H:%M')}–{end.strftime('%H:%M')} UTC closed "
            "without the pass starting. "
            + (("Open then: " + ", ".join(f"{r.get('title')} since {show(parse_time(r['created_at']))} "
                                          f"({RUN_PAGE}{r['id']})" for r in busy[:3]) + ".")
               if busy else "No workflow was open then: the order did not fire."),
            f"Marble: {formula} starts in its window again.")
    waiting = [m for m in mail if now - parse_time(m["created_at"]) >= MAIL_WAIT]
    if waiting:
        oldest = min(parse_time(m["created_at"]) for m in waiting)
        found["mail"] = (
            f"Marble: {len(waiting)} message(s) for you wait unsent since "
            f"{show(oldest)}, because the telegram-relay order does not send them.",
            "Marble: the relay sends your messages again.")
    return found


def deadman_status(token):
    """GET /status from kypris-deadman, authenticated like deadman-ping.py."""
    key = hmac.new(token.encode(), b"deadman-heartbeat", hashlib.sha256).hexdigest()
    request = urllib.request.Request(f"{DEADMAN_URL}/status", headers={
        "Authorization": f"Bearer {key}",
        # workers.dev answers Python-urllib's default User-Agent with 403.
        "User-Agent": "marble-watchdog/1",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def check_deadman(now, state, status):
    """(loud, silent) when kypris-deadman's cron stopped, else None.

    `status` returns the Worker's /status JSON or raises. A failed read only
    alarms on the DEADMAN_FAILS-th run in a row (count kept in `state`), so
    one network blip says nothing."""
    clear = "Marble: the dead-man checker kypris-deadman runs its cron again."
    try:
        body = status()
        last = int(body["last_check"])
    except Exception as e:  # noqa: BLE001 - any failure to read it is the finding
        reason = getattr(e, "code", None)
        reason = f"HTTP {reason}" if reason else type(e).__name__
        misses = state.get(DEADMAN_MISSES, 0) + 1
        state[DEADMAN_MISSES] = misses
        if misses < DEADMAN_FAILS:
            return None if "deadman" not in state else (
                f"Marble: {DEADMAN_URL}/status fails ({reason}).", clear)
        return (
            f"Marble: the dead-man checker's {DEADMAN_URL}/status failed on {misses} "
            f"watchdog runs in a row ({reason}). If the Worker is gone, nothing off "
            "loving-kypris notices the host or Marble dying; a 401 means the bot token "
            "changed: re-run deadman/deploy.sh from mahakala.", clear)
    state.pop(DEADMAN_MISSES, None)
    when = datetime.fromtimestamp(last, timezone.utc)
    if now - when < DEADMAN_STALE:
        return None
    since = (f"last ran its cron at {show(when)}, "
             f"{(now - when).total_seconds() / 60:.0f} min ago" if last else "never ran its cron")
    return (
        f"Marble: the dead-man checker kypris-deadman {since}, so nothing off "
        "loving-kypris notices the host or Marble dying. Check its cron trigger: "
        "`cf workers` on mahakala, or re-run deadman/deploy.sh.", clear)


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
        return send_deadman_fallback(text, token, silent=silent)


def send_deadman_fallback(text, token, silent=False):
    """Second alert path via kypris-deadman /notify (email fallback, home-manager-832c.12.6.1.1)."""
    if not token or not DEADMAN_NOTIFY_URL:
        return False
    sig = hmac.new(token.encode(), DEADMAN_MESSAGE, hashlib.sha256).hexdigest()
    payload = json.dumps({"text": text, "silent": bool(silent)}).encode()
    req = urllib.request.Request(
        DEADMAN_NOTIFY_URL, data=payload, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {sig}",
            "User-Agent": "marble-watchdog/1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp).get("ok") is True
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "code", None) or type(e).__name__
        print(f"marble-watchdog: deadman fallback failed ({reason})", file=sys.stderr)
        return False


def bot_token():
    """The bot token, or None when the Podman secret can't be read."""
    try:
        out = subprocess.run(
            ["podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}", SECRET],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=TIMEOUT)
    except (subprocess.SubprocessError, OSError) as e:
        print(f"marble-watchdog: cannot read the bot token ({type(e).__name__})", file=sys.stderr)
        return None
    return out.stdout.strip() or None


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
    before = json.dumps(state, sort_keys=True)
    found = check(now)
    token = bot_token()  # also the dead-man checker's HMAC key

    def status():
        if not token:
            raise LookupError("no bot token")
        return deadman_status(token)
    found["deadman"] = check_deadman(now, state, status)
    if "--dry-run" in sys.argv[1:]:
        for problem, texts in found.items():
            print(f"marble-watchdog: {problem}: {texts[0] if texts else 'ok'}")
        return 0
    ok = True
    if any(found.values()) or any(k in found for k in state):
        ok = run(now, state, found, lambda text, silent: bool(token) and send(token, text, silent))
    else:
        print("marble-watchdog: all well")
    if json.dumps(state, sort_keys=True) != before:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1) + "\n")
        tmp.replace(STATE)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
