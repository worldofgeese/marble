#!/usr/bin/env python3
"""Negative-memory tombstone ledger and failed-pass fixture capture (ADR-0009,
beads home-manager-832c.16.1 & .16.3).

Prevents free-tier models from repeating the same reverted change night after
night (e.g., 4x consecutive forgejo-runner reverts). Whenever undo.py reverts
a change, it records a tombstone with target files/units, title, failing check
reason, and revert SHA. context.py surfaces active tombstones into context.json
so classify reads them before proposing work, and checks/classify.py refuses
a plan that repeats one (bead home-manager-832c.17): a reworded title is the
same change when it touches the same unit and file (repeat_of).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:  # marble_core, when loaded by path
    sys.path.append(str(Path(__file__).resolve().parent))
from marble_core.domain.changes import repeats_change  # noqa: E402

DEFAULT_PATH = Path("/srv/marble/state/tombstones.json")
DEFAULT_CAPTURES = Path("/srv/marble/state/failed-passes")
MAX_TOMBSTONES = 50
MAX_CAPTURES = 20
DEFAULT_TTL_DAYS = 14


def ledger_path(path=None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("MARBLE_TOMBSTONES")
    return Path(env) if env else DEFAULT_PATH


def captures_dir(path=None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("MARBLE_FAILED_CAPTURES")
    return Path(env) if env else DEFAULT_CAPTURES


def _parse_ts(val: str) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_tombstones(path=None) -> list[dict]:
    p = ledger_path(path)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


def active_tombstones(path=None, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    out = []
    for row in load_tombstones(path):
        if not isinstance(row, dict):
            continue
        exp = _parse_ts(str(row.get("expires_at") or ""))
        if exp is None:  # a row without its expiry lasts the TTL from when it was recorded
            seen = _parse_ts(str(row.get("recorded_at") or ""))
            exp = seen + timedelta(days=DEFAULT_TTL_DAYS) if seen else None
        if exp is not None and exp > now:
            out.append(row)
    return out


def attempts_of(row: dict) -> int:
    """How many times the change failed, 1 when the row does not say."""
    try:
        return max(1, int(row.get("attempts") or 1))
    except (TypeError, ValueError):
        return 1


def _normalize_str_list(items) -> list[str]:
    """Normalize a path/unit collection without splitting a bare string into chars."""
    if not items:
        return []
    if isinstance(items, str):
        raw = [part.strip() for part in items.split(",")]
        return sorted({p for p in raw if p})
    if not isinstance(items, (list, tuple, set, frozenset)):
        return []
    out = set()
    for item in items:
        if isinstance(item, str):
            for part in item.split(","):
                part = part.strip()
                if part:
                    out.add(part)
    return sorted(out)


def _fingerprint(title: str, files: list[str], units: list[str]) -> str:
    norm_title = re.sub(r"\s+", " ", (title or "").strip().lower())
    return "|".join([norm_title, ",".join(_normalize_str_list(files)), ",".join(_normalize_str_list(units))])


def repeat_of(title: str, files, units, rows) -> dict | None:
    """The tombstone this change repeats, or None: the same fingerprint, or a
    reworded title on a common unit and file (marble_core repeats_change).
    When several match, the one with the most failures."""
    fp = _fingerprint(title, _normalize_str_list(files), _normalize_str_list(units))
    hits = [row for row in rows or [] if isinstance(row, dict)
            and (row.get("fingerprint") == fp or repeats_change(title, files, units, row))]
    return max(hits, key=attempts_of) if hits else None


def record_tombstone(
    pass_id: str,
    change_id: str,
    title: str,
    files: list[str],
    units: list[str],
    reason: str,
    revert_sha: str = "",
    ttl_days: int = DEFAULT_TTL_DAYS,
    path=None,
    now: datetime | None = None,
) -> dict:
    """Append or refresh a tombstone for a reverted change (atomic write)."""
    now = now or datetime.now(timezone.utc)
    rows = active_tombstones(path=path, now=now)
    fp = _fingerprint(title, files, units)
    # A reworded repeat refreshes the same tombstone and counts as one more
    # attempt. It keeps the first wording, so later repeats match the original.
    prev = repeat_of(title, files, units, rows)
    count = attempts_of(prev) + 1 if prev else 1
    rows = [r for r in rows if r is not prev and r.get("fingerprint") != fp]
    if prev:
        title = str(prev.get("title") or title)
        files = prev.get("files") or files
        units = prev.get("units") or units
        fp = str(prev.get("fingerprint") or fp)
    entry = {
        "fingerprint": fp,
        "pass": pass_id,
        "change": change_id,
        "title": title,
        "files": _normalize_str_list(files),
        "units": _normalize_str_list(units),
        "reason": (reason or "").strip()[:400],
        "revert_sha": revert_sha,
        "attempts": count,
        "recorded_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (now + timedelta(days=ttl_days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    # Keep the chain across reworded retries; expiry governs admission only.
    entry["problem_id"] = (prev or {}).get("problem_id") or (
        f"{prev['pass']}/{prev['change']}" if prev and prev.get('pass') and prev.get('change')
        else f"{pass_id}/{change_id}")
    if prev:
        fields = ("pass", "change", "recorded_at", "reason", "revert_sha")
        entry["prior_attempts"] = [*prev.get("prior_attempts", []),
                                   {k: prev.get(k) for k in fields}][-10:]
    rows.append(entry)
    rows = rows[-MAX_TOMBSTONES:]
    _atomic_write_json(ledger_path(path), rows)
    return entry


def capture_failed_pass(
    pass_dir: Path,
    pass_id: str,
    change_id: str,
    reason: str,
    dest_root=None,
) -> Path | None:
    """Save a sanitized replay fixture for a reverted/failed change (pi-autoresearch)."""
    root = captures_dir(dest_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        slug = f"{pass_id}-{change_id}".replace("/", "_")
        target = root / slug
        target.mkdir(parents=True, exist_ok=True)
        for name in ("plan.json", "context.json", f"{change_id}-undo.json",
                     f"{change_id}-settle-check-feedback.md", f"{change_id}-undo-check-feedback.md"):
            src = Path(pass_dir) / name
            if src.is_file():
                shutil.copy2(src, target / name)
        meta = {
            "pass": pass_id,
            "change": change_id,
            "reason": (reason or "").strip()[:500],
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        (target / "capture.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n")
        # Prune oldest captures beyond MAX_CAPTURES
        dirs = sorted([d for d in root.iterdir() if d.is_dir()],
                      key=lambda d: d.stat().st_mtime)
        for old in dirs[:-MAX_CAPTURES]:
            shutil.rmtree(old, ignore_errors=True)
        return target
    except OSError:
        return None
