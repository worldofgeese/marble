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
import signal
import subprocess
import sys
import time
from pathlib import Path

CITY = Path(os.environ.get("GC_CITY") or Path(__file__).resolve().parent.parent)
STEPS = CITY / "assets" / "steps"
PASSES = Path("/srv/marble/passes")
# gc agent-script kills a shell action after 5 minutes. Stop the step before
# that, so that it can still be closed as failed. The clock starts when this
# script does, so its own bd reads count against the same 5 minutes.
STEP_TIMEOUT = 270
START = time.time()
# The step itself must print its result STEP_MARGIN seconds before it is
# killed: _common.budget cuts every inner timeout to MARBLE_STEP_DEADLINE
# (home-manager-832c.5.8). After SIGTERM the group gets KILL_GRACE seconds.
STEP_MARGIN = 15
KILL_GRACE = 5
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ATTEMPT_REF = re.compile(r"(?:\.attempt\.\d+)+$")
sys.dont_write_bytecode = True  # no __pycache__ in the city
from workflows import skip_model_steps  # noqa: E402


class TeardownProofError(Exception):
    """A cleanup teardown's control evidence is missing, malformed or ambiguous."""


def bd(*args):
    return subprocess.run(["bd", *args], cwd=CITY, check=True, capture_output=True,
                          text=True, timeout=60).stdout


def show(bead):
    data = json.loads(bd("show", bead, "--json"))
    return data[0] if isinstance(data, list) else data


def status(bead):
    return show(bead).get("status")


def blockers(bead):
    """Beads that block bead through a blocks edge."""
    out = bd("dep", "list", bead, "--direction=up", "--type=blocks", "--json").strip()
    if not out:
        return []
    data = json.loads(out)
    if not isinstance(data, list):
        raise ValueError("dependency list is not an array")
    return data


# Gas City compiles a step with retry settings to a retry control and a
# [steps.check] step to a ralph control. Attempts of both carry
# gc.control_for, so the proof must see both kinds (home-manager-832c.11.29).
CONTROL_KINDS = ("retry", "ralph")


def controls(root_id):
    """List root_id's candidate retry and ralph control beads, once each."""
    found, seen = [], set()
    for kind in CONTROL_KINDS:
        fields = ("gc.root_bead_id=" + root_id, "gc.kind=" + kind)
        out = bd("list", "--all", "--json", "--limit", "0", *(
            arg for field in fields for arg in ("--metadata-field", field))).strip()
        data = json.loads(out) if out else []
        if not isinstance(data, list):
            raise ValueError("bead list is not an array")
        for item in data:
            key = item.get("id") if isinstance(item, dict) else None
            if key is not None and key in seen:
                continue
            seen.add(key)
            found.append(item)
    return found


def base_step_ref(step_id):
    """Drop the .attempt.N suffix Gas City adds to a step ref."""
    return ATTEMPT_REF.sub("", step_id)


def same_step_ref(left, right):
    """True when two step refs name the same step at a component boundary."""
    if not isinstance(left, str) or not isinstance(right, str) or not left or not right:
        return False
    left, right = base_step_ref(left), base_step_ref(right)
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def named_step_ref(step_id, name):
    """True when name is a whole dot component of step_id, never a substring."""
    if not isinstance(step_id, str) or not isinstance(name, str) or not name:
        return False
    ref = base_step_ref(step_id)
    return ref == name or ref.endswith("." + name)


def settled_teardown(step_bead, root_bead, bead_id, root_id, lookup=None, blocker_lookup=None):
    """True only for the proven attempt of a settled cleanup teardown.

    A compiled cleanup teardown is a retry control whose attempt carries
    gc.control_for (a step name, or an older control bead id) and gc.step_id.
    A [steps.check] step's attempts carry gc.control_for too, pointing at a
    ralph control. The control is found by listing root_id's retry and ralph
    beads and matching that hint, the step ref and the root. Exactly one
    control must match. A retry or ralph control without
    gc.original_kind=cleanup and gc.scope_role=teardown is an ordinary step,
    not a teardown. A cleanup teardown must carry both markers and block
    that exact attempt. Both control and attempt must belong to root_id, which
    must have closed with pass or fail and not been interrupted. An ordinary
    step is simply not a teardown; any incomplete or ambiguous cleanup proof
    raises TeardownProofError so the caller fails closed and surfaces the
    reason.
    """
    lookup = controls if lookup is None else lookup
    blocker_lookup = blockers if blocker_lookup is None else blocker_lookup
    if not isinstance(step_bead, dict):
        raise TeardownProofError("step bead is not an object")
    step_meta = step_bead.get("metadata")
    if not isinstance(step_meta, dict):
        raise TeardownProofError("step metadata is not an object")
    if step_bead.get("id") != bead_id:
        raise TeardownProofError(f"step bead is not {bead_id}")
    if step_bead.get("status") == "closed":
        return False
    if not (
        step_meta.get("gc.control_for")
        or step_meta.get("gc.kind") == "cleanup"
        or step_meta.get("gc.original_kind") == "cleanup"
        or step_meta.get("gc.scope_role") == "teardown"
    ):
        return False
    if not isinstance(root_bead, dict):
        raise TeardownProofError("root bead is not an object")
    root_meta = root_bead.get("metadata")
    if not isinstance(root_meta, dict):
        raise TeardownProofError("root metadata is not an object")
    if root_bead.get("id") != root_id:
        raise TeardownProofError(f"root bead is not {root_id}")
    control_for = step_meta.get("gc.control_for")
    if not isinstance(control_for, str) or not SAFE_ID.fullmatch(control_for):
        raise TeardownProofError("attempt has no valid gc.control_for")
    step_id = step_meta.get("gc.step_id")
    if not isinstance(step_id, str) or not step_id:
        raise TeardownProofError("attempt has no gc.step_id")
    if step_meta.get("gc.root_bead_id") != root_id:
        raise TeardownProofError("attempt belongs to another root")
    step_name_hint = named_step_ref(step_id, control_for)
    try:
        beads = lookup(root_id)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        raise TeardownProofError(f"cannot read control {control_for}: {e}") from e
    if not isinstance(beads, list):
        raise TeardownProofError(
            f"cannot read control {control_for}: bead list is not an array")
    controls_found, mismatches = [], []
    for item in beads:
        if not isinstance(item, dict):
            continue
        control_meta = item.get("metadata")
        if not isinstance(control_meta, dict):
            continue
        item_id = item.get("id")
        item_id_ok = isinstance(item_id, str) and SAFE_ID.fullmatch(item_id)
        item_step = control_meta.get("gc.step_id")
        step_ok = same_step_ref(step_id, item_step)
        root_ok = control_meta.get("gc.root_bead_id") == root_id
        hint_ok = item_id_ok and item_id == control_for or (
            step_name_hint and named_step_ref(item_step, control_for))
        if step_ok and root_ok and hint_ok:
            pass  # a bead id or a step-name hint matched exactly
        elif root_ok and step_ok:
            mismatches.append(f"control {item_id} does not match gc.control_for {control_for}")
            continue
        elif root_ok and not step_ok:
            if step_name_hint or (item_id_ok and item_id == control_for):
                mismatches.append(f"control {item_id} has wrong gc.step_id")
            continue
        else:
            mismatches.append(
                f"control {item_id} has wrong gc.root_bead_id: belongs to another root")
            continue
        controls_found.append(item)
    if not controls_found:
        if mismatches:
            raise TeardownProofError(mismatches[0])
        raise TeardownProofError(f"control {control_for} was not returned")
    if len(controls_found) > 1:
        ids = [str(item.get("id")) for item in controls_found]
        raise TeardownProofError(f"ambiguous controls for {control_for}: {ids}")
    control = controls_found[0]
    control_id = control.get("id")
    if not isinstance(control_id, str) or not SAFE_ID.fullmatch(control_id):
        raise TeardownProofError(f"control {control_for} has no valid bead id")
    control_meta = control["metadata"]
    if control_meta.get("gc.kind") not in CONTROL_KINDS:
        raise TeardownProofError(f"control {control_id} has wrong gc.kind")
    markers = {"gc.original_kind": "cleanup", "gc.scope_role": "teardown"}
    if any(control_meta.get(key) is None for key in markers):
        return False
    for key, value in markers.items():
        if control_meta.get(key) != value:
            raise TeardownProofError(f"control {control_id} has wrong {key}")
    try:
        deps = blocker_lookup(bead_id)
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        raise TeardownProofError(f"cannot read blocks edges of {bead_id}: {e}") from e
    if not isinstance(deps, list):
        raise TeardownProofError(f"blocks edges of {bead_id} are not an array")
    blocks = []
    for dep in deps:
        if not isinstance(dep, dict):
            raise TeardownProofError(f"malformed blocks edge of {bead_id}")
        if dep.get("dependency_type") == "blocks":
            blocks.append(dep.get("id"))
    if blocks != [control_id]:
        raise TeardownProofError(
            f"attempt {bead_id} is not blocked by exactly {control_id}: {blocks}")
    if root_bead.get("status") != "closed":
        return False
    if root_meta.get("gc.kind") != "workflow":
        return False
    if root_meta.get("gc.outcome") not in ("pass", "fail"):
        return False
    if root_meta.get("marble.outcome") == "interrupted":
        return False
    return True


def set_metadata(bead, metadata, notes=None):
    args = ["update", bead]
    if notes is not None:
        args += ["--notes", notes]
    for key, value in metadata.items():
        args += ["--set-metadata", f"{key}={' '.join(str(value).split())}"]
    if len(args) > 2:
        bd(*args)


def kill_group(proc):
    """Stop proc's whole process group: TERM, a grace period, then KILL. The
    step runs in its own session, so this reaches the ssh, git and bd children
    it started too, not just the step script (home-manager-832c.5.8)."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig == signal.SIGTERM:
            try:
                proc.wait(timeout=KILL_GRACE)
            except subprocess.TimeoutExpired:
                pass


def run_group(argv, timeout, **kwargs):
    """subprocess.run in a new process group that is killed whole on timeout,
    and swept when the leader exits so no child outlives the step."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, text=True, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            out, err = proc.communicate(timeout=KILL_GRACE)
        except subprocess.TimeoutExpired:  # a child that left the group holds a pipe
            out, err = "", ""
        raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err) from None
    kill_group(proc)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def run(step, env, pass_dir):
    script = STEPS / f"{step}.py"
    if not re.fullmatch(r"[a-z][a-z-]*", step) or not script.is_file():
        return {"outcome": "fail", "summary": f"Unknown step script {step!r}."}
    deadline = START + STEP_TIMEOUT
    env = dict(env, MARBLE_STEP_DEADLINE=f"{deadline - STEP_MARGIN:.3f}")
    limit = max(deadline - time.time(), 1)
    try:
        proc = run_group([sys.executable, str(script)], limit, env=env, cwd=CITY)
    except subprocess.TimeoutExpired as e:
        (pass_dir / f"{step}.stderr").write_text(e.stderr or "")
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
    step_bead = show(bead)
    # A step can close after it is claimed (a pass interrupted). Never run it,
    # write its metadata or close it again, whatever the state of its root.
    if step_bead.get("status") == "closed":
        print(f"run-step: {bead} is closed; {step} does not run")
        return 0
    pass_bead = show(root) if root != bead else {}
    # Prove the teardown exception before either skip gate. A failed proof is
    # reported as a failed step, never as an ordinary skip.
    try:
        settled = settled_teardown(step_bead, pass_bead, bead, root)
    except TeardownProofError as e:
        why = f"cleanup teardown proof failed: {e}"
        print(f"run-step: {step} on {bead} does not run: {why}", file=sys.stderr)
        if status(bead) != "closed":
            set_metadata(bead, {"gc.outcome": "fail"}, notes=f"Not run: {why}.")
            bd("close", bead, "--reason", f"Not run: {why}."[:200])
        return 0
    # A pass whose model pick failed (marble.failure) skips its other steps,
    # except the request count and an approved settled teardown; its model
    # steps are closed here too.
    closed = pass_bead.get("status") == "closed"
    failure = (pass_bead.get("metadata") or {}).get("marble.failure")
    if failure and step != "count" and not settled:
        why = f"pass {root} was closed" if closed else failure
        print(f"run-step: {step} on {bead} does not run: {why}")
        if not closed:
            try:
                skip_model_steps(root, why)
            except (subprocess.SubprocessError, ValueError) as e:
                print(f"run-step: cannot close the model steps of {root}: {e}", file=sys.stderr)
        if status(bead) != "closed":
            set_metadata(bead, {"gc.outcome": "skipped"}, notes=f"Not run: {why}.")
            bd("close", bead, "--reason", f"Not run: {why}.")
        return 0
    # A runner that restarts with the factory can reach a step of a pass that
    # close-interrupted has closed: never run it, never reopen its result. A
    # settled teardown step is the exception: native scope teardown runs after
    # its root closes, so let it run when settled_teardown allows it.
    if closed and not settled:
        why = f"pass {root} was closed"
        print(f"run-step: {step} on {bead} does not run: {why}")
        if status(bead) != "closed":
            set_metadata(bead, {"gc.outcome": "skipped"}, notes=f"Not run: {why}.")
            bd("close", bead, "--reason", f"Not run: {why}.")
        return 0
    pass_dir = PASSES / root
    pass_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, MARBLE_PASS=root, MARBLE_PASS_DIR=str(pass_dir), MARBLE_STEP=step,
               PYTHONDONTWRITEBYTECODE="1")
    try:
        result = run(step, env, pass_dir)
    except Exception as e:  # never leave the step open
        result = {"outcome": "fail", "summary": f"Step {step} did not run: {e}"}
    outcome = result["outcome"]
    summary = str(result.get("summary") or outcome).strip()
    print(f"run-step: {step} on {bead}: {outcome}: {summary.splitlines()[0]}")
    if status(bead) == "closed":
        print(f"run-step: {bead} was closed while {step} ran (pass interrupted). The result is dropped")
        return 0
    try:
        set_metadata(root, result.get("root_metadata") or {})
    except (subprocess.SubprocessError, OSError) as e:
        summary += f"\n\nCannot write the pass's metadata: {e}"
        outcome = "fail"
    metadata = {"gc.outcome": outcome, **(result.get("metadata") or {})}
    set_metadata(bead, metadata, notes=summary)
    bd("close", bead, "--reason", summary.splitlines()[0][:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
