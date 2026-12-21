#!/usr/bin/env python3
"""Safe reclaim for orphaned per-pass worktrees (home-manager-832c.11.30.2).

Never discards unmerged commits: pushes any unmerged worktree HEAD to
`origin refs/heads/marble-preserved/<name>`, verifies the remote ref via
`git ls-remote`, and only then removes the worktree.

Each worktree is reclaimed in the clone that owns it, read from its `.git`
file: after ADR-0015 step 6 a worktree under .gc/worktrees may come from the
state clone or from Marble's own (MARBLE_SRC_REPO). Until then both are one.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402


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
    rc, head, err = runner(["git", "-C", str(worktree), "rev-parse", "HEAD"])
    if rc != 0 or not head:
        return {"worktree": name, "action": "error", "ok": False, "error": f"rev-parse failed: {err}"}
    # Check whether HEAD is already an ancestor of origin/main
    rc_anc, _, _ = runner(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, "origin/main"])
    preserved_ref = None
    if rc_anc != 0:
        ref = f"refs/heads/marble-preserved/{name}"
        rc_push, _, err_push = runner(["git", "-C", str(worktree), "push", "origin", f"{head}:{ref}"])
        if rc_push != 0:
            return {"worktree": name, "action": "preserve_failed", "ok": False,
                    "error": f"push to {ref} failed: {err_push}"}
        rc_ls, ls_out, _ = runner(["git", "-C", str(repo), "ls-remote", "origin", ref])
        if rc_ls != 0 or head not in ls_out:
            return {"worktree": name, "action": "verify_failed", "ok": False,
                    "error": f"preserved ref {ref} did not verify at {head}"}
        preserved_ref = ref
    rc_rm, _, err_rm = runner(["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)])
    if rc_rm != 0:
        return {"worktree": name, "action": "remove_failed", "ok": False,
                "preserved_ref": preserved_ref, "error": err_rm}
    return {"worktree": name, "action": "reclaimed", "ok": True,
            "head": head, "preserved_ref": preserved_ref}


def main(argv: list[str]) -> int:
    repo = Path(argv[1]) if len(argv) > 1 else Path(STATE_REPO.clone)
    wt_root = Path(argv[2]) if len(argv) > 2 else Path("/srv/marble/city/.gc/worktrees")
    results = []
    if wt_root.is_dir():
        for entry in sorted(wt_root.iterdir()):
            if entry.is_dir():
                results.append(reclaim_worktree(owning_repo(entry, repo), entry))
    print(json.dumps({"results": results}, indent=2))
    return 0 if all(r.get("ok") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
