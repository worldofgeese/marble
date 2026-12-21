#!/usr/bin/env python3
"""Start a change in its own native Gas City worktree (Forgejo issue #27).

The shared factory clone is read-only for Marble's changes. This step fetches
origin, ensures an isolated worktree at origin/main with `gc worktree ensure`,
records its exact provenance and verifies it before the apply step edits it.
Nothing here resets or cleans the shared clone, and no other agent's work is
removed from it.

The worktree's bead identity is `marble.worktree_bead` on the prepare step;
the formula binds it to the expansion's apply step, whose bead id is also how
the deploy step finds the receipt. The identity names the pass
(`<pass>/<step>.apply`), so no pass inherits a worktree an earlier one left.

When prepare fails, it closes the change's apply step as skipped before it
closes itself: `needs` waits for prepare to close, not to pass, and the model
would otherwise make the change somewhere else (pass ma-e5fhd committed on top
of a stale worktree, ticket home-manager-832c.11.30).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, done  # noqa: E402
import limits  # noqa: E402
import native_worktree as wt  # noqa: E402

from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
CLONE = STATE_REPO.clone
BASE_REF = "origin/main"
CITY = Path(__file__).resolve().parents[2]


def git(*args):
    proc = subprocess.run(["git", "-C", CLONE, *args], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed in the clone: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def record_limits():
    """Record the limits this pass runs under, before any change can deploy one.

    The Report compares them with the declared defaults (ADR-0006 decision 6).
    The first prepare of a pass writes the file and later ones leave it alone,
    so the values are the pass's starting point, not a later state. A snapshot
    that cannot be written must not fail the change: the Report then reads the
    live city config and says which limits it could not compare.
    """
    path = PASS_DIR / "limits.json"
    if path.exists():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(limits.snapshot(CITY), indent=1, sort_keys=True) + "\n")
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def bd(*args):
    return subprocess.run(["gc", "bd", *args], cwd=CITY, check=True, capture_output=True,
                          text=True, timeout=60).stdout


def skip_apply(bead, why):
    """Close this change's open apply step as skipped, so no model runs it.

    The apply step is the maintainer step of the same pass and change that
    names the same worktree identity. Returns the ids closed. --force: its
    need (this prepare step) is still open, as in workflows.skip_model_steps.
    """
    root = os.environ.get("MARBLE_PASS", "")
    change = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")
    if not root or not change:
        raise RuntimeError("the pass or the change of this prepare step is unknown")
    out = bd("list", "--all", "--json", "--limit", "0",
             "--metadata-field", f"gc.root_bead_id={root}",
             "--metadata-field", f"marble.change={change}").strip()
    closed = []
    for step in json.loads(out) if out else []:
        meta = step.get("metadata") or {}
        if (step.get("status") == "closed" or meta.get("gc.run_target") != "maintainer"
                or meta.get("gc.root_bead_id") != root or meta.get("marble.change") != change
                or meta.get("marble.worktree_bead") != bead):
            continue
        note = f"Not run: the prepare step failed: {why}"
        bd("update", step["id"], "--set-metadata", "gc.outcome=skipped", "--set-metadata", f"marble.notes={note}")
        bd("close", step["id"], "--reason", note[:200])
        closed.append(step["id"])
    return closed


def main():
    record_limits()
    bead = (os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD")
            or os.environ.get("GC_SCRIPT_BEAD_ID") or os.environ.get("MARBLE_PASS") or "manual")
    try:
        git("fetch", "-q", "origin")
        receipt = wt.worktree_for(bead, base_ref=BASE_REF, repo=CLONE)
        head = git("rev-parse", "--short", BASE_REF)
    except (wt.ReceiptError, RuntimeError, subprocess.SubprocessError, OSError) as e:
        summary = f"Cannot prepare an isolated worktree: {e}"
        try:
            skipped = skip_apply(bead, str(e)[:150])
            summary += (f" The apply step {', '.join(skipped)} was closed as skipped." if skipped
                        else " No open apply step was found to skip.")
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as skip_error:
            summary += f" The apply step could not be closed: {str(skip_error)[:200]}"
        done("fail", summary,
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
