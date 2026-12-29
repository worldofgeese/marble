#!/usr/bin/env python3
"""Verify the stack after a pass's changes (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #33).

Reads the failed units and unhealthy containers on the host again and compares
them with the context step's reading from before the changes (context.json,
written before classify plans anything). This step fails on a unit or a
container that became failed or unhealthy during the pass, and on one that was
already broken but that a change touched: a unit plan.json names or a deploy
step acted on (marble.units). A unit that was already failed before the pass
and that no change touched did not break during it, so it does not fail the
pass: it is listed as pre-existing in the summary and in marble.preexisting,
and the Report names it (home-manager-832c.11.32: pass ma-e5fhd failed on
mother-recovery-checkpoint.service, failed since 00:30, before the pass began).
When the touched units cannot be read, every pre-existing problem fails the
step, as before.

A pass whose model pick failed (MARBLE_PASS_FAILURE, from run-step.py's
marble.failure) still runs this step, and its context step did not run: there
is no baseline, and the pass changed nothing, so every failed unit and
unhealthy container is listed as already broken, not caused by the pass (bead
home-manager-832c.11.38).
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, PASS_DIR, clip, done, host  # noqa: E402
from marble_core.adapters import commission_probe, files  # noqa: E402
from marble_core.domain import commission  # noqa: E402

CITY = Path(os.environ.get("GC_CITY") or "/srv/marble/city")

READ = r"""
set -e -o pipefail
# Podman's transient health-check units (<container id>-<hex>.service) fail while a
# container starts; the container's health status is what counts.
echo '== failed'
systemctl --user list-units --failed --plain --no-legend | \
  awk '$1 !~ /^[0-9a-f]{64}-[0-9a-f]+[.](service|timer)$/ {print $1}'
echo '== unhealthy'; podman ps --filter health=unhealthy --format '{{.Names}}' </dev/null
echo '== end'
"""


def touched_units(run=subprocess.run):
    """(units this pass's changes touched, error). The units every change in
    plan.json names, and the units every deploy step of this pass acted on.
    error is None, or why the set is unknown."""
    try:
        changes = json.loads((PASS_DIR / "plan.json").read_text())["changes"]
        units = {u for c in changes for u in re.split(r"[\s,]+", str(c.get("units") or "")) if u}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        return None, f"cannot read plan.json: {clip(e, 200)}"
    try:
        steps_by_id = {}
        for st in ("open", "in_progress", "blocked", "closed"):
            proc = run(["gc", "ready", "--status", st, "--metadata-field", f"gc.root_bead_id={PASS}",
                        "--limit", "0", "--json"], cwd=str(CITY), capture_output=True, text=True, timeout=60)
            if proc.returncode != 0:
                return None, f"gc ready could not list the pass's steps: {clip(proc.stderr, 200)}"
            for s in json.loads(proc.stdout or "[]"):
                steps_by_id[s["id"]] = s
        steps = list(steps_by_id.values())
        for step in steps:
            meta = step.get("metadata") or {}
            if meta.get("marble.step") in ("deploy", "undo"):
                units.update(str(meta.get("marble.units") or "").split())
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as e:
        return None, f"bd could not list the pass's steps: {clip(e, 200)}"
    return units, None


def judge(before, now, touched):
    """(outcome, summary, metadata) for the health now against the context
    baseline. touched is the set of units the changes touched, or None when
    unknown (then a pre-existing problem counts as touched)."""
    broke = sorted(set(now["failed"]) - set(before["failed_units"]))
    sick = sorted(set(now["unhealthy"]) - set(before["unhealthy_containers"]))
    old_units = sorted(set(now["failed"]) & set(before["failed_units"]))
    old_sick = sorted(set(now["unhealthy"]) & set(before["unhealthy_containers"]))

    def hit(name, container=False):
        return touched is None or name in touched or (container and f"{name}.service" in touched)

    old_touched = [u for u in old_units if hit(u)] + [c for c in old_sick if hit(c, True)]
    old_alone = [u for u in old_units if not hit(u)] + [c for c in old_sick if not hit(c, True)]
    summary = (f"Failed units: {', '.join(now['failed']) or 'none'}. Unhealthy containers: "
               f"{', '.join(now['unhealthy']) or 'none'}.")
    meta = {"marble.broke": ", ".join(broke + sick), "marble.preexisting": ", ".join(old_alone)}
    if old_alone:
        summary += (f" Already failed before the pass and not touched by it: {', '.join(old_alone)}"
                    " (not caused by this pass).")
    if broke or sick or old_touched:
        if broke or sick:
            summary += " New during this pass: " + ", ".join(broke + sick) + "."
        if old_touched:
            summary += (" Already failed before the pass, and "
                        + ("the pass's touched units are unknown: " if touched is None
                           else "a change touched them: ") + ", ".join(old_touched) + ".")
        meta["marble.broke"] = ", ".join(broke + sick + old_touched)
        return "fail", summary, meta
    return "pass", summary + " Nothing broke during this pass.", meta


def remeasure(directory: Path) -> dict:
    """An observation after the attempt, not proof of adoption or causation."""
    try:
        decision = json.loads((directory / "plan.json").read_text()).get("commission", {})
        items = decision.get("items")
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(items, list):
        return {}
    keys = {row["measure"] for row in items if isinstance(row, dict)
            and isinstance(row.get("measure"), str) and row["measure"] in commission.MEASURES}
    if not keys:
        return {}
    samples = commission_probe.observations()
    result = {key: samples.get(key, {"outcome": "unknown"}) for key in keys}
    files.write_json(directory / "commission-observations.json", result)
    return result


def main():
    no_model = os.environ.get("MARBLE_PASS_FAILURE", "")
    try:
        before = json.loads((PASS_DIR / "context.json").read_text())
        if not isinstance(before["failed_units"], list) or not isinstance(before["unhealthy_containers"], list):
            raise ValueError("invalid health baseline")
    except (OSError, ValueError, KeyError, TypeError) as e:
        if not no_model:
            done("fail", f"No context to compare with: {e}")
        before = None
    proc = host(READ, timeout=90)
    if proc.returncode != 0:
        done("fail", f"Cannot read the host's units: {proc.stderr.decode(errors='replace')[-200:]}")
    now, name, headers = {"failed": [], "unhealthy": []}, None, []
    for line in proc.stdout.decode(errors="replace").splitlines():
        if line.startswith("== "):
            name = line[3:].strip()
            headers.append(name)
        elif name in now and line.strip():
            now[name].append(line.strip())
        elif line.strip():
            done("fail", "Cannot read the host's units: unexpected output.")
    if headers != ["failed", "unhealthy", "end"]:
        done("fail", "Cannot read the host's units: incomplete health output.")
    if before is None:
        # No model, no context step, no change: what is broken now was broken before.
        before = {"failed_units": now["failed"], "unhealthy_containers": now["unhealthy"]}
        outcome, summary, meta = judge(before, now, set())
        done(outcome, f"No model ({no_model}): the pass changed nothing. " + summary, meta)
    touched, error = touched_units() if set(now["failed"]) & set(before["failed_units"]) or \
        set(now["unhealthy"]) & set(before["unhealthy_containers"]) else (set(), None)
    outcome, summary, meta = judge(before, now, touched)
    for key, sample in remeasure(PASS_DIR).items():
        summary += f" Independent {key} observation: {sample['outcome']}; cause unresolved."
        if sample["outcome"] != "working":
            outcome = "fail"
    if error:
        summary += f" Touched units unknown: {error}"
    done(outcome, summary, meta)


if __name__ == "__main__":
    main()
