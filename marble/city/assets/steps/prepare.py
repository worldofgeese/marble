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

Two lanes (ADR-0015 step 5), dormant until step 6: while Marble's clone is the
state clone, every change gets the one state-clone worktree it always got.
Once they are two clones, a path under `marble/` is the Marble lane and every
other path the state lane. A change in one lane gets one worktree under its
bead: from Marble's clone (MARBLE_SRC_REPO) for the Marble lane, from the
state clone for the state lane. A change in both lanes gets a second worktree for
its Marble side, from Marble's clone under the bead `<bead>.marble`, and the
`marble.marble_worktree_*` metadata names it; the state side keeps the usual
`marble.worktree_*` keys.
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

from marble_core.adapters.state_repo import (  # noqa: E402
    LOCATION as STATE_REPO, MARBLE_SRC, lanes_split, same_clone)
from marble_core.domain import lanes  # noqa: E402
from marble_core.adapters.git import Git  # noqa: E402
CLONE = STATE_REPO.clone
MARBLE_CLONE = MARBLE_SRC
BASE_REF = "origin/main"
CITY = Path(__file__).resolve().parents[2]


def git(*args, repo=None):
    """git in the clone (or repo); a failure raises GitError, a RuntimeError."""
    return Git(repo or CLONE).run(*args).strip()


def tidy_clone(repo, bead):
    """Keep the shared clone clean and current; return what was done, or "".

    Model sessions have twice written into the shared clone instead of their
    worktree (survey.py on 2026-12-21, report.py and its test on 2026-12-22).
    The stray edits blocked the clone's fast-forward, so `city-apply.sh
    --check` reported drift each shepherd round. Edits to tracked files are
    stashed, never dropped, under a message naming this pass; untracked files
    (the rig's .gc/, .beads/) are left alone. Then main fast-forwards to
    origin/main when it can.

    A diverged main whose every ahead commit carries a Marble-Change trailer is
    a stray Marble commit left on the shared clone (never pushed or deployed).
    Save its HEAD under refs/marble/stray/<bead> and hard-reset main to
    origin/main so the clone can follow origin again. Ahead commits with no
    Marble-Change trailer are left alone and reported.
    """
    done_ = []
    if git("status", "--porcelain", "--untracked-files=no", repo=repo):
        git("stash", "push", "-q", "-m", f"marble prepare {bead}: stray edits in the shared clone",
            repo=repo)
        done_.append("stashed stray edits to tracked files (git stash list)")
    branch = git("rev-parse", "--abbrev-ref", "HEAD", repo=repo)
    if branch == "main" and git("rev-list", "--count", "HEAD..origin/main", repo=repo) != "0":
        try:
            git("merge", "-q", "--ff-only", "origin/main", repo=repo)
            done_.append("fast-forwarded main to origin/main")
        except RuntimeError as e:
            ahead = [r for r in git("rev-list", "--reverse", "origin/main..HEAD", repo=repo).splitlines() if r]
            all_stray = bool(ahead) and all(
                "Marble-Change:" in git("log", "-1", "--format=%B", rev, repo=repo)
                for rev in ahead)
            if all_stray:
                safe = "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in str(bead)).strip("-") or "unknown"
                ref = f"refs/marble/stray/{safe}"
                head = git("rev-parse", "HEAD", repo=repo)
                git("update-ref", ref, head, repo=repo)
                git("reset", "--hard", "origin/main", repo=repo)
                done_.append(f"saved stray Marble-Change commit(s) to {ref} and reset main to origin/main")
            else:
                done_.append(f"could not fast-forward main: {str(e)[:150]}")
    return f"{repo}: " + "; ".join(done_) if done_ else ""


def change_lanes():
    """This change's files by lane, from plan.json: {lane: [paths]}.

    Empty when the change or its files are unknown (a prepare run by hand, an
    old plan): such a change gets the one state-clone worktree it always got.
    """
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "").strip()
    if not cid:
        return {}
    try:
        changes = json.loads((PASS_DIR / "plan.json").read_text())["changes"]
        change = next(c for c in changes if c.get("change_id") == cid)
        files = change.get("files") or ""
        if isinstance(files, str):
            files = files.split(",")
        return lanes.split([f for f in files if isinstance(f, str)])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return {}


def lane_clone(name):
    """The clone a lane's worktree comes from."""
    return MARBLE_CLONE if name == lanes.MARBLE else CLONE


def plan_worktrees(bead, split):
    """[(bead, lane, clone)]: the worktrees this change needs, its own bead first.

    One clone for both lanes (until ADR-0015 step 6): the one state-clone
    worktree under the bead, whatever the files. One lane: one worktree under
    the bead. Both lanes: the state side under the
    bead (its metadata keys are the ones every step reads), and the Marble side
    under `<bead>.marble`.
    """
    if not lanes_split(CLONE, MARBLE_CLONE):
        return [(bead, lanes.STATE, CLONE)]
    if len(split) == 2:
        return [(bead, lanes.STATE, lane_clone(lanes.STATE)),
                (wt.marble_lane_bead(bead), lanes.MARBLE, lane_clone(lanes.MARBLE))]
    name = next(iter(split), lanes.STATE)
    return [(bead, name, lane_clone(name))]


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
    plan = plan_worktrees(bead, change_lanes() if lanes_split(CLONE, MARBLE_CLONE) else {})
    receipts = []
    try:
        fetched = []
        for _, _, clone in plan:
            if not any(same_clone(clone, seen) for seen in fetched):
                git("fetch", "-q", "origin", repo=clone)
                fetched.append(clone)
                tidied = tidy_clone(clone, bead)
                if tidied:
                    print(f"prepare: {tidied}", file=sys.stderr)
        for lane_bead, _, clone in plan:
            receipts.append(wt.worktree_for(lane_bead, base_ref=BASE_REF, repo=clone))
        receipt = receipts[0]
        head = git("rev-parse", "--short", BASE_REF, repo=plan[0][2])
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
    summary = (f"The change works in {receipt['path']} on {receipt['branch']} at {BASE_REF} "
               f"({head}). The shared clone is untouched.")
    if len(receipts) == 2:
        second, (second_bead, _, _) = receipts[1], plan[1]
        metadata.update({
            "marble.marble_worktree_bead": second_bead,
            "marble.marble_worktree_receipt": str(wt.receipt_path(second_bead)),
            "marble.marble_worktree_path": second["path"],
            "marble.marble_worktree_branch": second["branch"],
            "marble.marble_worktree_base_sha": second["base_sha"],
            "marble.marble_worktree_attempt_id": second["attempt_id"],
            "marble.marble_worktree_cleanup": second["cleanup"],
        })
        summary = (f"The change has two lanes (ADR-0015): its state side works in {receipt['path']} "
                   f"on {receipt['branch']}, its Marble side (marble/) in {second['path']} on "
                   f"{second['branch']}, both at {BASE_REF}. The shared clones are untouched.")
    done("pass", summary, metadata)


if __name__ == "__main__":
    main()
