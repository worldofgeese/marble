#!/usr/bin/env python3
"""Start a change in its own native Gas City worktree (Forgejo issue #27).

The shared factory clone is read-only for Marble's changes. This step fetches
origin, ensures an isolated worktree at origin/main with `gc worktree ensure`,
records its exact provenance and verifies it before the apply step edits it.
Nothing here resets or cleans the shared clone, and no other agent's work is
removed from it.

The worktree's bead identity is `marble.worktree_bead` on the prepare step;
the formula binds it to the expansion's apply step, whose bead id is also how
the deploy step finds the receipt.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import done  # noqa: E402
import native_worktree as wt  # noqa: E402

CLONE = "/srv/marble/openclaw-config"
BASE_REF = "origin/main"


def git(*args):
    proc = subprocess.run(["git", "-C", CLONE, *args], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed in the clone: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def main():
    bead = (os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD")
            or os.environ.get("GC_SCRIPT_BEAD_ID") or os.environ.get("MARBLE_PASS") or "manual")
    try:
        git("fetch", "-q", "origin")
        receipt = wt.worktree_for(bead, base_ref=BASE_REF, repo=CLONE)
        head = git("rev-parse", "--short", BASE_REF)
    except (wt.ReceiptError, RuntimeError, subprocess.SubprocessError, OSError) as e:
        done("fail", f"Cannot prepare an isolated worktree: {e}",
             {"marble.worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    metadata = {
        "marble.worktree_receipt": str(wt.receipt_path(bead)),
        "marble.worktree_pass": os.environ.get("MARBLE_PASS_DIR", ""),
        "marble.worktree_path": receipt["path"],
        "marble.worktree_branch": receipt["branch"],
        "marble.worktree_base_sha": receipt["base_sha"],
        "marble.worktree_attempt_id": receipt["attempt_id"],
        "marble.worktree_cleanup": receipt["cleanup"],
    }
    done("pass", f"The change works in {receipt['path']} on {receipt['branch']} at {BASE_REF} "
         f"({head}). The shared clone is untouched.", metadata)


if __name__ == "__main__":
    main()
