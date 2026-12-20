#!/usr/bin/env python3
"""Undo a change whose settle check failed, and prove the old version healthy
(ticket home-manager-832c.5.5).

The settle step judges what the deploy installed with assets/checks/health.py.
When that judgement fails, this step puts the previous version back:

1. it reads the settle outcome for its change from the settle step's bead; a
   change whose settle passed has nothing to undo and this step passes at once,
   so the check that follows runs against a healthy deploy and costs nothing;
2. it finds the change's commits on main by their `Marble-Change: <pass>/<cid>`
   line, and reverts the ones still applied, newest first, in a throwaway
   worktree of origin/main (`git revert`, never a force-push, never another
   agent's commit). A commit counts while no effective revert names it, and a
   revert that is itself undone no longer undoes anything: reading main's
   history instead of files left behind is what makes a second run after a
   partial undo converge;
3. it pushes the revert commits to main as an ordinary commit on the same push
   path the deploy used, and puts the old version back with deploy.py's own host
   script, acting on the units the deploy recorded (marble.units) rather than
   re-deriving them from the reverted tree, which no longer defines a unit the
   change added. A change to marble/city is re-applied from the reverted tree
   with city-apply.sh, exactly as the deploy applies it;
4. it writes the same health request the settle step writes, with kind "undo"
   and its own feedback file, so Gas City's check judges the restored units
   with the same script, over the step's own attempts;
5. it records what it did in `<pass dir>/<change>-undo.json` (the restored
   units, the check, the revert and the main commit it came back to). A later
   attempt that finds main still at that commit rewrites only the request and
   does not deploy again, so the check's attempts cannot restart the units on
   every attempt.

Every failure (a revert that conflicts, a push that another agent's commit
rejects, an install that fails) ends the change as undone-but-not-proven: the
step fails with the reason, a loud Notice names it, and the Report reads the
same evidence. The undo never reports success without the check's verdict.
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
from _common import PASS, PASS_DIR, clip, done  # noqa: E402
import model_outcomes  # noqa: E402
import tombstones  # noqa: E402
import unit_claims  # noqa: E402
import deploy  # noqa: E402
import settle  # noqa: E402

REQUEST = settle.REQUEST
CITY = settle.CITY
_HISTORY = None


class UndoError(Exception):
    """The old version could not be restored: fail the change, never loop."""


def git(repo, *args):
    """git in repo, failing loudly: every undo step is checkable afterwards."""
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          timeout=180)
    if proc.returncode != 0:
        raise UndoError(f"git {args[0]} failed: {clip(proc.stderr or proc.stdout, 300, tail=True)}")
    return proc.stdout


def history():
    """(sha, message lines) for every commit on origin/main, newest first."""
    global _HISTORY
    if _HISTORY is None:
        out = git(deploy.CLONE, "log", "--format=%H%x1f%B%x1e", "origin/main")
        rows = []
        for record in out.split("\x1e"):
            record = record.strip("\n")
            if not record:
                continue
            sha, _, body = record.partition("\x1f")
            rows.append((sha.strip(), body.splitlines()))
        _HISTORY = rows
    return _HISTORY


def change_commits(cid):
    """This change's commits on main, newest first, by their trailer line."""
    tag = f"Marble-Change: {PASS}/{cid}"
    return [sha for sha, lines in history() if tag in lines]


def applied_commits(cid):
    """The change's commits that main still holds, newest first.

    Reading main's history newest-first, a commit counts while no effective
    revert names it: git's `This reverts commit <sha>.` line says what a revert
    undoes, and a revert that is itself undone no longer undoes anything. So a
    revert of the revert puts the change back, and a second run after a partial
    undo sees exactly what a first run would have seen.
    """
    undone = {}
    for sha, lines in history():
        if undone.get(sha):
            continue
        for line in lines:
            if line.startswith("This reverts commit ") and line.endswith("."):
                target = line[len("This reverts commit "):-1]
                undone[target] = not undone.get(target, False)
    return [sha for sha in change_commits(cid) if not undone.get(sha)]


def checkout():
    """A throwaway worktree at origin/main, where the revert commits are made.

    Fresh every run: a revert that was made but not pushed is simply made again,
    and one that was pushed is seen in main's history, never in leftover files.
    """
    base = Path(tempfile.mkdtemp(prefix="marble-undo-"))
    base.rmdir()
    git(deploy.CLONE, "worktree", "add", "--detach", str(base), "origin/main")
    return base


def drop(root):
    """Remove the throwaway worktree, whatever the undo decided."""
    try:
        git(deploy.CLONE, "worktree", "remove", "--force", str(root))
    except UndoError:
        pass


def evidence_path(cid):
    return PASS_DIR / f"{cid}-undo.json"


def evidence(cid):
    try:
        return json.loads(evidence_path(cid).read_text())
    except (OSError, ValueError):
        return {}


def write_evidence(cid, body):
    path = evidence_path(cid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n")


def write_request(cid, change, meta, deploy_result, feedback):
    """Write what the health check reads, the way the settle step does."""
    units = (meta.get("marble.units") or "").split()
    try:
        kinds = json.loads(meta.get("marble.kinds") or "{}")
    except ValueError:
        kinds = {}
    settle.write_request({"change": cid, "pass": PASS, "pass_dir": str(PASS_DIR),
                          "kind": "undo", "feedback": feedback, "deploy": deploy_result,
                          "units": units, "kinds": kinds, "check": change.get("check", ""),
                          "written": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return units, kinds


def restore(order, root):
    """Revert these commits in root, newest first, and name the paths restored."""
    base = git(root, "rev-parse", "HEAD").strip()
    for sha in order:
        git(root, "revert", "--no-edit", sha)
    paths = [line.strip() for line in
             git(root, "diff", "--name-only", base, "HEAD").splitlines() if line.strip()]
    return sorted(paths), git(root, "rev-parse", "HEAD").strip()


def redeploy(paths, units, kinds, root, head):
    """Put the old version back on the host, and re-apply the city when it changed."""
    script = deploy.host_script(paths, [], stack_root=root, quadlet_dir=root,
                                unit_dir=Path(root) / "systemd" / "user",
                                restart=units, kinds=kinds or None)
    try:
        proc = deploy.host(script, timeout=deploy.INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        return f"putting the old version back did not finish in the {e.timeout:.0f}s left to the undo step"
    err = clip((proc.stdout + proc.stderr).decode(errors="replace"), 400, tail=True)
    if proc.returncode == 10:
        return "the fast-forward of the live checkout failed"
    if proc.returncode == 11:
        return f"the drift check shows units another agent changed: {clip(err, 200, tail=True)}"
    if proc.returncode != 0:
        return f"putting the old version back failed (exit {proc.returncode}): {err}"
    if any(p.startswith("marble/city/") for p in paths):
        return deploy.city_apply(root, head)
    return None


def settle_result(cid):
    """What the settle step decided for this change: passed, failed or missing."""
    beads_by_id = {}
    for st in ("open", "in_progress", "blocked", "closed"):
        try:
            proc = subprocess.run(["gc", "ready", "--status", st, "--metadata-field", "marble.step=settle",
                                   "--json", "--limit", "0"], cwd=str(CITY), capture_output=True, text=True,
                                  timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            return "unreadable", f"gc ready could not list the settle beads: {clip(e, 200)}"
        if proc.returncode != 0:
            return "unreadable", f"gc ready could not list the settle beads: {clip(proc.stderr, 200)}"
        try:
            for b in json.loads(proc.stdout or "[]"):
                beads_by_id[b["id"]] = b
        except ValueError as e:
            return "unreadable", f"gc ready returned unreadable json for settle beads: {clip(e, 200)}"
    try:
        beads = list(beads_by_id.values())
    except ValueError as e:
        return "unreadable", f"bd's settle list is not JSON: {clip(e, 200)}"
    rows = [
        b for b in beads
        if (b.get("metadata") or {}).get("marble.change") == cid
        and (not PASS or not (b.get("metadata") or {}).get("gc.root_bead_id")
             or (b.get("metadata") or {}).get("gc.root_bead_id") == PASS)
    ]
    if not rows:
        return "missing", None
    return ("failed" if any((b.get("metadata") or {}).get("gc.outcome") == "fail" for b in rows)
            else "passed"), None


def main():
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "").strip()
    if not cid:
        return done("fail", "The undo step has no marble.change metadata.")
    try:
        change = next(c for c in json.loads((PASS_DIR / "plan.json").read_text())["changes"]
                      if c["change_id"] == cid)
    except (OSError, ValueError, StopIteration, KeyError) as e:
        return done("fail", f"Change {cid!r} is not in plan.json: {e}")

    verdict, error = settle_result(cid)
    if error:
        return done("fail", f"{change['title']}: {error}")
    result, meta, record_error = settle.deploy_record(cid)
    if record_error:
        return done("fail", f"{change['title']}: {record_error}")
    feedback = f"{cid}-undo-check-feedback.md"
    try:
        if verdict == "passed" and result == "applied":
            # Claim beads (ticket #1106): a fault agent claimed a unit this
            # change restarted. The fault may be this change's doing, so the
            # pass takes its change back before the agent works on the unit.
            try:
                held = unit_claims.held_by_others((meta.get("marble.units") or "").split(), holder=PASS)
            except unit_claims.ClaimError as e:
                return done("fail", f"{change['title']}: cannot read the claim beads: {e}")
            if held:
                print(f"undo: another agent claimed {', '.join(held)}; reverting this change first",
                      file=sys.stderr)
                return undo(cid, change, meta, feedback, claimed=", ".join(held))
        if verdict != "failed" or result != "applied":
            if verdict == "passed" and result == "applied":
                try:
                    model_outcomes.record_outcome(model_outcomes.current_model(), "clean", PASS, cid)
                except OSError:
                    pass
            why = (f"the settle step is {verdict}" if verdict != "failed"
                   else f"the deploy is {result}")
            write_request(cid, change, meta, "skipped", feedback)
            return done("pass", f"{change['title']}: nothing to undo, {why}.",
                        {"marble.undo": "skipped", "marble.units": ""})
        return undo(cid, change, meta, feedback)
    except (UndoError, OSError, subprocess.SubprocessError) as e:
        reason = clip(e, 400, tail=True)
        _fail(cid, change, meta, feedback, reason)
        return


def _fail(cid, change, meta, feedback, reason):
    """A failed undo: evidence, a loud Notice, and a failed step with the reason."""
    try:
        write_request(cid, change, meta, "applied", feedback)
    except OSError:
        pass
    try:
        write_evidence(cid, {"status": "undo-failed", "change": cid, "pass": PASS,
                             "reason": reason, "units": (meta.get("marble.units") or "").split(),
                             "check": change.get("check", ""),
                             "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    except OSError:
        pass
    deploy.notice("an undo failed",
                  f"Pass {PASS}: {change.get('title')} failed its check, and putting the old "
                  f"version back failed too: {reason}. The change is closed as a failure; the "
                  f"live host may be running neither version.")
    done("fail", f"{change['title']}: the undo failed: {reason}",
         {"marble.undo": "undo-failed", "marble.change": cid,
          "gc.failure_class": "hard"})


def undo(cid, change, meta, feedback, claimed=""):
    """Revert the change, push it, put the old version back, and ask for the check."""
    global _HISTORY
    units = (meta.get("marble.units") or "").split()
    try:
        kinds = json.loads(meta.get("marble.kinds") or "{}")
    except ValueError:
        kinds = {}

    # Read main now, and read its history once, so the parity test and the push
    # agree on which commits this run reverts.
    git(deploy.CLONE, "fetch", "-q", "origin")
    _HISTORY = None

    # A later check attempt finds main still at the undo's commit: rewrite the
    # request only, so the attempts do not restart the units each time.
    done_before = evidence(cid)
    head_now = git(deploy.CLONE, "rev-parse", "origin/main").strip()
    if done_before.get("status") == "undone" and done_before.get("head") == head_now:
        write_request(cid, change, meta, "applied", feedback)
        return done("pass", f"{change['title']}: already undone at {head_now[:9]}, the old "
                            f"version is being checked.",
                    {"marble.undo": "undone", "marble.commit": head_now,
                     "marble.revert": done_before.get("revert", "")})

    order = applied_commits(cid)
    if not order and not change_commits(cid):
        write_request(cid, change, meta, "skipped", feedback)
        return done("pass", f"{change['title']}: nothing to undo, no commit landed on main.",
                    {"marble.undo": "skipped", "marble.units": ""})
    root = checkout()
    try:
        if order:
            paths, head = restore(order, root)
            git(root, "push", "-q", "origin", "HEAD:main")
            revert = head
        else:
            # The revert already landed on main; only the install is left.
            paths = sorted({p for sha in change_commits(cid)
                            for p in git(root, "show", "--name-only", "--format=", sha).splitlines()
                            if p.strip()})
            head = git(deploy.CLONE, "rev-parse", "origin/main").strip()
            revert = ""
            if not paths:
                raise UndoError(f"no commit of {cid} names any file, so there is nothing to put back")
        error = redeploy(paths, units, kinds, root, head)
    finally:
        drop(root)
    if error:
        raise UndoError(error)

    write_evidence(cid, {"status": "undone", "change": cid, "pass": PASS, "head": head,
                         "revert": revert, "reverted": order, "units": units, "kinds": kinds,
                         "check": change.get("check", ""), "feedback": feedback,
                         "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    try:
        if claimed:  # a handover, not a verdict on the change: no tombstone, no model penalty
            raise OSError("handover")
        tombstones.record_tombstone(
            PASS, cid, change.get("title", cid),
            tombstones._normalize_str_list(change.get("files")) or list(paths),
            units, f"settle check failed; reverted in {revert[:9] or 'main'}", revert_sha=revert,
        )
        tombstones.capture_failed_pass(PASS_DIR, PASS, cid, f"reverted in {revert[:9] or 'main'}")
        model_outcomes.record_outcome(model_outcomes.current_model(), "revert", PASS, cid)
    except OSError:
        pass
    # A handed-over unit is the fault agent's now: the check does not judge it.
    write_request(cid, change, meta, "skipped" if claimed else "applied", feedback)
    why = f" because another agent claimed {claimed}" if claimed else ""
    extra = {"marble.undo_reason": f"claimed: {claimed}"} if claimed else {}
    done("pass", f"{change['title']}: undone in {revert[:9] or 'main'}{why}, {len(units)} units put "
                 f"back; the old version is being checked.",
         {"marble.undo": "undone", "marble.commit": head, "marble.revert": revert,
          "marble.units": " ".join(units), **extra})


if __name__ == "__main__":
    main()
