#!/usr/bin/env python3
"""Notice a production agent that stays suspended with no recorded reason
(bead home-manager-832c.11.1: the runner and the maintainer were suspended at
2026-11-27 04:41 UTC, and nothing reported it for the next two and a half
days).

`gc agent suspend <name>` writes suspended=true into that agent's durable
config. It writes no event and keeps no time of its own, and `gc resume`
restores the city preference only: it never clears a per-agent flag. A
suspension can therefore outlive the reason for it in silence, and `gc status`
reports the city rather than the agents, so a suspended agent looks exactly
like an idle one.

The suspension-watch order runs this every 10 minutes, with no model. A hold
that is meant to last is recorded as an open bead with marble.hold=<agent>,
whose notes say why and until when; while that bead is open the watch stays
quiet. A suspension with no such bead wakes Marble first (ticket #1105): after
GRACE the watch emits one homelab.fault for the episode, and an agent starts.
Resuming the agent or recording a hold is the fix or the explanation, and
either one quiets the watch. When neither has happened 30 minutes later
(faults.WINDOW_MINUTES), or the city did not take the fault, the suspension is
mailed to `human` once: `gc mail
--dedup` suppresses the send while that message is still live in the mailbox,
and the telegram relay marks it read but never archives it, so an episode
mails once and alerts again only if Tao archives the message, or if the flag
is cleared and set again (which starts a new episode).
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
import faults  # noqa: E402
from workflows import CITY, deadline, run  # noqa: E402

# The city's own agents: the two a pass needs. A pack agent is its own pack's
# to keep, and a pool agent is suspended by its pool.
AGENTS = ("runner", "maintainer")
GRACE = timedelta(minutes=15)  # long enough for a suspend, a repair and a resume
WINDOW = timedelta(minutes=faults.WINDOW_MINUTES)  # Marble's time before Tao hears
HOST = "loving-kypris"
SUSPENDED = re.compile(r"^[ \t]*suspended[ \t]*=[ \t]*true", re.MULTILINE)

# Every timeout here fits the order's 120 s in a normal run: one list (15 s)
# plus, per agent, its hold query (15 s) and then its fault (15 s) or its mail
# (25 s), is at most 95 s. A run that must both wake Marble and mail Tao for
# both agents (the city refused the fault) could need 125 s; workflows.deadline
# cuts it, and the next run sends what is left.
ORDER_TIMEOUT = 120  # orders/suspension-watch.toml timeout
LIST_TIMEOUT = 15
MAIL_TIMEOUT = 25

# /srv/marble is the openclaw_marble_work named volume and /home/marble is
# openclaw_marble_home, so this file survives a container recreated from a new
# image. It sits outside the city tree (marble/city-apply.sh rewrites that,
# and .gc/ is gc's), and outside the tracked files (the apply manifest drops
# anything it copies but no longer tracks). Keeping our own first sighting
# matters because every `gc agent suspend` rewrites agent.toml atomically:
# its mtime is the last write, not the start of the suspension.
STATE = Path(os.environ.get("MARBLE_SUSPENSION_STATE")
             or "/srv/marble/state/suspension-watch.json")


def suspended_agents():
    """The production agents whose own durable config says suspended, by name.

    `gc agent list` reports *effective* suspension, which is also true while
    the whole city is suspended. A city or rig suspension leaves no per-agent
    flag and no reason to alert, so the file must carry the flag too."""
    listing = json.loads(run("gc", "agent", "list", "--json",
                             timeout=LIST_TIMEOUT) or "{}")
    return [a["name"] for a in listing.get("agents") or []
            if a.get("name") in AGENTS and a.get("scope") == "city"
            and a.get("suspended") and flagged(a["name"])]


def flagged(name):
    """True when this city agent's own config carries suspended = true."""
    path = CITY / "agents" / name / "agent.toml"
    try:
        return bool(SUSPENDED.search(path.read_text()))
    except OSError:
        return False


def load_state(field="agents"):
    """{agent: first seen} from the previous run; {} when absent or unreadable.
    field="faulted" reads {agent: the episode's first sighting} for each
    episode that already woke Marble."""
    try:
        data = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}
    seen = {}
    for name, at in ((data.get(field) if isinstance(data, dict) else None) or {}).items():
        try:
            when = datetime.fromisoformat(at)
        except (TypeError, ValueError):
            continue
        seen[name] = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return seen


def save_state(seen, faulted=None):
    """Record first sightings, and the episodes that woke Marble, atomically."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(STATE.suffix + ".tmp")
    tmp.write_text(json.dumps({"agents": {n: t.isoformat() for n, t in seen.items()},
                               "faulted": {n: t.isoformat() for n, t in (faulted or {}).items()}},
                              indent=2) + "\n")
    tmp.replace(STATE)


def holds(name):
    """The beads that record a hold on this agent, if any. Blocked counts as
    open: the hold is still in force while its work waits on something."""
    found = {}
    for status in ("open", "in_progress", "blocked"):
        out = run("gc", "ready", "--status", status, "--json", "--limit", "0",
                  "--metadata-field", f"marble.hold={name}", timeout=LIST_TIMEOUT).strip()
        for b in (json.loads(out) if out else []):
            if b.get("status") in ("open", "in_progress", "blocked"):
                found[b["id"]] = b
    return list(found)


def wake_due(age):
    """True when a suspension of this age wakes Marble."""
    return age >= GRACE


def due(age):
    """True when a suspension of this age is worth a mail: Marble had WINDOW
    and the agent is still suspended with no hold. The mail is sent again on
    every run, and `gc mail --dedup` suppresses it while the previous one is
    still live in human's mailbox, so an episode mails once."""
    return age >= GRACE + WINDOW


def wake(name, age, started):
    """Emit this episode's homelab.fault. True when the city took it."""
    fault = key(name, started)
    return faults.emit(run, f"{HOST}/marble:{name}", f"Marble's {name} is suspended with no recorded hold",
                       faults.payload(fault, "agent-suspended", HOST, f"marble:{name}",
                                      "suspension-watch mails Tao when it lasts 30 minutes more",
                                      suspended_minutes=int(age.total_seconds() // 60),
                                      fix=f"gc agent resume {name}, or record a hold bead "
                                          f"with marble.hold={name}"))


def key(name, started):
    """The dedup key of one suspension episode, from the watch's first sighting
    of it: a flag cleared and set again is a new alert."""
    return f"marble-suspension-{name}-{int(started.timestamp())}"


def said(age):
    days, hours = age.days, age.seconds // 3600
    if not days:
        if hours:
            return plural(hours, "hour")
        return plural(max(age.seconds // 60, 1), "minute")
    return f"{plural(days, 'day')} {plural(hours, 'hour')}"


def plural(count, unit):
    return f"{count} {unit}" + ("" if count == 1 else "s")


def body(name, age):
    return (f"Marble's {name} is suspended, for {said(age)}, by a durable per-agent flag. "
            f"No open bead records a hold on it, so nothing says why.\n\n"
            f"The flag lives in agents/{name}/agent.toml. `gc resume` restores the city "
            f"preference and leaves it in place, so resuming the city does not restart this "
            f"agent.\n\n"
            f"To restart it: podman exec -w /srv/marble/city marble gc agent resume {name}\n"
            f"If the hold is deliberate, record it so this watch stays quiet: "
            f"bd create \"Marble hold: {name}\" --notes \"<why, and until when>\" "
            f"--metadata '{{\"marble.hold\":\"{name}\"}}', and close that bead when the hold ends.")


def mail(name, age, started):
    """Mail the alert unless --dedup still holds a live copy. True when this
    run created the message, False when it was suppressed."""
    out = run("gc", "mail", "send", "human", "-s", f"Marble: {name} is suspended",
              "-m", body(name, age), "--dedup", key(name, started), "--json",
              timeout=MAIL_TIMEOUT)
    line = (out.strip().splitlines() or ["{}"])[-1]
    return not json.loads(line).get("already_done")


def why(e):
    """One short line for a failed gc or bd call."""
    if isinstance(e, subprocess.TimeoutExpired):
        return f"no answer within {e.timeout} s"
    text = (e.stderr or "").strip()
    return (text.splitlines() or [f"exit {e.returncode}"])[-1][:200]


def main(now=None):
    now = now or datetime.now(timezone.utc)
    seen, faulted, acted, failed = load_state(), load_state("faulted"), [], 0
    try:
        suspended = suspended_agents()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        print(f"suspension-watch: cannot read the agents: {why(e)}", file=sys.stderr)
        return 1
    for name in suspended:
        started = seen.setdefault(name, now)  # first sighting, never the file's mtime
        try:
            if holds(name):
                continue  # a recorded hold explains it
            age = now - started
            if not wake_due(age):
                continue
            if faulted.get(name) != started:
                if wake(name, age, started):
                    faulted[name] = started
                    acted.append(f"{name}: suspended {said(age)} with no recorded hold; woke Marble")
                else:
                    print(f"suspension-watch: {name}: the city did not take the fault; "
                          f"mailing Tao now", file=sys.stderr)
            if not due(age) and faulted.get(name) == started:
                continue  # Marble's 30 minutes are still running
            if mail(name, age, started):
                acted.append(f"{name}: suspended {said(age)} with no recorded hold; mailed Tao")
            else:
                acted.append(f"{name}: suspended {said(age)} with no recorded hold; "
                             f"already mailed Tao")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            print(f"suspension-watch: {name}: {why(e)}", file=sys.stderr)
            failed += 1
    seen = {n: t for n, t in seen.items() if n in suspended}  # drop what cleared
    faulted = {n: t for n, t in faulted.items() if seen.get(n) == t}
    try:
        save_state(seen, faulted)
    except OSError as e:
        print(f"suspension-watch: cannot record first seen: {e}", file=sys.stderr)
        failed += 1
    for line in acted:
        print(f"suspension-watch: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
