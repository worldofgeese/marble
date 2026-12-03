#!/usr/bin/env python3
"""Phase 4 database version freshness & policy guards (home-manager-832c.8.7.1 & .8.7.2).

- Compares running PostgreSQL / Redis / TimescaleDB versions against registry tags
  to find newest_minor (same major) and next_major.
- Classifies DB minor bumps as version-bump (backup + restart) and DB major bumps
  as migration (full rehearsal).
- Forbids AutoUpdate=registry on database units.
"""
from __future__ import annotations

import re

SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([a-z0-9._-]+))?$", re.I)
DB_IMAGE_TOKENS = ("postgres", "timescale", "redis", "valkey", "mariadb", "mysql", "pgvector")


def parse_version(tag: str) -> tuple[int, int, int, str] | None:
    m = SEMVER_RE.match(str(tag or "").strip())
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2)) if m.group(2) is not None else 0
    patch = int(m.group(3)) if m.group(3) is not None else 0
    suffix = (m.group(4) or "").lower()
    if any(pre in suffix for pre in ("alpha", "beta", "rc")):
        return None
    return (major, minor, patch, suffix)


def classify_db_candidates(unit: str, engine: str, running_tag: str,
                           registry_tags: list[str]) -> dict:
    """Compare running DB version against registry tags (.8.7.1 & .8.7.2)."""
    cur = parse_version(running_tag)
    if cur is None:
        return {"unit": unit, "engine": engine, "running": running_tag,
                "newest_minor": None, "next_major": None, "recommended_class": None}
    cur_major, cur_minor, cur_patch, cur_suffix = cur
    same_major: list[tuple[tuple[int, int, int], str]] = []
    next_majors: list[tuple[tuple[int, int, int], str]] = []
    for tag in registry_tags or []:
        parsed = parse_version(tag)
        if parsed is None:
            continue
        maj, mino, pat, suf = parsed
        # Keep flavor suffix aligned when running tag specifies one (e.g. -alpine, -pg18)
        if cur_suffix and suf and cur_suffix != suf:
            continue
        ver = (maj, mino, pat)
        if maj == cur_major and ver > (cur_major, cur_minor, cur_patch):
            same_major.append((ver, tag))
        elif maj > cur_major:
            next_majors.append((ver, tag))
    newest_minor = max(same_major, key=lambda x: x[0])[1] if same_major else None
    next_major = min(next_majors, key=lambda x: (x[0][0], -x[0][1], -x[0][2]))[1] if next_majors else None
    if next_major and not newest_minor:
        rec = "migration"
    elif newest_minor:
        rec = "version-bump"
    else:
        rec = None
    return {
        "unit": unit,
        "engine": engine,
        "running": running_tag,
        "newest_minor": newest_minor,
        "next_major": next_major,
        "minor_class": "version-bump" if newest_minor else None,
        "major_class": "migration" if next_major else None,
        "recommended_class": rec,
    }


def forbid_db_autoupdate(units: dict[str, dict]) -> list[str]:
    """Return policy violations for any database unit with AutoUpdate enabled (.8.7.2)."""
    problems: list[str] = []
    for unit, facts in sorted((units or {}).items()):
        image = str((facts or {}).get("image") or "").lower()
        if not any(tok in image for tok in DB_IMAGE_TOKENS):
            continue
        auto = str((facts or {}).get("auto_update") or (facts or {}).get("AutoUpdate") or "").strip().lower()
        if auto in ("registry", "local", "true", "yes"):
            problems.append(
                f"database unit {unit} ({image}) must not enable AutoUpdate={auto}; "
                "database updates require explicit version-bump or migration"
            )
    return problems
