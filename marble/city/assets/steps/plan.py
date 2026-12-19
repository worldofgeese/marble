#!/usr/bin/env python3
"""Hand the classify step's changes to the change fan-out (spec: Forgejo issue
#27, "Change classes and guards"; built in issue #33).

classify writes classify.json in the pass directory:

    {"changes": [{"id": "c1", "class": "...", "title": "...", "plan": "...",
                  "files": ["path in openclaw-config", ...], "units": ["x.service"],
                  "check": "a host command that exits 0 when the change works",
                  "issue": 123}]}

This step holds no policy (bead home-manager-832c.6.7). Every plan-time rule --
the class set and the retired classes, claims, paths, units, the factory's
image, migration and deletion, at most MAX_CHANGES -- is enforced in one place,
the classify step's native check, assets/checks/classify.py, which writes
classify-feedback.md so the model learns why a plan was refused. This step
reads that check's verdict, classify-check.json:

- could not run (`"kind": "config"`: no units.json, no clone, no claims):
  fail the step with the check's reason. A broken environment is a fault to
  fix, not a plan the model got wrong;
- refused: plan nothing and report every problem the check named, even when
  classify.json does not parse (pass gcg-195194: a model's broken JSON is a
  refusal, not a failed pass);
- passed, for these exact bytes of classify.json (`plan_sha256`): fan out every
  change, normalised, and drop none;
- missing, unreadable, or for other bytes: that is a bug (the check runs before
  this step and the model writes nothing after it), so plan nothing and fail
  loudly instead of guessing.

It also writes source.md, the words the changes come from (the request, or the
pass's focus), so the apply step can copy exact text that the plan summarized.
This step's gc.output_json feeds the formula marble-change for each change, one
at a time.

The verify step must wait for those changes, but a formula can't name the
fan-out step that the compiler adds (plan-fanout). So this step makes verify
depend on it at run time (`bd dep add`) before it closes.
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, PASS_DIR, done  # noqa: E402

CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])


def _load_check():
    """assets/checks/classify.py, the one place the plan-time rules live."""
    path = Path(__file__).resolve().parents[1] / "checks" / "classify.py"
    spec = importlib.util.spec_from_file_location("marble_classify_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load_check()
MAX_CHANGES = check.MAX_CHANGES
MIGRATIONS = "migrations.json"  # read by assets/steps/migrations.py


def verify_after_fanout():
    wait_for_fanout("verify")


def wait_for_fanout(step, need_fanout=True, bond=None):
    """Make the pass's `step` bead wait for every fan-out bead there is now, or,
    given a bond, for those that expand that formula (gc.bond) only: the
    migrations step has a fan-out of its own, and waiting on it would be a cycle.
    Returns how many it waits for."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import workflows
    beads = workflows.list_beads(f"gc.root_bead_id={PASS}", statuses=workflows.ALL_STATUSES, timeout=60)
    meta = lambda b: b.get("metadata") or {}  # noqa: E731
    verify_beads = [b for b in beads if meta(b).get("marble.step") == step]
    fanout = [b["id"] for b in beads if meta(b).get("gc.kind") == "fanout"
              and (bond is None or meta(b).get("gc.bond") == bond)]
    if not verify_beads or (need_fanout and not fanout):
        raise RuntimeError(f"{step} {[b['id'] for b in verify_beads]} or the fan-out {fanout} is missing")
    for vb in verify_beads:
        existing = {d.get("depends_on_id") for d in (vb.get("dependencies") or [])
                    if isinstance(d, dict) and d.get("type") == "blocks"}
        for f in fanout:
            if f in existing:
                continue
            subprocess.run(["gc", "bd", "dep", "add", vb["id"], f], cwd=CITY, capture_output=True, text=True,
                           timeout=60, check=True)
    return len(fanout)


def write_source():
    """Write source.md: the words this pass's changes come from, for the apply step.
    That is the request (request.json) or the pass's focus (the root's gc.var.focus).
    classify's plan is a summary, and it lost exact text: request #231 gave
    SetWorkingDirectory=, and its plan dropped it (issue #36)."""
    try:
        request = json.loads((PASS_DIR / "request.json").read_text())
        text = f"# {request.get('title', '')}\n\n{request.get('body', '')}"
    except FileNotFoundError:
        out = subprocess.run(["gc", "bd", "show", PASS, "--json"], cwd=CITY, capture_output=True, text=True,
                             timeout=60, check=True)
        root = json.loads(out.stdout or "{}")
        root = root[0] if isinstance(root, list) and root else root
        text = str(((root or {}).get("metadata") or {}).get("gc.var.focus") or "")
    if text.strip():
        (PASS_DIR / "source.md").write_text(text.strip() + "\n")


def target_formula(change):
    """Route migration changes to marble-migration, others to marble-change (.8.4.4)."""
    return "marble-migration" if str((change or {}).get("class") or "").strip() == "migration" else "marble-change"


def fan_out_item(change, number):
    """One change as marble-change receives it; normalises, never judges."""
    issue = change.get("issue")
    return {
        "pass": PASS, "change_id": f"c{number}", "class": change["class"].strip(),
        "title": " ".join(change["title"].split())[:120],
        "plan": " ".join(str(change.get("plan") or "").split())[:2000],
        "files": ",".join(check.clean_path(p) for p in change.get("files") or []),
        "units": ",".join(str(u).strip() for u in change.get("units") or []),
        "check": " ".join(change["check"].split()),
        "issue": str(issue) if isinstance(issue, int) else "",
        "database": str(change.get("database") or "").strip(),
    }


def bug(why):
    """A verdict this step cannot trust: plan nothing, fail, and say it is a bug."""
    done("fail", f"Bug: {why}. The classify check (assets/checks/classify.py) is the only "
                 "place plan-time policy is enforced and it runs before this step, so this "
                 "step plans nothing rather than guess (bead home-manager-832c.6.7).")


def main():
    try:
        verdict = json.loads((PASS_DIR / check.VERDICT).read_text())
        ok = verdict["ok"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        bug(f"no readable classify check verdict ({check.VERDICT}): {e}")
    if verdict.get("kind") == "config":
        done("fail", "\n".join(
            ["The classify check could not run, so no plan was checked. This is a fault "
             "in the pass's environment, not a refused plan: fix it and run the pass again."]
            + [f"Cannot run: {p}" for p in verdict.get("problems") or []]),
             {"marble.changes": 0, "marble.classify_blocked": 1})
    if ok is False:
        refused = [str(p) for p in verdict.get("problems") or []]
        (PASS_DIR / "plan.json").write_text(
            json.dumps({"changes": [], "dropped": refused}, indent=1) + "\n")
        done("pass", "\n".join(["0 changes go ahead: the classify check refused the plan."]
                               + [f"Refused {p}" for p in refused]),
             {"marble.changes": 0, "marble.dropped": len(refused),
              "gc.output_json": json.dumps({"changes": []})})
    try:
        raw = (PASS_DIR / "classify.json").read_bytes()
        proposed = json.loads(raw).get("changes") or []
    except (OSError, ValueError, AttributeError) as e:
        done("fail", f"classify.json is missing or not JSON: {e}")
    if ok is not True or verdict.get("plan_sha256") != check.plan_digest(raw):
        bug("the classify check's verdict is not a pass for this classify.json")
    if not isinstance(proposed, list) or len(proposed) > MAX_CHANGES:
        bug(f"the check passed a plan that is not a list of at most {MAX_CHANGES} changes")
    kept = []
    try:
        for change in proposed:
            kept.append(fan_out_item(change, len(kept) + 1))
    except (KeyError, AttributeError, TypeError) as e:
        bug(f"the check passed a change plan.py cannot read: {e!r}")
    (PASS_DIR / "plan.json").write_text(json.dumps({"changes": kept, "dropped": []}, indent=1) + "\n")
    # A migration goes through marble-migration (#1109): the migrations step fans it out,
    # and marble-change gets the rest. plan.json and marble.changes still count them all.
    migrations = [c for c in kept if target_formula(c) == "marble-migration"]
    kept_changes = [c for c in kept if target_formula(c) == "marble-change"]
    (PASS_DIR / MIGRATIONS).write_text(json.dumps({"migrations": migrations}, indent=1) + "\n")
    no_source = None
    try:
        write_source()
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError) as e:
        no_source = f"No source.md for the apply step: {e}"
    try:
        verify_after_fanout()
    except (RuntimeError, subprocess.SubprocessError, ValueError) as e:
        done("fail", f"Cannot make verify wait for the changes: {e}")
    summary = [f"{len(kept)} changes go ahead, one at a time"
               + (": " + "; ".join(f"{c['change_id']} {c['class']}: {c['title']}" for c in kept) if kept else ".")]
    summary += [no_source] if no_source else []
    done("pass", "\n".join(summary), {"marble.changes": len(kept), "marble.dropped": 0,
                                       "gc.output_json": json.dumps({"changes": kept_changes})})


if __name__ == "__main__":
    main()
