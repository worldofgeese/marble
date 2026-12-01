"""Marble's exit-code contract: 0, 1, 75, 78 (bead home-manager-832c.11.16).

    EX_OK        0   done / pass / due
    EX_REFUSED   1   a verdict: refused, not yet, changed, current, not due
    EX_TEMPFAIL 75   no verdict: something did not answer; trying again can work
    EX_CONFIG   78   no verdict: an input or a tool is unusable; trying again cannot

75 and 78 are sysexits.h's EX_TEMPFAIL and EX_CONFIG. Every program of the city
uses these names, never the bare numbers (tests/test_exit_codes.py).

Where the contract changes behaviour:

- A pass step (assets/steps/) that fails passes its class to done(), which
  writes gc.failure_class through failure_meta(). Gas City 1.5.1 retries a
  failed attempt under [steps.retry] only when gc.failure_class=transient; a
  fail with no class is hard (internal/dispatch/retry.go classifyRetryAttempt).
  So 75 is retried and 78 is not.
- A condition order's check (order-check.py, model_rank.py --status) exits 75
  or 78 instead of a traceback, and reports a 78 with a gc event
  (report_broken), because Gas City reads every nonzero check as "not due" and
  a broken check would otherwise never fire its order, silently.

Where it changes nothing, and why:

- Gas City reads an exec order's exit as ok or failed only, so the exec
  orders (close-interrupted, stall-watch, telegram-relay, suspension-watch)
  exit 0 or 1; a 75 there would say nothing more to anyone.

A [steps.check] script (checks/) already kept the contract: Gas City 1.5.1
re-runs a check that exits 75 without spending an attempt (formula-spec-v2,
"Infrastructure outcomes"). It reads 78 like 1, a "not yet" that spends one:
78 there is for the record and for people, and no Gas City 1.5.1 primitive
holds a step on it.
"""
import json
import subprocess
import tempfile
import time
from pathlib import Path

EX_OK = 0
EX_REFUSED = 1
EX_TEMPFAIL = 75
EX_CONFIG = 78

TRANSIENT = "transient"
HARD = "hard"
BROKEN_EVENT = "marble.order.check_broken"
# A condition check runs every patrol tick: one event an hour for the same
# breakage, and one at once when the reason changes.
BROKEN_EVERY = 3600
BROKEN_STAMPS = Path(tempfile.gettempdir()) / "marble-check-broken"
# Off until the order's own process turns it on (a script's __main__), so a test
# that calls main() never writes to a real city's event log.
EVENTS = False


def enable_events():
    global EVENTS
    EVENTS = True


def failure_meta(transient, reason=None):
    """The gc.failure_* metadata of a failed step attempt."""
    meta = {"gc.failure_class": TRANSIENT if transient else HARD}
    if reason:
        meta["gc.failure_reason"] = reason
    return meta


def failure_class(code):
    """A program's exit code as a step's failure class: only 75 can be retried."""
    return TRANSIENT if code == EX_TEMPFAIL else HARD


def report_broken(order, message, runner=None, stamps=None, now=None):
    """Make a broken condition check visible: a gc event (`gc events`) once an
    hour per order and reason. Never raises: the check still exits EX_CONFIG.
    Returns True when it emitted."""
    if not EVENTS:
        return False
    runner = subprocess.run if runner is None else runner
    now = time.time() if now is None else now
    stamp = Path(BROKEN_STAMPS if stamps is None else stamps) / f"{order}.json"
    try:
        last = json.loads(stamp.read_text())
        if last.get("message") == message and now - float(last.get("at", 0)) < BROKEN_EVERY:
            return False
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        runner(["gc", "event", "emit", BROKEN_EVENT, "--subject", order,
                "--message", message[:500]], capture_output=True, text=True, timeout=15)
    except (subprocess.SubprocessError, OSError):
        return False
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"message": message, "at": now}))
    except OSError:
        pass
    return True
