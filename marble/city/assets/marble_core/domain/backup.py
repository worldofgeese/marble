"""Pure backup-gate and restore-receipt rules extracted from backup_gate.py.

Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations

from datetime import datetime, timezone

# Zerobyte reports timestamps in milliseconds. A millisecond stamp is above
# this from 2001 on, and a second stamp stays below it for 30,000 years.
MILLISECONDS: int = 10**12
RESTORE_MAX_AGE: int = 8 * 86400


def seconds(value: int) -> int:
    """Normalize a Zerobyte timestamp (ms or s) to seconds."""
    return value // 1000 if value >= MILLISECONDS else value


def utc(value: int | float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def flat(text: object) -> str:
    return " ".join(str(text).split())


def age_text(secs: int | float) -> str:
    s = max(int(secs), 0)
    if s >= 2 * 86400:
        return f"{s // 86400} d"
    if s >= 3600:
        return f"{s // 3600} h"
    return f"{s // 60} min"


def restore_line(entry: dict, *, max_age: int = RESTORE_MAX_AGE) -> str:
    """One sentence for a person: what the restore receipt proves."""
    if entry["problem"]:
        return f"Restore test: {entry['problem']}."
    return (
        f"Restore test: ok, {len(entry['databases'])} dumps restored on {utc(entry['created'])} "
        f"({age_text(entry['age'])} old; the limit is {age_text(max_age)})."
    )


def restore_problem_for(
    unit: str,
    row: dict,
    restore: dict | None,
    *,
    max_age: int = RESTORE_MAX_AGE,
) -> str | None:
    """Per-unit restore verdict: allow if all of this unit's receipt_databases passed."""
    if restore is None:
        return f"no restore-test receipt was read for {unit}"
    if not restore.get("found") or restore.get("created") is None:
        return restore.get("problem") or f"unreadable restore-test receipt for {unit}"
    if restore.get("age") is not None and restore["age"] > max_age:
        return restore["problem"]
    if restore.get("error"):
        return restore["problem"]
    rdbs = row.get("receipt_databases")
    if rdbs and restore.get("databases") is not None:
        failed = set(restore.get("failed") or [])
        present = set(restore.get("databases") or [])
        bad = [d for d in rdbs if d in failed]
        missing = [d for d in rdbs if d not in present]
        if not bad and not missing:
            return None
        parts = []
        if bad:
            parts.append("failed: " + ", ".join(bad))
        if missing:
            parts.append("missing from receipt: " + ", ".join(missing))
        return (
            f"the restore test of {utc(restore['created'])} did not prove {unit}'s "
            f"database(s) ({'; '.join(parts)})"
        )
    return restore.get("problem")
