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
quiet. A suspension with no such bead is mailed to `human` once at GRACE and
then at most once a day, so a Telegram message arrives before the next pass
silently does nothing.
"""
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import CITY, run  # noqa: E402

# The city's own agents: the two a pass needs. A pack agent is its own pack's
# to keep, and a pool agent is suspended by its pool.
AGENTS = ("runner", "maintainer")
GRACE = timedelta(minutes=15)  # long enough for a suspend, a repair and a resume
SUSPENDED = re.compile(r"^[ \t]*suspended[ \t]*=[ \t]*true", re.MULTILINE)


def suspended_agents():
    """The production agents whose durable config says suspended, by name."""
    listing = json.loads(run("gc", "agent", "list", "--json") or "{}")
    return [a["name"] for a in listing.get("agents") or []
            if a.get("name") in AGENTS and a.get("suspended")]


def since(name):
    """The write that set the flag, from the agent file's mtime, or None when
    the file that a city-scope agent is read from doesn't carry the flag (a rig
    or a pack patch set it some other way, and then there is no mtime to read)."""
    path = CITY / "agents" / name / "agent.toml"
    if not path.exists() or not SUSPENDED.search(path.read_text()):
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


def holds(name):
    """The open beads that record a hold on this agent, if any."""
    out = run("bd", "list", "--json", "--status", "open,in_progress", "--limit", "0",
              "--metadata-field", f"marble.hold={name}").strip()
    return [b["id"] for b in (json.loads(out) if out else [])
            if b.get("status") in ("open", "in_progress")]


def due(age):
    """True when a suspension of this age is worth a mail. The mail is sent
    again on every run, and `gc mail --dedup` suppresses it while the previous
    one is still live, so an episode mails once and re-alerts only after Tao
    archives that message."""
    return age >= GRACE


def key(name, started):
    """The dedup key of one suspension episode: a new write that sets the flag
    again is a new alert."""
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
    subprocess.run(["gc", "mail", "send", "human", "-s", f"Marble: {name} is suspended",
                    "-m", body(name, age), "--dedup", key(name, started)],
                   cwd=CITY, capture_output=True, timeout=60, check=True)


def main():
    now = datetime.now(timezone.utc)
    acted, failed = [], 0
    for name in suspended_agents():
        started = since(name)
        if started is None or holds(name):
            continue  # no readable flag, or a recorded hold explains it
        age = now - started
        if not due(age):
            continue
        try:
            mail(name, age, started)
            acted.append(f"{name}: suspended {said(age)} with no recorded hold; mailed Tao")
        except subprocess.CalledProcessError as e:
            print(f"suspension-watch: {name} mail not sent: {(e.stderr or '').strip()[-200:]}",
                  file=sys.stderr)
            failed += 1
    for line in acted:
        print(f"suspension-watch: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
