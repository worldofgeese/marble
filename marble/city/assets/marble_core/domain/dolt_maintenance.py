"""Pure domain rules for Dolt commit compaction (zero I/O)."""
from __future__ import annotations

import re
from dataclasses import dataclass

_TOTAL_RE = re.compile(r"Total commits:\s*(\d+)")
_OLD_RE = re.compile(r"Old \(>\d+ days\):\s*(\d+)")


@dataclass(frozen=True)
class CompactPreview:
    total_commits: int
    old_commits: int


def parse_compact_preview(output: str) -> CompactPreview:
    """Parse `bd compact --dry-run` output into structured counts."""
    tm = _TOTAL_RE.search(output or "")
    om = _OLD_RE.search(output or "")
    return CompactPreview(
        total_commits=int(tm.group(1)) if tm else 0,
        old_commits=int(om.group(1)) if om else 0,
    )


def should_compact(preview: CompactPreview, *, min_old_commits: int = 500) -> bool:
    """Return True when enough old commits exist to justify running Dolt GC."""
    return preview.old_commits >= min_old_commits
