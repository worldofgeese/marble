#!/usr/bin/env python3
"""Tell Tao on Telegram, within minutes, that a host unit failed, and why.

A host unit that must not fail silently names this alert in its [Unit]
section (bead home-manager-832c.8.9.1):

    OnFailure=fleet-alert@%n.service

systemd starts fleet-alert@<unit>.service when the unit enters the failed
state, and that runs `unit-alert.py <unit>` from the pinned commit. Before
this, a failed mother-recovery-checkpoint run was only noticed when paphos saw
its heartbeat older than 36 hours.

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
systemd cannot read a journal or send a Telegram message.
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
SEND_BUDGET = 540  # seconds from the start; fleet-alert@.service allows 10 minutes
# A round at worst: the relay's 60 s, the token's 60 s, and Telegram's 30 s for
# each of connect, TLS and read.
ROUND_COST = 210


def run(*args, timeout=60):
    proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} exited {proc.returncode}")
    return proc.stdout


def unit_state(unit):
    """The failed unit's Result, exit status, last InvocationID and journal tag."""
    out = run("systemctl", "--user", "show", unit, "-p", "Result", "-p", "ExecMainStatus",
              "-p", "InvocationID", "-p", "Environment")
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    env = dict(a.split("=", 1) for a in shlex.split(props.get("Environment", "")) if "=" in a)
    return {"result": props.get("Result", ""), "status": props.get("ExecMainStatus", ""),
            "invocation": props.get("InvocationID", ""), "tag": env.get(TAG_VARIABLE, "")}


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


def relay(subject, body, dedup):
    """Send through Marble's relay: "sent", "timeout" (Podman did not answer in
    time, and the mail may have gone out) or "down"."""
    try:
        run("podman", "exec", "-w", CITY, CONTAINER, "gc", "mail", "send", "human",
            "-s", f"Marble: {subject}", "-m", body, "--dedup", dedup, timeout=60)
        return "sent"
    except subprocess.TimeoutExpired as e:
        print(f"unit-alert: the relay did not answer in time ({e})", file=sys.stderr)
        return "timeout"
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"unit-alert: the relay did not take the alert ({e})", file=sys.stderr)
        return "down"


def direct(subject, body):
    """Send straight to Telegram. Never prints the token or the request URL."""
    try:
        token = run("podman", "secret", "inspect", "--showsecret", "--format", "{{.SecretData}}",
                    SECRET).strip()
        payload = json.dumps({"chat_id": CHAT_ID, "text": f"{subject}\n\n{body}"[:4096],
                              "link_preview_options": {"is_disabled": True}}).encode()
        request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                         data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response).get("ok") is True
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, urllib.error.URLError) as e:
        reason = getattr(e, "code", None) or type(e).__name__
        print(f"unit-alert: Telegram did not take the alert ({reason})", file=sys.stderr)
        return False


def deliver(subject, body, dedup, start):
    """Whether the relay or Telegram took the alert, in up to SEND_TRIES rounds
    that all end within SEND_BUDGET seconds of start."""
    def no_time_for(seconds):
        return time.monotonic() - start + seconds > SEND_BUDGET
    for attempt in range(1, SEND_TRIES + 1):
        state = relay(subject, body, dedup)
        if state == "sent":
            return True
        # The last round: Telegram now, whatever the relay said.
        last = attempt == SEND_TRIES or no_time_for(SEND_PAUSE + ROUND_COST)
        if (state == "down" or last) and direct(subject, body):
            return True
        if last or no_time_for(SEND_PAUSE + ROUND_COST):
            return False
        print(f"unit-alert: trying again in {SEND_PAUSE} s", file=sys.stderr)
        time.sleep(SEND_PAUSE)
    return False


def main(argv):
    start = time.monotonic()
    if len(argv) != 2:
        print("usage: unit-alert.py UNIT", file=sys.stderr)
        return 2
    unit = argv[1]
    try:
        state = unit_state(unit)
        lines = run_lines(state)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        state, lines = {"result": "", "status": "", "invocation": "", "tag": ""}, [
            f"(cannot read the unit's state or journal: {e})"]
    host = socket.gethostname().split(".")[0]
    subject, body = message(unit, state, lines, host)
    run_id = state["invocation"][:12] or str(int(time.time()))
    dedup = re.sub(r"[^a-z0-9]+", "-", f"fleet-alert-{unit}-{run_id}".lower())
    if deliver(subject, body, dedup, start):
        print(f"unit-alert: sent the alert for {unit}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
