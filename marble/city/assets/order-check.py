#!/usr/bin/env python3
"""The check of Marble's condition orders: one pass or request at a time
(spec: Forgejo issue #27, "Requests"; built in issue #35).

Gas City keeps each order to one open run, but not two orders apart, and a
cron order can't wait. So requests and the scheduled passes are condition
orders, and this check fires one only while no pass or request is open:

    order-check.py request
        due when a request waits -- an open `marble` issue that kypris opened
        or an open `marble-self` bead Marble filed (assets/intake.py, ADR-0006
        §3) -- and no scheduled pass is due: a pass that comes due first goes
        first.
    order-check.py pass <formula> <from> <until>
        due from <from> to <until> (UTC, HH:MM) on a day when <formula> hasn't
        started since <from>: a pass that comes due during a request starts
        when the request ends, if that is before <until>.

A background workflow (model-rank) never holds a pass or a request back: a long
one must not eat a scheduled window (bead home-manager-832c.11.17). It yields
instead: model_rank.py --status asks background_waits() and stays not due while
a pass or request is open or a scheduled pass is due.

Exit 0 fires the order; Gas City reads any other exit as "not due" and checks
again next tick. The exits keep the contract of assets/exitcodes.py (bead
home-manager-832c.11.16): 1 not due, 75 bd or Forgejo did not answer (the next
tick may), 78 the check cannot work (bad arguments, an unreadable order file,
no Forgejo token). A 78 also emits the gc event marble.order.check_broken,
since a check that is broken for good would otherwise hold its order back
without a word.
"""
import json
import shlex
import subprocess
import sys
import tomllib
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import CITY, budget, deadline, run, workflows  # noqa: E402
import intake  # noqa: E402
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL, enable_events, report_broken  # noqa: E402

FORGEJO = f"https://paphos.hound-celsius.ts.net/api/v1/repos/{STATE_REPO.issues}"
TOKEN = Path("/run/secrets/marble_forgejo_token")
# Only Tao's account opens issue requests: OpenClaw files them as kypris. Anyone
# else's issue, labelled or not, is never a request. Marble's own requests are
# `marble-self` beads (assets/intake.py).
REQUESTER = intake.REQUESTER
# Workflows that yield to the passes and requests instead of holding them back.
BACKGROUND = {"model-rank"}
# The check's deadline: orders/*-pass.toml and marble-request.toml check_timeout.
CHECK_TIMEOUT = 60
FORGEJO_TIMEOUT = 20
# A pass window opens and closes on one UTC day.
HISTORY = timedelta(days=1)


def created(bead):
    return datetime.fromisoformat(bead["created_at"]).astimezone(timezone.utc)


def slot(now, hhmm):
    h, m = map(int, hhmm.split(":"))
    return now.replace(hour=h, minute=m, second=0, microsecond=0)


def pass_due(now, history, formula, start, until):
    """history() lists every workflow; it is read only inside the window."""
    start, until = slot(now, start), slot(now, until)
    if not start <= now < until:
        return False
    return not any(name == formula and created(b) >= start for b, name in history())


def scheduled_passes():
    """The pass orders: (formula, from, until) from their checks."""
    for path in sorted((CITY / "orders").glob("*.toml")):
        order = tomllib.loads(path.read_text()).get("order", {})
        args = shlex.split(order.get("check", ""))
        if order.get("enabled", True) and len(args) == 6 and args[1].endswith("order-check.py") \
                and args[2] == "pass":
            yield args[3], args[4], args[5]


def recent_history(now):
    """history() for pass_due: the workflows created in the last HISTORY, read
    once and only when asked. A window opens today at or before now, so an older
    root can never count, and the full list grows with every pass ever run (bead
    home-manager-832c.11.13)."""
    roots = []

    def history():
        if not roots:
            roots.extend(workflows(include_closed=True, created_after=now - HISTORY))
        return roots
    return history


def foreground(listed):
    """The open workflows a pass or request waits for: not the background ones."""
    return [b["id"] for b, name in listed if name not in BACKGROUND]


def background_waits(now=None, listed=None, history=None):
    """Why a background workflow must not start now, or None when it may."""
    now = now or datetime.now(timezone.utc)
    busy = foreground(workflows() if listed is None else listed)
    if busy:
        return f"{', '.join(busy)} is open"
    if history is None:
        history = recent_history(now)
    due = [f for f, s, u in scheduled_passes() if pass_due(now, history, f, s, u)]
    return f"{due[0]} is due" if due else None


class Broken(Exception):
    """The check cannot work until someone fixes it (exit 78)."""


def open_requests():
    try:
        token = TOKEN.read_text().strip()
    except OSError as e:
        raise Broken(f"no Forgejo token at {TOKEN} ({type(e).__name__})") from e
    req = urllib.request.Request(
        f"{FORGEJO}/issues{intake.ISSUE_QUERY}&limit=50",
        headers={"Authorization": f"token {token}", "Accept": "application/json",
                 "User-Agent": "marble"})
    with urllib.request.urlopen(req, timeout=budget(FORGEJO_TIMEOUT)) as res:
        return json.load(res)


def self_filed():
    """The open `marble-self` beads in the city store (ADR-0006 §3)."""
    out = run("gc", "bd", *intake.SELF_QUERY, "--json").strip()
    return json.loads(out) if out else []


def check(argv):
    now = datetime.now(timezone.utc)
    history = recent_history(now)
    busy = foreground(workflows())
    if busy:
        print(f"waits: {', '.join(busy)} is open")
        return EX_REFUSED
    if argv[:1] == ["pass"] and len(argv) == 4:
        if pass_due(now, history, *argv[1:]):
            print(f"due: {argv[1]}")
            return EX_OK
        return EX_REFUSED
    if argv == ["request"]:
        due = [f for f, s, u in scheduled_passes() if pass_due(now, history, f, s, u)]
        if due:
            print(f"waits: {due[0]} is due")
            return EX_REFUSED
        waiting = intake.requests(open_requests(), self_filed())
        if waiting:
            print(f"due: request {intake.name(waiting[0][0])}")
            return EX_OK
        return EX_REFUSED
    raise Broken("usage: order-check.py request | pass <formula> <HH:MM> <HH:MM>, "
                 f"not {' '.join(argv) or 'nothing'}")


def main(argv):
    order = (argv[1] if argv[:1] == ["pass"] and len(argv) > 1
             else "marble-request" if argv[:1] == ["request"] else "order-check")
    try:
        return check(argv)
    except (Broken, tomllib.TOMLDecodeError) as e:
        print(f"order-check: {e}", file=sys.stderr)
        report_broken(order, f"order-check.py exits {EX_CONFIG}: {e}")
        return EX_CONFIG
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        # bd, gc or Forgejo did not answer, or answered garbage: the next tick may do better.
        print(f"order-check: no answer ({type(e).__name__}: {str(e)[:200]})", file=sys.stderr)
        return EX_TEMPFAIL


if __name__ == "__main__":
    deadline(CHECK_TIMEOUT)  # in the order only, never in a test that calls main()
    enable_events()
    sys.exit(main(sys.argv[1:]))
