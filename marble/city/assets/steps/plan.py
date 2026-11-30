#!/usr/bin/env python3
"""Check the classify step's changes and hand them to the change fan-out (spec:
Forgejo issue #27, "Change classes and guards"; built in issue #33).

classify writes classify.json in the pass directory:

    {"changes": [{"id": "c1", "class": "...", "title": "...", "plan": "...",
                  "files": ["path in openclaw-config", ...], "units": ["x.service"],
                  "check": "a host command that exits 0 when the change works",
                  "issue": 123}]}

It also writes source.md, the words the changes come from (the request, or the
pass's focus), so the apply step can copy exact text that the plan summarized.

A change is dropped, with its reason in the summary, when it names an unknown
or retired class, touches a claimed file or unit, leaves a path inside the repository,
has no check, changes the factory's image (marble/Containerfile: the
factory steps own it), or is a migration or a deletion. Those two classes need the
backup-first guard (run the volume's Zerobyte job, read the new snapshot back)
and a rehearsal on a copy, and no step does either yet, so a pass never makes
them (follow-up of issue #33). At most MAX_CHANGES go ahead, one at a time: this step's
gc.output_json feeds the formula marble-change for each.

The verify step must wait for those changes, but a formula can't name the
fan-out step that the compiler adds (plan-fanout). So this step makes verify
depend on it at run time (`bd dep add`) before it closes.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, PASS_DIR, done  # noqa: E402

CITY = os.environ.get("GC_CITY") or str(Path(__file__).resolve().parents[2])

MAX_CHANGES = 3
CLASSES = {"docs", "config", "security", "secret", "suppression", "restart", "hold",
           "migration", "deletion", "factory", "log-noise"}
# An exact image tag is not a change class (GLOSSARY.md, "Change class"): a unit's
# image floats, or the unit carries a hold. The factory steps own the factory's
# image and the tool versions its Containerfile pins, so no step bumps an image
# version, and a plan that still names this class is refused by name (issue #832c.6.1).
RETIRED = {"version-bump": "no class bumps an image version: a unit's image floats, or the "
                           "unit carries a hold, and the factory steps own marble/Containerfile "
                           "and the tool versions it pins"}
NEEDS_BACKUP = {"migration", "deletion"}
UNIT = re.compile(r"[\w@.-]+\.(service|timer|container|socket)")
ALWAYS_ALLOWED = {"AGENTS.md", "GLOSSARY.md"}
# factory-build and factory-upgrade own the factory's image (issue #34).
FACTORY_IMAGE = {"marble/Containerfile"}


def backup_proof(context):
    """Return verified backup-and-rehearsal proof, or None.

    assets/zerobyte.py can verify an offline task receipt, but it does not
    restore a database or rehearse a migration on a copy. No step records a
    rehearsal, so this stays None and NEEDS_BACKUP changes stay blocked. Do
    not replace this with a bare backup_guard flag or a receipt alone.
    """
    return None


def clean_path(p):
    p = str(p).strip().lstrip("./")
    if not p or p.startswith("/") or ".." in Path(p).parts:
        raise ValueError(f"path {p!r} is not inside the repository")
    return p


def verify_after_fanout():
    out = subprocess.run(["bd", "list", "--all", "--json", "--metadata-field", f"gc.root_bead_id={PASS}",
                          "--limit", "0"], cwd=CITY, capture_output=True, text=True, timeout=60, check=True)
    beads = json.loads(out.stdout or "[]")
    meta = lambda b: b.get("metadata") or {}  # noqa: E731
    verify = [b["id"] for b in beads if meta(b).get("marble.step") == "verify"]
    fanout = [b["id"] for b in beads if meta(b).get("gc.kind") == "fanout"]
    if not verify or not fanout:
        raise RuntimeError(f"verify {verify} or the fan-out {fanout} is missing")
    for v in verify:
        for f in fanout:
            subprocess.run(["bd", "dep", "add", v, f], cwd=CITY, capture_output=True, text=True,
                           timeout=60, check=True)


def write_source():
    """Write source.md: the words this pass's changes come from, for the apply step.
    That is the request (request.json) or the pass's focus (the root's gc.var.focus).
    classify's plan is a summary, and it lost exact text: request #231 gave
    SetWorkingDirectory=, and its plan dropped it (issue #36)."""
    try:
        request = json.loads((PASS_DIR / "request.json").read_text())
        text = f"# {request.get('title', '')}\n\n{request.get('body', '')}"
    except FileNotFoundError:
        out = subprocess.run(["bd", "show", PASS, "--json"], cwd=CITY, capture_output=True, text=True,
                             timeout=60, check=True)
        root = json.loads(out.stdout or "{}")
        root = root[0] if isinstance(root, list) and root else root
        text = str(((root or {}).get("metadata") or {}).get("gc.var.focus") or "")
    if text.strip():
        (PASS_DIR / "source.md").write_text(text.strip() + "\n")


def main():
    try:
        context = json.loads((PASS_DIR / "context.json").read_text())
    except (OSError, ValueError) as e:
        done("fail", f"No context for the plan: {e}")
    try:
        proposed = json.loads((PASS_DIR / "classify.json").read_text()).get("changes") or []
    except (OSError, ValueError, AttributeError) as e:
        done("fail", f"classify.json is missing or not JSON: {e}")
    claimed = set(context["claims"]["files"])
    claimed_units = set(context["claims"]["units"])
    # The classify check runs before this step and leaves its verdict beside the plan
    # (assets/checks/classify.py). When it refused, plan nothing and report why: the pass
    # must not spend changes its own plan can no longer trust. The validation below stays
    # the last line of defence for a plan that no check saw.
    refused = []
    try:
        verdict = json.loads((PASS_DIR / "classify-check.json").read_text())
        if verdict.get("ok") is False:
            refused = [str(p) for p in verdict.get("problems") or []]
    except (OSError, ValueError, AttributeError):
        pass
    if refused:
        (PASS_DIR / "plan.json").write_text(
            json.dumps({"changes": [], "dropped": refused}, indent=1) + "\n")
        done("pass", "\n".join(["0 changes go ahead: the classify check refused the plan."]
                               + [f"Refused {p}" for p in refused]),
             {"marble.changes": 0, "marble.dropped": len(refused),
              "gc.output_json": json.dumps({"changes": []})})
    kept, dropped = [], []
    for n, change in enumerate(proposed if isinstance(proposed, list) else [], start=1):
        try:
            cls = str(change.get("class", "")).strip()
            if cls in RETIRED:
                raise ValueError(f"retired class {cls!r}: {RETIRED[cls]}")
            if cls not in CLASSES:
                raise ValueError(f"unknown class {cls!r}")
            files = [clean_path(p) for p in change.get("files") or []]
            units = [str(u).strip() for u in change.get("units") or []]
            for u in units:
                if not UNIT.fullmatch(u):
                    raise ValueError(f"unit {u!r} is not a unit name")
            hit = sorted((set(files) - ALWAYS_ALLOWED) & claimed)
            if hit:
                raise ValueError(f"another agent's claim on {', '.join(hit)}")
            busy = sorted({u.rsplit(".", 1)[0] for u in units}
                          & {u.rsplit(".", 1)[0] for u in claimed_units})
            if busy:
                raise ValueError(f"another agent's claim on the units {', '.join(busy)}")
            check = " ".join(str(change.get("check") or "").split())
            if not check:
                raise ValueError("no check")
            if FACTORY_IMAGE & set(files):
                raise ValueError("the factory steps build, rehearse and ship the factory's image")
            if cls in NEEDS_BACKUP and backup_proof(context) is None:
                raise ValueError("a migration or deletion needs a verified backup and a rehearsal "
                                 "on a copy; no step supplies either")
            title = " ".join(str(change.get("title") or "").split())[:120]
            if not title:
                raise ValueError("no title")
            issue = change.get("issue")
            kept.append({
                "pass": PASS, "change_id": f"c{len(kept) + 1}", "class": cls, "title": title,
                "plan": " ".join(str(change.get("plan") or "").split())[:2000],
                "files": ",".join(files), "units": ",".join(units), "check": check,
                "issue": str(issue) if isinstance(issue, int) else "",
            })
        except (ValueError, AttributeError, TypeError) as e:
            dropped.append(f"change {n} ({change.get('title') if isinstance(change, dict) else change}): {e}")
    if len(kept) > MAX_CHANGES:
        dropped += [f"{c['title']}: over the limit of {MAX_CHANGES} changes a pass" for c in kept[MAX_CHANGES:]]
        kept = kept[:MAX_CHANGES]
    (PASS_DIR / "plan.json").write_text(json.dumps({"changes": kept, "dropped": dropped}, indent=1) + "\n")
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
    summary += [f"Dropped {d}" for d in dropped] + ([no_source] if no_source else [])
    done("pass", "\n".join(summary), {"marble.changes": len(kept), "marble.dropped": len(dropped),
                                       "gc.output_json": json.dumps({"changes": kept})})


if __name__ == "__main__":
    main()
