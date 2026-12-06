"""Application service for safe Dolt compaction via the RemotePeerPort."""
from __future__ import annotations

from dataclasses import dataclass

from marble_core.domain.dolt_maintenance import parse_compact_preview, should_compact
from marble_core.ports.shell import RemotePeerPort


@dataclass(frozen=True)
class CompactionResult:
    compacted: bool
    total_commits: int
    old_commits: int
    detail: str


def run_dolt_compaction(
    peer: RemotePeerPort,
    *,
    city_dir: str = "/srv/marble/city",
    days: int = 1,
    min_old_commits: int = 500,
) -> CompactionResult:
    """Check `bd compact --dry-run` and compact when old commits exceed threshold."""
    dry_cmd = f"cd {city_dir} && bd compact --days {days} --dry-run"
    dry = peer.run("local", dry_cmd, timeout=30)
    if not dry.ok:
        return CompactionResult(False, 0, 0, f"dry-run failed: {(dry.stderr or dry.stdout).strip()[:160]}")
    preview = parse_compact_preview(dry.stdout)
    if not should_compact(preview, min_old_commits=min_old_commits):
        return CompactionResult(False, preview.total_commits, preview.old_commits, "below threshold")
    force_cmd = f"cd {city_dir} && bd compact --days {days} --force"
    res = peer.run("local", force_cmd, timeout=90)
    if not res.ok:
        return CompactionResult(
            False,
            preview.total_commits,
            preview.old_commits,
            f"compact failed: {(res.stderr or res.stdout).strip()[:160]}",
        )
    return CompactionResult(True, preview.total_commits, preview.old_commits, "compacted")
