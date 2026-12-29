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
   attempt that finds that commit still on main, and the change still
   reverted, rewrites only the request and does not deploy again, so the
   check's attempts cannot restart the units on every attempt, even when
   another agent pushed to main in between.

A push that another agent's commit rejects is fetched, rebased and pushed
once more. Every failure (a revert that conflicts, a push rejected again or a
rebase that conflicts, an install that fails) ends the change as undone-but-not-proven: the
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
from marble_core.adapters.state_repo import lane_clones, same_clone  # noqa: E402
from marble_core.adapters.git import Git, GitError  # noqa: E402

REQUEST = settle.REQUEST
CITY = settle.CITY
_HISTORY = None  # main's history in the state clone, newest first
_HISTORIES = {}  # the same for any other clone, by path (ADR-0015 step 5)


class UndoError(Exception):
    """The old version could not be restored: fail the change, never loop."""


def git(repo, *args):
    """git in repo, failing loudly: every undo step is checkable afterwards."""
    try:
        return Git(repo, timeout=180).output(*args)
    except GitError as e:
        raise UndoError(f"git {args[0]} failed: "
                        f"{clip(e.stderr_tail or e.stdout_tail, 300, tail=True)}") from e


def read_history(repo):
    """(sha, message lines) for every commit on repo's origin/main, newest first."""
    out = git(repo, "log", "--format=%H%x1f%B%x1e", "origin/main")
    rows = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, _, body = record.partition("\x1f")
        rows.append((sha.strip(), body.splitlines()))
    return rows


def history(repo=None):
    """(sha, message lines) for every commit on origin/main, newest first: the
    state clone's main, or another clone's (Marble's own, after the split)."""
    global _HISTORY
    if repo is not None and str(repo) != str(deploy.CLONE):
        if str(repo) not in _HISTORIES:
            _HISTORIES[str(repo)] = read_history(repo)
        return _HISTORIES[str(repo)]
    if _HISTORY is None:
        _HISTORY = read_history(deploy.CLONE)
    return _HISTORY


def change_commits(cid, repo=None):
    """This change's commits on main, newest first, by their trailer line."""
    tag = f"Marble-Change: {PASS}/{cid}"
    return [sha for sha, lines in history(repo) if tag in lines]


def applied_commits(cid, repo=None):
    """The change's commits that main still holds, newest first.

    Reading main's history newest-first, a commit counts while no effective
    revert names it: git's `This reverts commit <sha>.` line says what a revert
    undoes, and a revert that is itself undone no longer undoes anything. So a
    revert of the revert puts the change back, and a second run after a partial
    undo sees exactly what a first run would have seen.
    """
    undone = {}
    for sha, lines in history(repo):
        if undone.get(sha):
            continue
        for line in lines:
            if line.startswith("This reverts commit ") and line.endswith("."):
                target = line[len("This reverts commit "):-1]
                undone[target] = not undone.get(target, False)
    return [sha for sha in change_commits(cid, repo) if not undone.get(sha)]


def clones():
    """The clones this change can have landed in, the state clone first: one
    until ADR-0015 step 6 (both lanes in one repository), two after it."""
    return [clone for _, clone in lane_clones(deploy.CLONE, deploy.MARBLE_CLONE)]


def checkout(repo=None):
    """A throwaway worktree at origin/main, where the revert commits are made.

    Fresh every run: a revert that was made but not pushed is simply made again,
    and one that was pushed is seen in main's history, never in leftover files.
    """
    base = Path(tempfile.mkdtemp(prefix="marble-undo-"))
    base.rmdir()
    git(repo or deploy.CLONE, "worktree", "add", "--detach", str(base), "origin/main")
    return base


def drop(root, repo=None):
    """Remove the throwaway worktree, whatever the undo decided."""
    try:
        git(repo or deploy.CLONE, "worktree", "remove", "--force", str(root))
    except UndoError:
        pass


def push(root):
    """Push root's revert commits to main and name the commit main is at now.
    Another agent's push between our fetch and ours rejects it, so fetch,
    rebase onto the new main and push once more: one retry wins that race,
    and a second rejection or a conflict still fails the undo."""
    try:
        git(root, "push", "-q", "origin", "HEAD:main")
    except UndoError as e:
        print(f"undo: {e}; rebasing onto the new main and pushing again", file=sys.stderr)
        git(root, "fetch", "-q", "origin")
        git(root, "rebase", "-q", "origin/main")
        git(root, "push", "-q", "origin", "HEAD:main")
    return git(root, "rev-parse", "HEAD").strip()


def still_undone(cid, before, heads):
    """True when an earlier attempt's undo still stands: each clone's main
    still holds the commit the undo left it at (heads, by clone) and none of
    the change's commits is applied again. Keyed on those commits, not on
    main's head, so another agent's push after the undo does not make a later
    check attempt redeploy and restart the units a second time."""
    if before.get("status") != "undone" or not heads or not all(heads.values()):
        return False
    for repo, head in heads.items():
        if head not in {sha for sha, _ in history(repo)} or applied_commits(cid, repo):
            return False
    return True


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


def city_root_problem(paths, root):
    """Why `root` cannot be the city apply's source, or None. Once Marble's clone
    is not the state clone (ADR-0015 step 6) marble/city comes from a worktree
    of Marble's own clone, never of the state clone, which has no marble/."""
    if not deploy.two_clones() or not any(p.startswith("marble/city/") for p in paths):
        return None
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    owner = Path(common).parent if Path(common).name == ".git" else Path(common)
    if same_clone(str(owner), str(deploy.MARBLE_CLONE)):
        return None
    return (f"the city would be applied from {root}, a worktree of {owner}, not of Marble's "
            f"clone {deploy.MARBLE_CLONE}; nothing was put back")


def redeploy(paths, units, kinds, root, head):
    """Put the old version back on the host, and re-apply the city when it changed.

    Like the deploy (ADR-0015 step 5), once Marble's clone is not the state
    clone a Marble-lane revert that nothing on the host reads goes to the city
    alone, with no host script. The city is applied from `root`, which must
    then be a worktree of Marble's clone (city_root_problem).
    """
    problem = city_root_problem(paths, root)
    if problem:
        return problem
    if deploy.two_clones() and not deploy.needs_host(paths, units, restart=units):
        return deploy.marble_city_apply(paths, root, head)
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
    except (OSError, ValueError, StopIteration, KeyError, TypeError) as e:
        return done("fail", f"Change {cid!r} is not in plan.json: {e}")
    # Every message below names the change by its title; a change without one
    # must still reach its fail message instead of a KeyError.
    change = {**change, "title": str(change.get("title") or cid)}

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
    receipt = deploy.notice(
        "an undo failed",
        f"Pass {PASS}: {change.get('title')} failed its check, and putting the old "
        f"version back failed too: {reason}. The change is closed as a failure; the "
        f"live host may be running neither version.", key=f"marble-undo-broken-{PASS}-{cid}")
    done("fail", f"{change['title']}: the undo failed: {reason}",
         {"marble.undo": "undo-failed", "marble.change": cid, "marble.undo_notice": receipt,
          "gc.failure_class": "hard"})


def undo_side(cid, repo, order, units, kinds):
    """Revert this change's commits in one clone, push them and put the old
    version back: (paths restored, main's head after it, the revert commit)."""
    root = checkout(repo)
    try:
        if order:
            paths, head = restore(order, root)
            head = push(root)
            revert = head
        else:
            # The revert already landed on main; only the install is left.
            paths = sorted({p for sha in change_commits(cid, repo)
                            for p in git(root, "show", "--name-only", "--format=", sha).splitlines()
                            if p.strip()})
            head = git(repo, "rev-parse", "origin/main").strip()
            revert = ""
            if not paths:
                raise UndoError(f"no commit of {cid} names any file, so there is nothing to put back")
        error = redeploy(paths, units, kinds, root, head)
    finally:
        drop(root, repo)
    if error:
        raise UndoError(error)
    return paths, head, revert


def record_revert(cid, change, paths, units, revert, claimed):
    """Write the tombstone, the failed-pass capture and the model outcome for a
    reverted change. A handover is not a verdict on the change: no tombstone,
    no model penalty. A tombstone that cannot be written is said on stderr
    and in a Notice, because without it the next plan may pick the change it
    just reverted."""
    if claimed:
        return
    try:
        tombstones.record_tombstone(
            PASS, cid, change.get("title", cid),
            tombstones._normalize_str_list(change.get("files")) or list(paths),
            units or tombstones._normalize_str_list(change.get("units")),
            f"settle check failed; reverted in {revert[:9] or 'main'}", revert_sha=revert,
        )
        tombstones.capture_failed_pass(PASS_DIR, PASS, cid, f"reverted in {revert[:9] or 'main'}")
        model_outcomes.record_outcome(model_outcomes.current_model(), "revert", PASS, cid)
    except OSError as e:
        print(f"undo: could not record the revert of {cid}: {e}", file=sys.stderr)
        # The tombstone is a plan gate (ADR-0014): without it the next pass
        # may plan the change it just reverted, so Tao hears of it.
        deploy.notice("a revert went unrecorded",
                      f"Pass {PASS}: {change.get('title', cid)} was reverted, but its tombstone "
                      f"could not be written ({e}). The next pass may plan it again; until a "
                      f"tombstone for {cid} exists, hold it by hand.")


def undo(cid, change, meta, feedback, claimed=""):
    """Revert the change, push it, put the old version back, and ask for the check.

    While Marble's clone is the state clone (until ADR-0015 step 6) this is the
    whole undo, as before the lanes; once they are two clones undo_lanes
    reverts in each."""
    if deploy.two_clones():
        return undo_lanes(cid, change, meta, feedback, claimed)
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
    if still_undone(cid, done_before, {str(deploy.CLONE): done_before.get("head")}):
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
            head = push(root)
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
    record_revert(cid, change, paths, units, revert, claimed)
    # A handed-over unit is the fault agent's now: the check does not judge it.
    write_request(cid, change, meta, "skipped" if claimed else "applied", feedback)
    why = f" because another agent claimed {claimed}" if claimed else ""
    extra = {"marble.undo_reason": f"claimed: {claimed}"} if claimed else {}
    done("pass", f"{change['title']}: undone in {revert[:9] or 'main'}{why}, {len(units)} units put "
                 f"back; the old version is being checked.",
         {"marble.undo": "undone", "marble.commit": head, "marble.revert": revert,
          "marble.units": " ".join(units), **extra})


def undo_lanes(cid, change, meta, feedback, claimed=""):
    """undo once Marble's clone is not the state clone (ADR-0015 step 6): find the
    change's commits in both clones and revert the state side first, then Marble's."""
    global _HISTORY
    units = (meta.get("marble.units") or "").split()
    try:
        kinds = json.loads(meta.get("marble.kinds") or "{}")
    except ValueError:
        kinds = {}

    # Read main now, and read its history once, so the parity test and the push
    # agree on which commits this run reverts. Each clone the change can have
    # landed in is read: one until ADR-0015 step 6, Marble's own after it.
    repos = clones()
    for repo in repos:
        git(repo, "fetch", "-q", "origin")
    _HISTORY = None
    _HISTORIES.clear()

    # A later check attempt finds main still at the undo's commit: rewrite the
    # request only, so the attempts do not restart the units each time.
    done_before = evidence(cid)
    heads_now = {str(repo): git(repo, "rev-parse", "origin/main").strip() for repo in repos}
    head_now = heads_now[str(repos[0])]
    heads_before = done_before.get("heads") or {str(repos[0]): done_before.get("head")}
    if still_undone(cid, done_before, heads_before):
        write_request(cid, change, meta, "applied", feedback)
        return done("pass", f"{change['title']}: already undone at {head_now[:9]}, the old "
                            f"version is being checked.",
                    {"marble.undo": "undone", "marble.commit": head_now,
                     "marble.revert": done_before.get("revert", "")})

    landed = [repo for repo in repos if change_commits(cid, repo)]
    if not landed:
        write_request(cid, change, meta, "skipped", feedback)
        return done("pass", f"{change['title']}: nothing to undo, no commit landed on main.",
                    {"marble.undo": "skipped", "marble.units": ""})
    # The state side first, then Marble's: the reverse of the push order.
    heads, reverts, order, paths = dict(heads_now), {}, [], []
    for n, repo in enumerate(landed):
        side_order = applied_commits(cid, repo)
        side_paths, side_head, side_revert = undo_side(cid, repo, side_order, units if n == 0 else [],
                                                       kinds)
        heads[str(repo)], reverts[str(repo)] = side_head, side_revert
        order += side_order
        paths += side_paths
    head = heads[str(landed[0])]
    revert = next((sha for sha in reverts.values() if sha), "")

    write_evidence(cid, {"status": "undone", "change": cid, "pass": PASS, "head": head,
                         "heads": heads, "revert": revert, "reverted": order, "units": units, "kinds": kinds,
                         "check": change.get("check", ""), "feedback": feedback,
                         "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    record_revert(cid, change, paths, units, revert, claimed)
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
