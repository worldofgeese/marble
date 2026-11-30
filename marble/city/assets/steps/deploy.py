#!/usr/bin/env python3
"""Deploy one change, check it and undo it when its check fails (spec: Forgejo
issue #27, "Change classes and guards" and "Deploying a change"; built in
issue #33). The step after a change's apply step in marble-change.

The apply step commits the change in the factory's clone without pushing, so
the change is the clone's commits that origin/main lacks. This step:

1. drops the change when it made no commit, touches another agent's claim
   (re-read from the live checkout now) or breaks a guard: a removed health
   check, a deleted test or watchdog file, a file outside the change's files, or a commit
   that isn't Marble's own for this change (its Marble-Change line names
   this pass and change, so a model session that outlived its pass can't
   slip a commit in);
2. pushes to main as Marble and deploys over SSH: fast-forwards the live
   ~/openclaw-config, runs the drift check, installs the bundle, removes the
   installed units that the bundle no longer holds (`quadlet-drift.py --prune`),
   copies host units when systemd/user changed, restarts the change's units
   that still exist when openclaw.quadlets or systemd/user changed, and applies
   the city config when marble/city changed;
3. runs the change's check on the host, and the change's units must be active,
   or, for a oneshot unit such as a quadlet .build unit, have succeeded;
4. undoes a change whose check fails: reverts its commits, pushes and deploys
   again. An undo that fails, and a fast-forward that fails, are loud Notices.

The result is in the step's metadata (marble.result: applied, undone,
undo-failed, skipped or failed), which the report step reads. An undone change
is a step that did its job; only a failed undo or deploy fails the step.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import FORGEJO_WEB, PASS, PASS_DIR, REPO, clip, done, host, sentences  # noqa: E402
import native_worktree as wt  # noqa: E402

CLONE = "/srv/marble/openclaw-config"
CITY = os.environ.get("GC_CITY") or "/srv/marble/city"
ALWAYS_ALLOWED = {"AGENTS.md", "GLOSSARY.md"}
CHECK_TIMEOUT = 120
# Each of a change's units must be up after its check. A oneshot unit (a quadlet
# .build or .image unit, or any Type=oneshot) is inactive once it succeeds, so it
# passes when it ran to its end and its result is success; any other unit must be
# active (issue #36: request #209 was undone because its build unit was inactive).
UNITS_UP = r'''for u in "$@"; do
  if [ "$(systemctl --user show -P Type -- "$u")" = oneshot ]; then
    [ "$(systemctl --user show -P Result -- "$u")" = success ] &&
      [ "$(systemctl --user show -P ExecMainExitTimestampMonotonic -- "$u")" != 0 ]
  else
    systemctl --user is-active --quiet -- "$u"
  fi || { echo "$u is $(systemctl --user show -P ActiveState -- "$u"), result $(systemctl --user show -P Result -- "$u")"; exit 1; }
done'''


def worktree_identity():
    """The receipt identity that prepare published for this change's apply.

    Deploy carries the same metadata as prepare, so it must not fall back to
    its own bead id and find no receipt. Old passes without a receipt keep the
    shared clone; new passes fail closed when the named receipt is missing.
    """
    bead = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD")
    if not bead:
        return None
    receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
    wt.verify_identity(receipt, bead_id=bead, repo=CLONE)
    return bead, receipt


try:
    RECEIPT = worktree_identity()
except (wt.ReceiptError, OSError, ValueError):
    RECEIPT = None
WORKTREE = RECEIPT[1]["path"] if RECEIPT else CLONE


def git(*args, check=True):
    proc = subprocess.run(["git", "-C", WORKTREE, *args], capture_output=True, text=True, timeout=120)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def notice(subject, body, loud=True):
    subprocess.run(["gc", "mail", "send", "human", "-s",
                    ("" if loud else "[silent] ") + f"Marble: {subject}", "-m", body,
                    "--dedup", f"marble-{re.sub(r'[^a-z]+', '-', subject.lower())[:40]}-{PASS}"],
                   cwd=CITY, capture_output=True, timeout=60)


def live_claims():
    proc = host("cd ~/openclaw-config && git status --porcelain=v1 --untracked-files=all && "
                "./quadlet-drift.py </dev/null 2>&1 | grep -E '^(DRIFT|MISSING|EXTRA)' || true", timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(f"cannot read the live checkout: {proc.stderr.decode(errors='replace')[-200:]}")
    files, units = set(), set()
    for line in proc.stdout.decode(errors="replace").splitlines():
        if re.match(r"^(DRIFT|MISSING|EXTRA)\s", line):
            units.add(line.split()[1])
        elif len(line) > 3:
            files.add(line[3:].split(" -> ")[-1].strip('"'))
    return files, units


def guard_violations(diff_range, files):
    problems = []
    changed = git("diff", "--name-status", diff_range).splitlines()
    allowed = set(files) | ALWAYS_ALLOWED
    for line in changed:
        status, path = line.split("\t", 1)
        path = path.split("\t")[-1]
        if path not in allowed:
            problems.append(f"{path} is not one of the change's files")
        if status.startswith("D") and re.search(r"(^|/)(tests?|.*test.*\.\w+)$", path):
            problems.append(f"deletes the test {path}")
        if status.startswith("D") and "watchdog" in path:
            problems.append(f"deletes the watchdog's {path}")
    removed = [l for l in git("diff", "-U0", diff_range, "--", "openclaw.quadlets").splitlines()
               if l.startswith("-") and not l.startswith("---")]
    if any(re.match(r"-\s*(HealthCmd|HealthInterval|HealthRetries|HealthStartPeriod|HealthTimeout)=", l)
           for l in removed):
        problems.append("removes a health check from openclaw.quadlets")
    return problems


def host_units(paths):
    """The change's systemd user units that the host copies into place."""
    return sorted(p for p in paths if p.startswith("systemd/user/"))


def restart_units(paths, units):
    """The units to restart after a deploy.

    Today's rule: the change's units, but only when the change touched the
    Quadlet bundle or a systemd user unit. A bind-mounted config file, a script
    or a doc is pulled into the live checkout, yet the service that reads it is
    left running, so the check tests the old process (ticket
    home-manager-832c.5.2 changes this).
    """
    if units and ("openclaw.quadlets" in paths or host_units(paths)):
        return list(units)
    return []


def host_script(paths, units):
    """The bash script that fast-forwards the live checkout and installs what
    the commits touched. Exit codes: 10 fast-forward, 11 drift, 12 install,
    13 restart."""
    paths = list(paths)  # read twice below: restart_units sees every path
    quadlets = "openclaw.quadlets" in paths
    copies = host_units(paths)
    restart = restart_units(paths, units)
    script = ["set -u", "cd ~/openclaw-config",
              "./quadlet-drift.py </dev/null >/tmp/marble-drift.$$ 2>&1; d=$?",
              "git pull -q --ff-only || exit 10"]
    if quadlets:
        script += ["[ $d -eq 0 ] || { cat /tmp/marble-drift.$$; exit 11; }",
                   "podman quadlet install openclaw.quadlets --replace </dev/null >/dev/null || exit 12",
                   "./quadlet-drift.py --prune </dev/null >/dev/null || exit 12",
                   "systemctl --user daemon-reload || exit 12"]
    for p in copies:
        script += [f"cp {p} ~/.config/systemd/user/ || exit 12"]
    if copies:
        script += ["systemctl --user daemon-reload || exit 12"]
    if restart:
        # Restart only the units that still exist: an undo that reverts an added
        # unit removes it, so it has nothing to restart (issue #232). A unit that
        # is missing after a forward deploy fails the change's check instead.
        script += ["set --", "for u in " + " ".join(map(shlex.quote, restart)) + "; do",
                   '  [ "$(systemctl --user show -P LoadState -- "$u")" = not-found ] || set -- "$@" "$u"',
                   "done",
                   '[ $# -eq 0 ] || systemctl --user restart -- "$@" || exit 13']
    script += ["rm -f /tmp/marble-drift.$$"]
    return "\n".join(script)


def check_script(command, units):
    """The host command: the change's own check, then its units must be up."""
    script = f"timeout {CHECK_TIMEOUT} bash -c {shlex.quote(command)} </dev/null"
    if units:
        script += f" && bash -c {shlex.quote(UNITS_UP)} units " + " ".join(map(shlex.quote, units))
    return script


def deploy(paths, units):
    """Fast-forward the live checkout and install what the commits touched."""
    proc = host(host_script(paths, units), timeout=300)
    err = clip((proc.stdout + proc.stderr).decode(errors="replace"), 400, tail=True)
    if proc.returncode == 10:
        notice("a deploy stopped: the fast-forward failed",
               f"Pass {PASS} pushed to main, but `git pull --ff-only` in ~/openclaw-config failed, so "
               f"the deploy installed nothing. {clip(err, 300, tail=True)}")
        return "the fast-forward of the live checkout failed"
    if proc.returncode == 11:
        return f"the drift check shows units another agent changed: {clip(err, 200, tail=True)}"
    if proc.returncode != 0:
        return f"the install failed (exit {proc.returncode}): {err}"
    if any(p.startswith("marble/city/") for p in paths):
        out = subprocess.run([f"{CLONE}/marble/city-apply.sh"], cwd=WORKTREE, capture_output=True,
                             text=True, timeout=180)
        if out.returncode != 0:
            return f"city-apply.sh failed: {clip(out.stdout + out.stderr, 300, tail=True)}"
    return None


def check(command, units):
    proc = host(check_script(command, units), timeout=CHECK_TIMEOUT + 30)
    return proc.returncode == 0, clip((proc.stdout + proc.stderr).decode(errors="replace"), 300, tail=True)


def result(outcome, res, change, summary, **extra):
    meta = {"marble.result": res, "marble.change": change["change_id"], "marble.class": change["class"],
            "marble.title": change["title"], "marble.issue": change.get("issue", "")}
    meta.update({f"marble.{k}": v for k, v in extra.items()})
    try:
        if not RECEIPT:
            raise wt.ReceiptError("no worktree receipt was handed to deploy")
        bead, saved = RECEIPT
        receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
        if receipt["attempt_id"] != saved["attempt_id"]:
            raise wt.ReceiptError("the worktree receipt changed during deploy")
        if receipt["cleanup"] != "done":
            receipt = wt.cleanup(bead)
        meta["marble.worktree_cleanup"] = receipt["cleanup"]
    except (wt.ReceiptError, OSError, ValueError) as e:
        meta["marble.worktree_cleanup"] = "pending"
        meta["gc.failure_reason"] = wt.FAIL_CLOSED
        meta["marble.worktree_cleanup_error"] = str(e)[:200]
    done(outcome, summary, meta)


def main():
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")
    try:
        change = next(c for c in json.loads((PASS_DIR / "plan.json").read_text())["changes"]
                      if c["change_id"] == cid)
    except (OSError, ValueError, StopIteration, KeyError) as e:
        done("fail", f"Change {cid!r} is not in plan.json: {e}")
    files = [f for f in change["files"].split(",") if f]
    units = [u for u in change["units"].split(",") if u]
    git("fetch", "-q", "origin")
    if RECEIPT:
        # Fail closed before a push if the worktree no longer matches the
        # exact receipt published by prepare.
        bead, saved = RECEIPT
        receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
        wt.verify_identity(receipt, bead_id=bead, repo=CLONE, expected_path=WORKTREE,
                           expected_branch=saved["branch"])
        wt.verify(bead_id=bead, receipt=receipt, repo=CLONE)
    commits = git("rev-list", "--reverse", "origin/main..HEAD").split()
    # The guard below must be complete before anything is pushed. If the
    # worktree receipt is gone, deploy cannot ship a commit as this change.
    if not RECEIPT:
        done("fail", f"Deploy {cid} has no worktree receipt; no commit was pushed.",
             {"marble.worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    if not commits:
        result("skipped", "skipped", change, f"{change['title']}: the apply step made no commit.")
    diff_range = "origin/main..HEAD"
    paths = git("diff", "--name-only", diff_range).split()
    try:
        claimed_files, claimed_units = live_claims()
    except RuntimeError as e:
        result("fail", "failed", change, f"{change['title']}: {e}")
    hit = sorted(set(paths) & claimed_files)
    busy = sorted({u.rsplit(".", 1)[0] for u in units} & {u.rsplit(".", 1)[0] for u in claimed_units})
    problems = guard_violations(diff_range, files)
    if hit or busy or problems:
        why = sentences(([f"another agent's claim on {', '.join(hit + busy)}"] if hit or busy else []) + problems)
        result("skipped", "skipped", change, f"{change['title']}: not deployed: {why}", claims=", ".join(hit + busy))
    # Only this change's own commits go out: authored as Marble and tagged by
    # its apply step. A model session that outlived an earlier pass can commit
    # into the clone too; its commits carry another tag, or none.
    tag = f"Marble-Change: {PASS}/{cid}"
    foreign = [sha[:9] for sha in commits
               if git("log", "-1", "--format=%an", sha) != "Marble"
               or tag not in [l.strip() for l in git("log", "-1", "--format=%B", sha).splitlines()]]
    if foreign:
        result("skipped", "skipped", change, f"{change['title']}: not deployed: the commits "
               f"{', '.join(foreign)} are not Marble's commits for this change (no '{tag}').")

    push = subprocess.run(["git", "-C", WORKTREE, "push", "-q", "origin", "HEAD:main"], capture_output=True,
                          text=True, timeout=120)
    if push.returncode != 0:
        result("fail", "failed", change, f"{change['title']}: the push failed: {push.stderr.strip()[-200:]}")
    head = git("rev-parse", "HEAD")
    link = f"{FORGEJO_WEB}/{REPO}/commit/{head}"
    err = deploy(paths, units)
    ok, out = (False, err) if err else check(change["check"], units)
    if ok:
        result("pass", "applied", change, f"{change['class']}: {change['title']}. Commit {link}. Check passed.",
               commit=head, check="passed")

    # Undo: revert this change's commits, push and deploy again.
    # The Report names the check that failed (spec: "Messages"), or the deploy error.
    why = err or f"`{clip(change['check'], 200)}`" + (f": {clip(out, 200, tail=True)}" if out else "")
    try:
        for sha in reversed(commits):
            git("revert", "--no-edit", sha)
        git("push", "-q", "origin", "HEAD:main")
        undo_err = deploy(paths, units)
        if undo_err:
            raise RuntimeError(undo_err)
    except (RuntimeError, subprocess.SubprocessError) as e:
        notice("an undo failed",
               f"Pass {PASS}: {change['title']} ({link}) failed its check ({clip(why, 200)}), and undoing it "
               f"failed too: {clip(e, 300, tail=True)}")
        result("fail", "undo-failed", change, f"{change['title']}: the check failed ({why}) and the undo "
               f"failed: {e}", commit=head, check="failed")
    revert = git("rev-parse", "HEAD")
    result("pass", "undone", change, f"{change['class']}: {change['title']}. Commit {link} failed its check "
           f"({why}), so Marble undid it with {FORGEJO_WEB}/{REPO}/commit/{revert}.",
           commit=head, revert=revert, check="failed")


if __name__ == "__main__":
    main()
