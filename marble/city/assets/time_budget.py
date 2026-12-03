#!/usr/bin/env python3
"""Native wall-time and UTC window cutoff guards for Marble steps (home-manager-832c.11.7).

Exit codes:
  0  - within budget / window open
  78 - EX_CONFIG / soft cutoff reached (do not start destructive/late work; stop cleanly)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import sys

from exitcodes import EX_CONFIG as EX_CUTOFF
PRE_UPDATE_CHANGE_CUTOFF_UTC = (23, 30)  # Stop starting new changes 30m before 00:00 auto-update
MIGRATION_CUTOFF_UTC = (23, 15)          # Stop starting migrations/deletions after 23:15 UTC


def _utc_now(override: str | None = None) -> datetime:
    if override:
        s = override.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def check_step_wall_time(started_at: str, max_seconds: int, *, now: datetime | None = None) -> dict:
    """Return {ok, elapsed_s, max_seconds, reason} for a step's wall-time budget."""
    cur = now or _utc_now()
    start = _utc_now(started_at)
    elapsed = max(0.0, (cur - start).total_seconds())
    ok = elapsed <= max_seconds
    return {
        "ok": ok,
        "elapsed_s": round(elapsed, 2),
        "max_seconds": max_seconds,
        "reason": "" if ok else f"step wall-time {elapsed:.0f}s exceeded budget {max_seconds}s",
    }


def check_utc_cutoff(cutoff_hm: tuple[int, int], *, now: datetime | None = None,
                     window_start_hour: int = 21) -> dict:
    """Enforce a late-evening UTC cutoff (default window 21:00..23:59 UTC).

    Inside the pre-midnight window [window_start_hour:00, 23:59], times at or
    after cutoff_hm return ok=False (exit 78) so late changes/migrations do not
    collide with the 00:00 UTC podman-auto-update window.
    """
    cur = now or _utc_now()
    cur_hm = (cur.hour, cur.minute)
    in_evening = cur.hour >= window_start_hour
    past_cutoff = in_evening and cur_hm >= cutoff_hm
    return {
        "ok": not past_cutoff,
        "now_utc": cur.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff_utc": f"{cutoff_hm[0]:02d}:{cutoff_hm[1]:02d}",
        "reason": "" if not past_cutoff else (
            f"UTC time {cur.strftime('%H:%M')} is past cutoff {cutoff_hm[0]:02d}:{cutoff_hm[1]:02d} UTC"
        ),
    }


def check_pre_update_change_cutoff(*, now: datetime | None = None) -> dict:
    return check_utc_cutoff(PRE_UPDATE_CHANGE_CUTOFF_UTC, now=now)


def check_migration_cutoff(*, now: datetime | None = None) -> dict:
    return check_utc_cutoff(MIGRATION_CUTOFF_UTC, now=now)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Marble native time-budget and UTC cutoff guard")
    sub = p.add_subparsers(dest="cmd", required=True)

    sw = sub.add_parser("step-wall")
    sw.add_argument("--started-at", required=True)
    sw.add_argument("--max-seconds", type=int, required=True)
    sw.add_argument("--now", default=None)

    sp = sub.add_parser("pre-update-cutoff")
    sp.add_argument("--now", default=None)

    sm = sub.add_parser("migration-cutoff")
    sm.add_argument("--now", default=None)

    args = p.parse_args(argv)
    now = _utc_now(args.now) if args.now else None
    if args.cmd == "step-wall":
        res = check_step_wall_time(args.started_at, args.max_seconds, now=now)
    elif args.cmd == "pre-update-cutoff":
        res = check_pre_update_change_cutoff(now=now)
    else:
        res = check_migration_cutoff(now=now)

    print(json.dumps(res, sort_keys=True))
    return 0 if res["ok"] else EX_CUTOFF


if __name__ == "__main__":
    raise SystemExit(main())
