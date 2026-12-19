#!/usr/bin/env python3
"""Wake Marble when a host unit fails, and tell Tao if Marble does not fix it.

Every user service on loving-kypris names this alert, through one drop-in
for all services (systemd/user/service.d/10-fleet-alert.conf, ticket #1105):

    OnFailure=fleet-alert@%n.service

fleet-alert@ itself is exempt: fleet-alert@.service.d/10-fleet-alert.conf has
the same file name and an empty OnFailure=, so it replaces the drop-in for
that template and a failed alert cannot start another one. Transient units
(Podman's healthcheck timers, systemd-run) are skipped here: they fail by
the hundred each week and say nothing a unit's own failure does not.

systemd starts fleet-alert@<unit>.service when the unit enters the failed
state, and that runs `unit-alert.py <unit>` from the pinned commit. Before
this, a failed mother-recovery-checkpoint run was only noticed when paphos saw
its heartbeat older than 36 hours.

Marble hears first (spec #1104 section 3, ticket #1094). The script emits a
`homelab.fault` event in the city at once, and an agent starts. Marble then
has WINDOW (30 minutes). It reports its work as `homelab.fault.update` events
with the fault's id in the payload ({"fault", "state": working, fixed or
explained, "note"}). The script watches for them and for the unit itself:

- Marble says fixed or explained: Tao gets Marble's note (a fix is silent).
- The unit runs again and is healthy: nothing more is sent.
- WINDOW ends: Tao gets today's alert, with the journal lines and every note
  Marble wrote, and the city gets `homelab.fault.escalated`.
- The city does not take the event: Tao gets the alert at once, as before.
  Tao still hears about a failure when Marble itself is down.

A repeat failure of the unit while its alert is still watching starts no
second alert: systemd merges the start into the running fleet-alert@<unit>.
The agent on the fault sees the repeat in the unit's state.

The message quotes the failed run's own error. A unit that writes its outcome
under its own journal tag names that tag with
`Environment=ALERT_JOURNAL_TAG=<tag>`; the alert quotes that run's lines with
that tag (mother-recovery-checkpoint: `mother-checkpoint`, whose line holds the
checkpoint's error, while swamp only prints "Command exited with code 1").
Without a tag it quotes the run's last lines that systemd did not write. The
run is the unit's last InvocationID, so an older run's lines never appear.

It sends through Marble's relay: `gc mail send human` in the factory, and the
telegram-relay order sends it within 5 minutes. When the factory does not
answer (it is down or being upgraded), it sends straight to Telegram with the
bot token from the Podman secret, the way marble-watchdog.py does. When
neither takes the message it exits 1, so fleet-alert@<unit> fails and shows up
in `systemctl --user list-units --failed`.

A slow Podman makes it try again (bead home-manager-832c.17). On 2026-12-11 at
00:30 UTC storage stalled Podman for minutes: the relay's `podman exec` timed
out after gc had queued the mail, the direct send could not read its token, and
fleet-alert@ failed although Tao got the alert. A timed-out relay may have
delivered, so the next round asks the relay again with the same --dedup key
and goes straight to Telegram only when the factory is down or on the last
round. gc suppresses a send while a mail with that key is not archived, and
the telegram-relay order only marks mail read, so the retry sends no copy.

Why a script and not a systemd primitive: OnFailure= only starts a unit;
systemd cannot read a journal, wait for Marble or send a Telegram message.
Usage: unit-alert.py UNIT
"""
import json
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True

CHAT_ID = "488228716"
SECRET = "factory_telegram_bot_token"
CONTAINER = "marble"
CITY = "/srv/marble/city"
TAG_VARIABLE = "ALERT_JOURNAL_TAG"
UNTAGGED_LINES = 10
LIMIT = 3000  # characters of journal text; Telegram takes 4096 per message
FLUSH_WAIT = 2  # seconds between journal reads while the tagged line is not there yet
FLUSH_TRIES = 3
SEND_TRIES = 3  # rounds of relay, else Telegram
SEND_PAUSE = 30  # seconds between rounds
SEND_BUDGET = 540  # seconds from the first send; fleet-alert@.service allows WINDOW + 20 minutes
# A round at worst: the relay's 60 s, the token's 60 s, and Telegram's 30 s for
# each of connect, TLS and read.
ROUND_COST = 210
# Marble's fault wake-up (ticket #1105). The event names match
# marble/city/assets/faults.py, which the city's own probes use.
FAULT_EVENT = "homelab.fault"
UPDATE_EVENT = "homelab.fault.update"
ESCALATED_EVENT = "homelab.fault.escalated"
WINDOW = 30 * 60  # seconds Marble has to fix or explain before Tao hears
POLL = 60  # seconds between looks at the unit and at Marble's updates
STABLE = 5 * 60  # seconds a new run must stay up to count as recovered; a
# Restart=always unit in a crash loop is briefly up at most looks
EVENT_TIMEOUT = 60  # one podman exec of gc event emit or gc events
NOTES = 1500  # characters of Marble's notes in a message
SELF = "fleet-alert@"


def run(*args, timeout=60):
    proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} exited {proc.returncode}")
    return proc.stdout


def unit_state(unit):
    """The failed unit's Result, exit status, last InvocationID, journal tag,
    whether it is transient, and its ActiveState."""
    out = run("systemctl", "--user", "show", unit, "-p", "Result", "-p", "ExecMainStatus",
              "-p", "InvocationID", "-p", "Environment", "-p", "Transient", "-p", "ActiveState")
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    env = dict(a.split("=", 1) for a in shlex.split(props.get("Environment", "")) if "=" in a)
    return {"result": props.get("Result", ""), "status": props.get("ExecMainStatus", ""),
            "invocation": props.get("InvocationID", ""), "tag": env.get(TAG_VARIABLE, ""),
            "transient": props.get("Transient", "") == "yes",
            "active": props.get("ActiveState", "")}


def journal(invocation):
    """The run's journal entries as (identifier, message) pairs, oldest first."""
    out = run("journalctl", "--user", f"_SYSTEMD_INVOCATION_ID={invocation}", "-o", "json",
              "--no-pager", "-q", timeout=60)
    entries = []
    for line in out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("MESSAGE")
        if isinstance(message, list):  # journald stores non-UTF-8 text as a byte list
            message = bytes(message).decode(errors="replace")
        entries.append((entry.get("SYSLOG_IDENTIFIER", ""), str(message or "")))
    return entries


def error_lines(entries, tag):
    if tag:
        return [m for ident, m in entries if ident == tag]
    return [m for ident, m in entries if ident != "systemd"][-UNTAGGED_LINES:]


def run_lines(state):
    """The failed run's error lines; waits briefly for a tagged line not yet flushed."""
    if not state["invocation"]:
        return []
    for attempt in range(FLUSH_TRIES):
        lines = error_lines(journal(state["invocation"]), state["tag"])
        if lines or not state["tag"]:
            return lines
        if attempt < FLUSH_TRIES - 1:
            time.sleep(FLUSH_WAIT)
    return error_lines(journal(state["invocation"]), "")  # no tagged line: the run's last lines


def message(unit, state, lines, host):
    subject = f"{host}: {unit} failed"
    how = state["result"] or "unknown"
    if state["status"] not in ("", "0"):
        how += f", exit status {state['status']}"
    text = "\n".join(lines).strip() or "(the run wrote no journal lines)"
    if len(text) > LIMIT:
        text = "…" + text[-(LIMIT - 1):]
    where = f"journalctl --user -u {unit}" + (f" -t {state['tag']}" if state["tag"] else "")
    body = f"Result: {how}.\n\n{text}\n\nOn {host}: {where}"
    return subject, body


def emit(event, subject, text, payload):
    """Record one event in the city. True when gc took it (exit 0); False when
    the factory did not answer or refused it."""
    try:
        run("podman", "exec", "-w", CITY, CONTAINER, "gc", "event", "emit", event,
            "--actor", "fleet-alert", "--subject", subject, "--message", text,
            "--payload", json.dumps(payload), timeout=EVENT_TIMEOUT)
        return True
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"unit-alert: the city did not take {event} ({e})", file=sys.stderr)
        return False


def updates(fault):
    """Marble's updates on this fault as (state, note), oldest first; [] when
    there are none or the city does not answer."""
    try:
        out = run("podman", "exec", "-w", CITY, CONTAINER, "gc", "events", "--type", UPDATE_EVENT,
                  "--since", f"{WINDOW // 60 + 15}m", "--payload-match", f"fault={fault}",
                  timeout=EVENT_TIMEOUT)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        try:
            payload = json.loads(line).get("payload") or {}
        except (ValueError, AttributeError):
            continue
        if isinstance(payload, dict) and payload.get("fault") == fault:
            found.append((str(payload.get("state") or "working"), str(payload.get("note") or "").strip()))
    return found


def new_run(unit, invocation):
    """The unit's run since the failed one, when it is healthy: (its
    InvocationID, True when it finished with success). None when there is no
    new run, it is not healthy, or systemd does not answer."""
    try:
        state = unit_state(unit)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None
    if not state["invocation"] or state["invocation"] == invocation:
        return None
    if state["active"] == "inactive" and state["result"] == "success":
        return state["invocation"], True
    if state["active"] in ("active", "reloading"):
        return state["invocation"], False
    return None


def still_failed(unit):
    """True when systemd shows the unit failed now, or does not answer."""
    try:
        return unit_state(unit)["active"] in ("failed", "")
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return True


def watch(unit, invocation, fault, sleep=time.sleep, clock=time.monotonic):
    """Wait up to WINDOW for Marble. Returns (outcome, notes): outcome is
    "fixed", "explained", "recovered" or "deadline"."""
    end = clock() + WINDOW
    notes = []
    steady = None  # (InvocationID, when it was first seen up)
    while True:
        found = updates(fault)
        notes = [note for _, note in found if note]
        for state, _ in reversed(found):
            if state in ("fixed", "explained"):
                return state, notes
        run_now = new_run(unit, invocation)
        if run_now and run_now[1]:
            return "recovered", notes
        if not run_now:
            steady = None
        elif steady and steady[0] == run_now[0]:
            if clock() - steady[1] >= STABLE:
                return "recovered", notes
        else:
            steady = (run_now[0], clock())
        left = end - clock()
        if left <= 0:
            return "deadline", notes
        sleep(min(POLL, left))


def said(notes):
    """Marble's notes as lines for Tao, the newest kept when they run long."""
    text = "\n".join(f"- {note}" for note in notes)
    return text if len(text) <= NOTES else "…" + text[-(NOTES - 1):]


def relay(subject, body, dedup, silent=False):
    """Send through Marble's relay: "sent", "timeout" (Podman did not answer in
    time, and the mail may have gone out) or "down"."""
    try:
        run("podman", "exec", "-w", CITY, CONTAINER, "gc", "mail", "send", "human",
            "-s", ("[silent] " if silent else "") + f"Marble: {subject}", "-m", body,
            "--dedup", dedup, timeout=60)
        return "sent"
    except subprocess.TimeoutExpired as e:
        print(f"unit-alert: the relay did not answer in time ({e})", file=sys.stderr)
        return "timeout"
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"unit-alert: the relay did not take the alert ({e})", file=sys.stderr)
        return "down"


def direct(subject, body, silent=False):
    """Send straight to Telegram. Never prints the token or the request URL."""
    try:
        token = run("podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}",
                    SECRET).strip()
        payload = json.dumps({"chat_id": CHAT_ID, "text": f"{subject}\n\n{body}"[:4096],
                              "link_preview_options": {"is_disabled": True},
                              "disable_notification": silent}).encode()
        request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                         data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response).get("ok") is True
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, urllib.error.URLError) as e:
        reason = getattr(e, "code", None) or type(e).__name__
        print(f"unit-alert: Telegram did not take the alert ({reason})", file=sys.stderr)
        return False


def deliver(subject, body, dedup, silent=False):
    """Whether the relay or Telegram took the alert, in up to SEND_TRIES rounds
    that all end within SEND_BUDGET seconds of the first."""
    start = time.monotonic()
    def no_time_for(seconds):
        return time.monotonic() - start + seconds > SEND_BUDGET
    for attempt in range(1, SEND_TRIES + 1):
        state = relay(subject, body, dedup, silent)
        if state == "sent":
            return True
        # The last round: Telegram now, whatever the relay said.
        last = attempt == SEND_TRIES or no_time_for(SEND_PAUSE + ROUND_COST)
        if (state == "down" or last) and direct(subject, body, silent):
            return True
        if last or no_time_for(SEND_PAUSE + ROUND_COST):
            return False
        print(f"unit-alert: trying again in {SEND_PAUSE} s", file=sys.stderr)
        time.sleep(SEND_PAUSE)
    return False


def main(argv, sleep=time.sleep, clock=time.monotonic):
    if len(argv) != 2:
        print("usage: unit-alert.py UNIT", file=sys.stderr)
        return 2
    unit = argv[1]
    if unit.startswith(SELF):  # the drop-in exempts it; never alert on an alert
        print(f"unit-alert: {unit} is an alert itself; nothing sent")
        return 0
    try:
        state = unit_state(unit)
        if state["transient"]:
            print(f"unit-alert: {unit} is a transient unit; nothing sent")
            return 0
        lines = run_lines(state)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        state, lines = {"result": "", "status": "", "invocation": "", "tag": ""}, [
            f"(cannot read the unit's state or journal: {e})"]
    host = socket.gethostname().split(".")[0]
    subject, body = message(unit, state, lines, host)
    run_id = state["invocation"][:12] or str(int(time.time()))
    fault = re.sub(r"[^a-z0-9]+", "-", f"fleet-alert-{unit}-{run_id}".lower())
    where = f"{host}/{unit}"
    payload = {"fault": fault, "kind": "unit-failed", "host": host, "unit": unit,
               "result": state["result"], "status": state["status"],
               "invocation": state["invocation"], "journal_tag": state["tag"],
               "alert": body, "deadline_minutes": WINDOW // 60}
    if not emit(FAULT_EVENT, where, subject, payload):
        body += "\n\nMarble's factory did not take the fault, so this alert comes at once."
        return sent(unit, deliver(subject, body, fault))
    print(f"unit-alert: woke Marble for {unit} (fault {fault}); waiting up to {WINDOW // 60} minutes")
    outcome, notes = watch(unit, state["invocation"], fault, sleep, clock)
    if outcome == "recovered":
        print(f"unit-alert: {unit} runs again and is healthy; nothing sent")
        return 0
    if outcome in ("fixed", "explained"):
        note = said(notes) or "(Marble wrote no note.)"
        title = f"{host}: {unit} failed; Marble {outcome} it"
        quiet = outcome == "fixed" and not still_failed(unit)
        if outcome == "fixed" and not quiet:  # Marble's word alone is not enough
            title = f"{host}: {unit} failed; Marble says it fixed it, but it still shows failed"
        return sent(unit, deliver(title, f"{note}\n\nOn {host}: journalctl --user -u {unit}",
                                  f"{fault}-{outcome}", silent=quiet))
    tried = said(notes) or "- Marble reported no work on it."
    body += (f"\n\nMarble had {WINDOW // 60} minutes and did not fix or explain it. "
             f"What Marble reported:\n{tried}")
    ok = deliver(subject, body, fault)
    emit(ESCALATED_EVENT, where, f"{subject}: Tao was told", {"fault": fault, "told": ok})
    return sent(unit, ok)


def sent(unit, ok):
    if ok:
        print(f"unit-alert: sent the alert for {unit}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
