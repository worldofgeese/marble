#!/usr/bin/env python3
"""Run one mechanical step of a maintenance pass (Forgejo issue #30).

The step runner (agents/runner, assets/runner.yaml) claims a step routed to it
and calls this script with the step's bead in GC_SCRIPT_* variables. The
step's metadata key marble.step names a script in assets/steps/, which prints
one JSON object on stdout:

    {"outcome": "pass", "fail" or "skipped", "summary": "...",
     "metadata": {...}, "root_metadata": {...}}

This script writes the summary to the step's notes, sets gc.outcome and the
metadata on the step (root_metadata on the pass's root bead) and closes the
step, so the pass's finalize step can grade the run. A crash, a timeout or an
unreadable result closes the step as failed: a step is never left open.

The step script runs with MARBLE_PASS (the pass's root bead), MARBLE_PASS_DIR
(/srv/marble/passes/<root>, for its files) and MARBLE_STEP set; its stderr is
kept in MARBLE_PASS_DIR/<step>.stderr.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CITY = Path(os.environ.get("GC_CITY") or Path(__file__).resolve().parent.parent)
STEPS = CITY / "assets" / "steps"
PASSES = Path("/srv/marble/passes")
# gc agent-script kills a shell action after 5 minutes. Stop the step before
# that, so that it can still be closed as failed.
STEP_TIMEOUT = 270
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def bd(*args):
    return subprocess.run(["bd", *args], cwd=CITY, check=True, capture_output=True,
                          text=True, timeout=60).stdout


def show(bead):
    data = json.loads(bd("show", bead, "--json"))
    return data[0] if isinstance(data, list) else data


def status(bead):
    return show(bead).get("status")


def set_metadata(bead, metadata, notes=None):
    args = ["update", bead]
    if notes is not None:
        args += ["--notes", notes]
    for key, value in metadata.items():
        args += ["--set-metadata", f"{key}={' '.join(str(value).split())}"]
    if len(args) > 2:
        bd(*args)


def skip_model_steps(root, why):
    """Close the pass's open model steps (classify) before they come ready: a
    model step can't skip itself when the model doesn't answer (issue #38)."""
    steps = json.loads(bd("list", "--all", "--json", "--limit", "0",
                          "--metadata-field", f"gc.root_bead_id={root}") or "[]")
    for s in steps:
        meta = s.get("metadata") or {}
        if s.get("status") == "closed" or meta.get("gc.run_target") != "maintainer":
            continue
        set_metadata(s["id"], {"gc.outcome": "skipped"}, notes=f"Not run: {why}.")
        # --force: its needs are still open, and it must close before they do.
        bd("close", s["id"], "--force", "--reason", f"Not run: {why}")
def run(step, env, pass_dir):
    script = STEPS / f"{step}.py"
    if not re.fullmatch(r"[a-z][a-z-]*", step) or not script.is_file():
        return {"outcome": "fail", "summary": f"Unknown step script {step!r}."}
    try:
        proc = subprocess.run([sys.executable, str(script)], env=env, cwd=CITY,
                              capture_output=True, text=True, timeout=STEP_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        err = e.stderr or b""
        (pass_dir / f"{step}.stderr").write_bytes(err if isinstance(err, bytes) else err.encode())
        return {"outcome": "fail", "summary": f"Step {step} timed out after {STEP_TIMEOUT}s."}
    (pass_dir / f"{step}.stderr").write_text(proc.stderr)
    try:
        result = json.loads(proc.stdout)
        if not isinstance(result, dict) or result.get("outcome") not in ("pass", "fail", "skipped"):
            raise ValueError("no outcome")
    except ValueError:
        last = (proc.stderr.strip().splitlines() or ["no output"])[-1][:300]
        return {"outcome": "fail",
                "summary": f"Step {step} exited {proc.returncode} without a result: {last}"}
    if proc.returncode != 0:
        result["outcome"] = "fail"
    return result


def main():
    bead = os.environ.get("GC_SCRIPT_BEAD_ID", "")
    if not SAFE_ID.fullmatch(bead):
        print(f"run-step: unsafe bead id {bead!r}", file=sys.stderr)
        return 1
    step = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_STEP", "")
    root = os.environ.get("GC_SCRIPT_BEAD_METADATA_GC_ROOT_BEAD_ID", "")
    if not SAFE_ID.fullmatch(root):
        root = bead
    # A runner that restarts with the factory can reach a step of a pass that
    # close-interrupted has closed: never run it, never reopen its result.
    # A pass whose model pick failed (marble.failure) skips its other steps,
    # except the request count; its model steps are closed here too.
    pass_bead = show(root) if root != bead else {}
    failure = (pass_bead.get("metadata") or {}).get("marble.failure")
    if pass_bead.get("status") == "closed" or (failure and step != "count"):
        why = f"pass {root} was closed" if pass_bead.get("status") == "closed" else failure
        print(f"run-step: {step} on {bead} does not run: {why}")
        if failure and pass_bead.get("status") != "closed":
            try:
                skip_model_steps(root, why)
            except (subprocess.SubprocessError, ValueError) as e:
                print(f"run-step: could not close the model steps of {root}: {e}", file=sys.stderr)
        if status(bead) != "closed":
            set_metadata(bead, {"gc.outcome": "skipped"}, notes=f"Not run: {why}.")
            bd("close", bead, "--reason", f"Not run: {why}")
        return 0
    pass_dir = PASSES / root
    pass_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MARBLE_PASS=root, MARBLE_PASS_DIR=str(pass_dir), MARBLE_STEP=step,
               PYTHONDONTWRITEBYTECODE="1")
    try:
        result = run(step, env, pass_dir)
    except Exception as e:  # never leave the step open
        result = {"outcome": "fail", "summary": f"Step {step} could not run: {e}"}
    outcome = result["outcome"]
    summary = str(result.get("summary") or outcome).strip()
    print(f"run-step: {step} on {bead}: {outcome}: {summary.splitlines()[0]}")
    if status(bead) == "closed":
        print(f"run-step: {bead} was closed while {step} ran (pass interrupted); result dropped")
        return 0
    try:
        set_metadata(root, result.get("root_metadata") or {})
    except (subprocess.SubprocessError, OSError) as e:
        summary += f"\n\nThe pass's metadata could not be written: {e}"
        outcome = "fail"
    metadata = {"gc.outcome": outcome, **(result.get("metadata") or {})}
    set_metadata(bead, metadata, notes=summary)
    bd("close", bead, "--reason", summary.splitlines()[0][:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
