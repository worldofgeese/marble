"""Marble's fault wake-ups (spec #1104 section 3, ticket #1105).

A failure wakes an agent before it reaches Tao. Anything that sees a failure
emits one `homelab.fault` event in the city: marble/unit-alert.py for a failed
host unit, and the city's probes (stall-watch, suspension-watch) for their own
red. The homelab-fault order hands it to a fault agent
(assets/fault-intake.py).

The agent reports its work as `homelab.fault.update` events with the fault's
id in the payload:

    {"fault": "<id>", "state": "working" | "fixed" | "explained", "note": "<one line>"}

Whoever emitted the fault owns the 30-minute promise (WINDOW): when Marble has
not said fixed or explained by then, it tells Tao, with the notes. The host
alert does that itself; a probe does it on its next run after WINDOW. A probe's
fault payload says where its alert comes from in `tells_tao`.

Recording is best-effort, as `gc event emit` is: a probe that cannot emit
still tells Tao at WINDOW, so a fault never goes unheard.
"""
import json
import subprocess

FAULT = "homelab.fault"
UPDATE = "homelab.fault.update"
ESCALATED = "homelab.fault.escalated"
STATES = ("working", "fixed", "explained")
WINDOW_MINUTES = 30
EMIT_TIMEOUT = 15  # one gc event emit; well inside every probe's order timeout


def payload(fault, kind, host, unit, tells_tao, **details):
    """The payload of one homelab.fault event."""
    return {"fault": fault, "kind": kind, "host": host, "unit": unit,
            "deadline_minutes": WINDOW_MINUTES, "tells_tao": tells_tao, **details}


def emit(run, subject, message, body, timeout=EMIT_TIMEOUT):
    """Emit homelab.fault with run (workflows.run). True when gc took it."""
    try:
        run("gc", "event", "emit", FAULT, "--subject", subject, "--message", message,
            "--payload", json.dumps(body, sort_keys=True), timeout=timeout)
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False
