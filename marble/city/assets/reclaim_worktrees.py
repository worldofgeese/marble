#!/usr/bin/env python3
"""Safe reclaim for orphaned per-pass worktrees (home-manager-832c.11.30.2).

Never discards unmerged commits: pushes any unmerged worktree HEAD to
`origin refs/heads/marble-preserved/<name>`, verifies the remote ref via
`git ls-remote`, and only then removes the worktree. A worktree with
uncommitted edits is never removed at all (`skipped_dirty`): the forced
remove below would discard staged, unstaged and untracked files with no
record, so it stays in place for a person to look at.

Each worktree is reclaimed in the clone that owns it, read from its `.git`
file: after ADR-0015 step 6 a worktree under .gc/worktrees may come from the
state clone or from Marble's own (MARBLE_SRC_REPO). Until then both are one.

The order orders/worktree-reclaim.toml runs it once a day with --sweep. Gas
City removes a pass's worktree when the pass ends, but a pass that is killed
or fails leaves it behind: on 2026-12-23 .gc/worktrees held 22 of them
(144 MB), back to 2026-12-02, every one for a closed bead, and nothing ran
this script. The sweep reclaims only a worktree whose bead gc reads as closed
and that nothing has touched for MIN_IDLE, at most MAX_PER_RUN a run, so it
never takes the worktree of a pass that is still running.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
from workflows import CITY, deadline  # noqa: E402

ORDER_TIMEOUT = 600  # orders/worktree-reclaim.toml timeout
MAX_PER_RUN = 8  # each one can cost a push, an ls-remote and a remove
MIN_IDLE = 6 * 3600  # seconds since the worktree last changed
BEAD = re.compile(r"^(gcg-[0-9]+|ma-[a-z0-9]+)")


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 60) -> tuple[int, str, str]:
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def owning_repo(worktree: Path, fallback: Path) -> Path:
    """The clone a worktree belongs to: its `.git` file reads
    `gitdir: <clone>/.git/worktrees/<name>`. `fallback` when it does not."""
    try:
        text = (worktree / ".git").read_text(errors="replace")
    except OSError:
        return fallback
    for line in text.splitlines():
        if line.startswith("gitdir:"):
            gitdir = Path(line.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (worktree / gitdir).resolve()
            if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                return gitdir.parent.parent.parent
    return fallback


def reclaim_worktree(repo: Path, worktree: Path, *, active_passes: set[str] | None = None,
                     runner=_run) -> dict:
    """Safely reclaim one worktree under .gc/worktrees."""
    name = worktree.name
    if active_passes and name in active_passes:
        return {"worktree": name, "action": "skipped_active", "ok": True}
    # Uncommitted edits first: preserving HEAD cannot save them, and the
    # forced remove at the end would discard them with no record. Any
    # porcelain line (staged, unstaged or untracked) keeps the worktree,
    # and a status that cannot be read keeps it too: a wrong "clean"
    # discards work, a wrong "dirty" only costs disk.
    rc_status, status, err_status = runner(
        ["git", "-C", str(worktree), "status", "--porcelain"])
    if rc_status != 0:
        return {"worktree": name, "action": "error", "ok": False,
                "error": f"status failed: {err_status}"}
    if status:
        return {"worktree": name, "action": "skipped_dirty", "ok": True}
    rc, head, err = runner(["git", "-C", str(worktree), "rev-parse", "HEAD"])
    if rc != 0 or not head:
        return {"worktree": name, "action": "error", "ok": False, "error": f"rev-parse failed: {err}"}
    # Check whether HEAD is already an ancestor of origin/main
    rc_anc, _, _ = runner(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, "origin/main"])
    preserved_ref = None
    if rc_anc != 0:
        ref = f"refs/heads/marble-preserved/{name}"
        rc_push, _, err_push = runner(["git", "-C", str(worktree), "push", "origin", f"{head}:{ref}"])
        rc_ls, ls_out, _ = runner(["git", "-C", str(repo), "ls-remote", "origin", ref])
        # A refused push is fine when the ref already holds this head: an
        # earlier or concurrent run preserved it (Forgejo refuses the second
        # push with "reference already exists"). The ls-remote is the proof.
        if rc_push != 0 and (rc_ls != 0 or head not in ls_out):
            return {"worktree": name, "action": "preserve_failed", "ok": False,
                    "error": f"push to {ref} failed: {err_push}"}
        if rc_ls != 0 or head not in ls_out:
            return {"worktree": name, "action": "verify_failed", "ok": False,
                    "error": f"preserved ref {ref} did not verify at {head}"}
        preserved_ref = ref
    rc_rm, _, err_rm = runner(["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)])
    if rc_rm != 0 and worktree.exists():
        return {"worktree": name, "action": "remove_failed", "ok": False,
                "preserved_ref": preserved_ref, "error": err_rm}
    return {"worktree": name, "action": "reclaimed", "ok": True,
            "head": head, "preserved_ref": preserved_ref}


def bead_closed(name: str, runner=_run) -> bool:
    """True only when gc reads the worktree's bead as closed. A name with no
    bead id (a hand-made worktree), a bead gc cannot read or any other status
    keeps the worktree: a wrong "no" costs disk, a wrong "yes" a live pass."""
    match = BEAD.match(name)
    if not match:
        return False
    try:
        rc, out, _ = runner(["gc", "bd", "show", match.group(1), "--json"], cwd=CITY, timeout=30)
        row = json.loads(out) if rc == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    row = row[0] if isinstance(row, list) and row else row
    return isinstance(row, dict) and row.get("status") == "closed"


def idle(entry: Path, now: float, min_idle: float = MIN_IDLE) -> bool:
    """Nothing has changed the worktree's top level for min_idle seconds."""
    try:
        return now - entry.stat().st_mtime >= min_idle
    except OSError:
        return False


def sweep(repo: Path, wt_root: Path, *, closed=bead_closed, now=None, limit=MAX_PER_RUN) -> list[dict]:
    """The order's run: reclaim up to `limit` idle worktrees of closed beads."""
    now = time.time() if now is None else now
    results, taken = [], 0
    entries = sorted(e for e in wt_root.iterdir() if e.is_dir()) if wt_root.is_dir() else []
    for entry in entries:
        if taken >= limit:
            break
        if not idle(entry, now) or not closed(entry.name):
            results.append({"worktree": entry.name, "action": "kept", "ok": True})
            continue
        taken += 1
        results.append(reclaim_worktree(owning_repo(entry, repo), entry))
    return results


def main(argv: list[str]) -> int:
    """By hand, `reclaim_worktrees.py [clone] [worktrees]` reclaims every
    worktree there; the order adds --sweep for the guarded daily run."""
    sweeping = "--sweep" in argv
    argv = [a for a in argv if a != "--sweep"]
    repo = Path(argv[1]) if len(argv) > 1 else Path(STATE_REPO.clone)
    wt_root = Path(argv[2]) if len(argv) > 2 else Path("/srv/marble/city/.gc/worktrees")
    results = []
    if sweeping:
        results = sweep(repo, wt_root)
    elif wt_root.is_dir():
        for entry in sorted(wt_root.iterdir()):
            if entry.is_dir():
                results.append(reclaim_worktree(owning_repo(entry, repo), entry))
    print(json.dumps({"results": results}, indent=2))
    return 0 if all(r.get("ok") for r in results) else 1


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main(sys.argv))
