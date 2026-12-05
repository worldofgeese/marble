"""Pure pass-report and failure-dedup rules extracted from steps/report.py.

Zero I/O: enforced by test_hex_boundaries.py.
"""
from __future__ import annotations

import re
from .changes import clip


def cause_key(fail: object) -> str:
    """Normalize a failure line (stripping bead IDs, hashes, numbers) for dedup."""
    text = " ".join(str(fail).lower().split())
    text = re.sub(r"(?<![\w-])ma-[a-z0-9.]+", "ma-*", text)
    text = re.sub(r"\b[0-9a-f]{7,40}\b", "#", text)
    text = re.sub(r"\d+", "#", text)
    return clip(text, 120)


def causes(fails: list[object]) -> list[str]:
    """Sorted unique cause keys for a pass's failures."""
    return sorted({cause_key(f) for f in fails})


def failing_notice_due(
    fails: list[object],
    was_failing: bool,
    previous_causes: list[str] | None,
) -> bool:
    """True when failures start or when failure causes change from the previous pass."""
    if not fails:
        return False
    return not was_failing or previous_causes != causes(fails)


def is_guard_file(
    path: str,
    *,
    guard_files: set[str] | frozenset[str] | tuple[str, ...],
    guard_dirs: tuple[str, ...],
    guard_globs: tuple[tuple[str, str], ...],
) -> bool:
    """True if path is one of the factory's protected guard files."""
    if path in guard_files or path.startswith(guard_dirs):
        return True
    return any(
        path.startswith(prefix)
        and "/" not in path[len(prefix):]
        and path.endswith(suffix)
        for prefix, suffix in guard_globs
    )
