"""The city's own workflows: maintenance passes and requests (issues #30, #35).

A workflow is the root bead (gc.kind=workflow) of a city formula
(formulas/*.toml). close-interrupted.py closes the open ones at every factory
start; order-check.py keeps them to one at a time.
"""
import json
import os
import subprocess
import time
from datetime import timezone
from pathlib import Path

CITY = Path(__file__).resolve().parent.parent
OPEN = ("open", "in_progress", "blocked")
RUN_TIMEOUT = 90  # one bd or gc call, when the order's deadline leaves that much
# The order's deadline is set this far ahead of Gas City's own timeout, so the
# script still prints what it did (and what it could not do) before it is killed.
DEADLINE_MARGIN = 10

# Set by deadline(): the monotonic time by which this order's script must be done.
DEADLINE = None
_run = subprocess.run


def budget(timeout=None):
    """timeout cut to what is left before DEADLINE; past it a token 0.1 s, so the
    call raises subprocess.TimeoutExpired at once instead of outliving the order
    (the same rule as steps/_common.budget for pass steps)."""
    if DEADLINE is None:
        return timeout
    left = max(DEADLINE - time.monotonic(), 0.1)
    return left if timeout is None else min(timeout, left)


def time_left():
    """Seconds before DEADLINE, or None when no deadline was set."""
    return None if DEADLINE is None else DEADLINE - time.monotonic()


def _bounded_run(*args, timeout=None, **kwargs):
    return _run(*args, timeout=budget(timeout), **kwargs)


def deadline(order_timeout, margin=DEADLINE_MARGIN):
    """Bound this process to its order's timeout (bead home-manager-832c.11.13).

    Gas City kills an exec order or a condition check at its `timeout` /
    `check_timeout`. Each order script declares that number (ORDER_TIMEOUT or
    CHECK_TIMEOUT, pinned to orders/*.toml by tests/test_order_timeouts.py) and
    calls this first: every subprocess.run in the process, run() and the modules
    it loads included, then gets at most what is left, so the sum of the inner
    timeouts can no longer exceed the order's. The same deadline goes to
    MARBLE_STEP_DEADLINE, so a step module it loads (stall-watch loads
    pick-model.py) and any child step cut their own calls to it too."""
    global DEADLINE
    DEADLINE = time.monotonic() + order_timeout - margin
    os.environ["MARBLE_STEP_DEADLINE"] = f"{time.time() + order_timeout - margin:.3f}"
    subprocess.run = _bounded_run


def run(*args, timeout=RUN_TIMEOUT):
    return subprocess.run(args, cwd=CITY, check=True, capture_output=True, text=True,
                          timeout=budget(timeout)).stdout


def workflows(include_closed=False, created_after=None):
    """Yield (bead, formula name) for every workflow of a city formula.

    created_after (a datetime) bounds the closed history to recent roots: the
    list grows by every pass ever run, and the order checks read it each tick."""
    formulas = {p.stem for p in (CITY / "formulas").glob("*.toml")}
    status = ["--all"] if include_closed else ["--status", ",".join(OPEN)]
    if created_after is not None:
        status += ["--created-after", created_after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]
    out = run("bd", "list", "--json", *status, "--metadata-field", "gc.kind=workflow",
              "--limit", "0").strip()
    for bead in json.loads(out) if out else []:
        meta = bead.get("metadata") or {}
        name = meta.get("gc.formula_name") or meta.get("gc.formula")
        if meta.get("gc.kind") == "workflow" and name in formulas:
            yield bead, name


def skip_model_steps(root, why):
    """Close the pass's open model steps as skipped, the ones still waiting for
    their needs too: a model step can't skip itself when the model doesn't
    answer (issues #38 and #228)."""
    out = run("bd", "list", "--all", "--json", "--limit", "0",
              "--metadata-field", f"gc.root_bead_id={root}").strip()
    for s in json.loads(out) if out else []:
        meta = s.get("metadata") or {}
        if s.get("status") == "closed" or meta.get("gc.run_target") != "maintainer":
            continue
        run("bd", "update", s["id"], "--set-metadata", "gc.outcome=skipped", "--notes", f"Not run: {why}.")
        # --force: its needs are still open, and it must close before they do.
        run("bd", "close", s["id"], "--force", "--reason", f"Not run: {why}")
