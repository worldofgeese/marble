#!/usr/bin/env python3
"""Claim beads: which agent works on which unit (ticket #1106, spec #1104 §5).

A claim is one bead per target, titled `claim: <target>` and labelled
`marble-claim`. A target is a unit (`loving-kypris/foundryvtt`) or a whole
machine (`loving-kypris/*`), which conflicts with every unit claim on that
machine. An incident agent claims a set of units at once, all or none.

An agent takes a claim with bd's atomic claim (`bd update --claim`): the bead
goes in_progress, assigned to the agent. Two agents that create a bead for the
same target at the same moment both hold one; the older bead wins and the
newer one is closed, so exactly one agent keeps the target.

A claim lasts LEASE (45 minutes). The agent renews it while it works and
releases it when it is done. `sweep` (stall-watch runs it every tick) closes a
claim whose lease ran out or whose holder bead (the agent's own work bead) is
closed. A released claim is closed, never reopened, so an open claim bead is
never mistaken for ready work.

The pass's push step refuses a change to a claimed unit, and its undo step
reverts a deployed change whose unit a fault agent has claimed since.

Usage, from an agent's session in the city:
  unit_claims.py take --holder <bead> --actor <agent> <target>...
  unit_claims.py renew --holder <bead>
  unit_claims.py release --holder <bead>
  unit_claims.py list
  unit_claims.py sweep
take prints who holds a target when it is refused, and exits 1.
"""
import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workflows  # noqa: E402

HOST = "loving-kypris"
LABEL = "marble-claim"
LEASE = timedelta(minutes=45)
TARGET, HOLDER, UNTIL = "marble.claim", "marble.holder", "marble.lease_until"


class ClaimError(Exception):
    """bd did not answer, or answered something unreadable."""


def run(*args):
    try:
        return workflows.run("gc", "bd", *args)
    except (OSError, subprocess.SubprocessError) as e:
        detail = getattr(e, "stderr", "") or e
        raise ClaimError(f"gc bd {args[0]}: {str(detail).strip()[-200:]}") from None


def target(unit, host=HOST):
    """`host/unit` for a unit name; `.service` is dropped, other suffixes stay.
    A name that already has a host (`paphos/caddy`, `paphos/*`) is kept."""
    unit = unit.strip()
    if "/" in unit:
        name_host, name = unit.split("/", 1)
    else:
        name_host, name = host, unit
    if name.endswith(".service"):
        name = name[:-len(".service")]
    return f"{name_host}/{name}"


def conflicts(a, b):
    """Whether two targets cover the same unit."""
    if a == b:
        return True
    host_a, unit_a = a.split("/", 1)
    host_b, unit_b = b.split("/", 1)
    return host_a == host_b and "*" in (unit_a, unit_b)


def stamp(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text):
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def live(now=None):
    """Claims held now: dicts with id, target, actor, holder, until, created."""
    now = now or datetime.now(timezone.utc)
    try:
        beads = json.loads(run("list", "-l", LABEL, "--json", "--limit", "0") or "[]")
    except ValueError as e:
        raise ClaimError(f"bd's claim list is not JSON: {e}") from None
    held = []
    for bead in beads:
        meta = bead.get("metadata") or {}
        until = parse(meta.get(UNTIL, ""))
        if bead.get("status") != "in_progress" or not meta.get(TARGET):
            continue
        held.append({"id": bead["id"], "target": meta[TARGET], "actor": bead.get("assignee") or "",
                     "holder": meta.get(HOLDER, ""), "until": until,
                     "expired": until is None or until <= now,
                     "created": bead.get("created_at") or ""})
    held.sort(key=lambda c: (c["created"], c["id"]))
    return held


def blocking(targets, holder, now=None, claims=None):
    """The live claims of other holders that cover any of these targets."""
    claims = live(now) if claims is None else claims
    return [c for c in claims if c["holder"] != holder and not c["expired"]
            and any(conflicts(c["target"], t) for t in targets)]


def held_by_others(units, holder="", now=None):
    """For a gate: `target (held by actor for holder)` for each unit another
    agent holds. Raises ClaimError when bd does not answer."""
    targets = sorted({target(u) for u in units})
    return [f"{c['target']} (held by {c['actor'] or 'an agent'} for {c['holder'] or 'unknown work'})"
            for c in blocking(targets, holder, now)]


def _close(bead_id, reason):
    run("close", bead_id, "--force", "--reason", reason)


def take(targets, holder, actor, now=None):
    """Claim every target for holder, or none. Returns (taken ids, refusals):
    refusals name who holds what, and are empty when the claim succeeded."""
    now = now or datetime.now(timezone.utc)
    targets = sorted({target(t) for t in targets})
    refused = [f"{c['target']} is held by {c['actor'] or 'an agent'} for {c['holder'] or 'unknown work'}"
               for c in blocking(targets, holder, now)]
    if refused:
        return [], refused
    mine = {c["target"]: c["id"] for c in live(now) if c["holder"] == holder}
    taken = []
    until = stamp(now + LEASE)
    try:
        for t in targets:
            if t in mine:
                run("update", mine[t], "--set-metadata", f"{UNTIL}={until}")
                continue
            meta = json.dumps({TARGET: t, HOLDER: holder, UNTIL: until})
            out = run("create", f"claim: {t}", "-t", "task", "-l", LABEL, "--metadata", meta,
                      "-d", f"{actor} works on {t} for {holder}. Lease until {until}.", "--json")
            try:
                created = json.loads(out)
                bead_id = (created[0] if isinstance(created, list) else created)["id"]
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise ClaimError(f"bd create gave no bead id: {e}") from None
            taken.append(bead_id)
            run("update", bead_id, "--claim", "--actor", actor)
        # Two agents can create a claim for one target at once: the older wins.
        claims = live(now)
        lost = [c for c in claims if c["id"] in taken
                and any(o["holder"] != holder and not o["expired"] and conflicts(o["target"], c["target"])
                        and (o["created"], o["id"]) < (c["created"], c["id"]) for o in claims)]
        if lost:
            refused = [f"{c['target']} was claimed by another agent at the same moment" for c in lost]
    except ClaimError as e:
        refused = [str(e)]
    if refused:
        for bead_id in taken:
            try:
                _close(bead_id, "refused: " + "; ".join(refused)[:200])
            except ClaimError:
                pass  # its lease runs out, and the sweep closes it
        return [], refused
    return taken + [mine[t] for t in targets if t in mine], []


def renew(holder, now=None):
    """Push every claim of holder's lease to LEASE from now. Returns the ids."""
    now = now or datetime.now(timezone.utc)
    ids = [c["id"] for c in live(now) if c["holder"] == holder]
    for bead_id in ids:
        run("update", bead_id, "--set-metadata", f"{UNTIL}={stamp(now + LEASE)}")
    return ids


def release(holder, reason="released by its holder"):
    """Close every claim of holder. Returns the ids."""
    ids = [c["id"] for c in live() if c["holder"] == holder]
    for bead_id in ids:
        _close(bead_id, reason)
    return ids


def holder_closed(holder):
    """Whether the holder's work bead is closed or gone. False when unsure."""
    if not holder:
        return False
    try:
        shown = json.loads(run("show", holder, "--json"))
    except ClaimError as e:
        return "not found" in str(e).lower()
    except ValueError:
        return False
    shown = shown[0] if isinstance(shown, list) and shown else shown
    return isinstance(shown, dict) and shown.get("status") == "closed"


def sweep(now=None):
    """Close claims whose lease ran out or whose holder bead is closed.
    Returns one line per claim it closed."""
    now = now or datetime.now(timezone.utc)
    freed = []
    for c in live(now):
        if c["expired"]:
            why = f"its lease ran out at {stamp(c['until']) if c['until'] else 'an unknown time'}"
        elif holder_closed(c["holder"]):
            why = f"its holder {c['holder']} is closed"
        else:
            continue
        try:
            _close(c["id"], f"freed: {why}")
        except ClaimError as e:
            freed.append(f"{c['id']} ({c['target']}): could not free it: {e}")
            continue
        freed.append(f"{c['id']} ({c['target']}, {c['actor']}): freed, {why}")
    return freed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("take")
    p.add_argument("--holder", required=True)
    p.add_argument("--actor", required=True)
    p.add_argument("targets", nargs="+")
    for name in ("renew", "release"):
        sub.add_parser(name).add_argument("--holder", required=True)
    sub.add_parser("list")
    sub.add_parser("sweep")
    args = parser.parse_args(argv)
    try:
        if args.command == "take":
            ids, refused = take(args.targets, args.holder, args.actor)
            for line in refused:
                print(f"refused: {line}")
            if refused:
                return 1
            print(" ".join(ids))
        elif args.command == "renew":
            print(" ".join(renew(args.holder)) or "no claims to renew")
        elif args.command == "release":
            print(" ".join(release(args.holder)) or "no claims to release")
        elif args.command == "sweep":
            print("\n".join(sweep()) or "no claims to free")
        else:
            for c in live():
                state = "expired" if c["expired"] else f"until {stamp(c['until'])}"
                print(f"{c['target']}\t{c['actor']}\t{c['holder']}\t{state}\t{c['id']}")
    except ClaimError as e:
        print(f"claims: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
