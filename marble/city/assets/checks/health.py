#!/usr/bin/env python3
"""The health check of one change (spec: Forgejo issue #27, "Deploying a
change"; tickets home-manager-832c.5.4 and .5.5).

Gas City runs this after the settle step's iteration closes, inside the city,
with no arguments and no step identity in its environment. The step's
iteration wrote what to check to `state/settle-request.json` first: the change,
its pass, the units the deploy restarted and how each may be acted on, and the
change's own check command. The settle step writes it with `kind` settle; the
undo step writes it with `kind` undo and its own `feedback` file name, so both
judge a restarted set of units with this one script. Like the step scripts, it reaches systemd and podman
on the host through `ssh host` (assets/steps/_common.py's host()), because the
city has neither. The script:

1. asks systemd about every restarted unit: a service must be active, a oneshot
   must have run to its end with a successful result (a quadlet .build unit is
   inactive once it succeeded), and a timer must be active on its schedule;
2. runs `podman healthcheck run` on the container a unit runs, when that
   container defines a HealthCmd;
3. runs the change's own check command when the plan gave one.

Exit 0: every unit is healthy. Exit 1: not yet — this is a verdict, so Gas City
runs another attempt while the step's budget lasts, and the reasons are written
to the feedback file in the pass dir (`<change>-check-feedback.md`, or the
request's `feedback` name) for the next attempt to read. Exit 75: the host,
systemd or podman did not answer, so there is no verdict and no attempt is
spent. Exit 78: a tool or the request file is missing. Gas City 1.5.1 re-runs
only a 75 without spending an attempt (internal/convergence/gate_infra.go
ClassifyInfraBlind) and reads 78 like 1, so a 78 spends an attempt and, repeated,
fails the step when its attempts run out; the 78 is for the record and for
people (assets/exitcodes.py; home-manager-af4k).
"""
import json
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:  # assets/exitcodes.py
    sys.path.append(str(Path(__file__).resolve().parents[1]))
from exitcodes import EX_CONFIG, EX_OK, EX_TEMPFAIL  # noqa: E402
from exitcodes import EX_REFUSED as EX_NOT_YET  # noqa: E402
# assets/steps/_common.py: the one way a script runs on the host under
# timeout(1), so a killed ssh leaves nothing running there (832c.5.8.2.1).
if str(Path(__file__).resolve().parents[1] / "steps") not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1] / "steps"))
from _common import host_command  # noqa: E402
# A check script may not outlive its own timeout: Gas City stops it there and
# re-runs it without a verdict. Bound the change's own command below that, so a
# slow check is a verdict (not yet) and not an unread timeout.
# ssh waits SSH_MARGIN seconds longer than the remote `timeout`, so a hanging
# command comes back as `timeout`'s 124 (a verdict that spends an attempt) and
# not as an ssh that did not answer (75, none spent; home-manager-832c.5.9).
# The whole script stops by SCRIPT_BUDGET, under the 60 s check timeout of
# formulas/marble-change.toml, whatever the units and the command take.
CHECK_TIMEOUT = 45
TOOL_TIMEOUT = 30
SSH_MARGIN = 5
SCRIPT_BUDGET = 55
clock = time.monotonic
DEADLINE = None  # main() sets it; None leaves the per-call timeouts alone


def left():
    """Seconds left of the script's budget."""
    return float("inf") if DEADLINE is None else DEADLINE - clock()
CITY = Path(__file__).resolve().parents[2]
STATE = CITY.parent / "state"
REQUEST = STATE / "settle-request.json"
# The ssh alias the step scripts use to reach the host (assets/steps/_common.py).
HOST = "host"
TOOLS = ("systemctl", "podman")
PROBE = 'for t in systemctl podman; do command -v "$t" || echo "missing $t"; done'


class Unreachable(Exception):
    """The host, systemd or podman did not answer: no verdict, no attempt spent."""


class Missing(Exception):
    """A tool or the request file is not there: exit 78, which spends an attempt."""


def clip(text, limit, tail=False):
    """text on one line, cut at a word boundary to at most limit characters."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    if tail:
        return "... " + text[len(text) - limit:].partition(" ")[2]
    return text[:limit].rpartition(" ")[0] + " ..."


def run(cmd, timeout=TOOL_TIMEOUT):
    """Run one command. Tests replace this with a stub."""
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout)


def output(proc):
    return clip((proc.stdout or "") + (proc.stderr or ""), 300, tail=True)


def host(script, timeout=TOOL_TIMEOUT, runner=None, own_timeout=False):
    """Run one command on the host, as the step scripts do: under timeout(1)
    on the host with the ssh call's budget (_common.host_command), so a killed
    ssh leaves nothing running there (home-manager-832c.5.8.2.1).

    ssh exits 255 when it cannot reach the host (a reboot, a network fault: no
    verdict), and 127 when the host has no such command (a tool is missing).
    124 is the host-side bound: no answer in time, so no verdict either, unless
    own_timeout says the script carries its own timeout whose 124 is one.
    """
    runner = runner or run
    remaining = left()
    if remaining < 1:
        raise Unreachable(f"the check used its {SCRIPT_BUDGET}s before {clip(script, 120)}")
    timeout = min(timeout, remaining)
    try:
        proc = runner(["ssh", HOST, host_command(script, timeout)], timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Unreachable(f"the host did not answer in {timeout}s: {clip(script, 120)}")
    except (OSError, subprocess.SubprocessError) as e:
        raise Missing(f"ssh could not run: {clip(e, 200)}")
    if proc.returncode == 255:
        raise Unreachable(f"ssh could not reach the host: {output(proc)}")
    if proc.returncode == 124 and not own_timeout:
        raise Unreachable(f"the host did not answer in {timeout:.0f}s: {clip(script, 120)}")
    if proc.returncode == 127:
        raise Missing(f"the host has no {script.split()[0]}: {output(proc)}")
    return proc


def properties(unit, runner=None):
    """The systemd properties this check reads, as a dict."""
    names = "LoadState,ActiveState,SubState,Result,Type,ExecMainExitTimestampMonotonic"
    proc = host(f"systemctl --user show --property={names} -- {shlex.quote(unit)}", runner=runner)
    props = dict(line.split("=", 1) for line in (proc.stdout or "").splitlines() if "=" in line)
    if not props:
        raise Unreachable(f"systemctl --user show {unit}: {output(proc) or 'no answer'}")
    return props


def unit_verdict(unit, kind, runner=None):
    """(healthy, detail) for one restarted unit."""
    props = properties(unit, runner=runner)
    active = props.get("ActiveState", "")
    sub = props.get("SubState", "")
    result = props.get("Result", "")
    ran = props.get("ExecMainExitTimestampMonotonic", "0") not in ("", "0")
    if props.get("LoadState") == "not-found":
        return False, "not found: there is no such user unit"
    if kind == "timer" or unit.endswith(".timer"):
        # A timer's .service is a oneshot the timer starts: deploy reloads it
        # and never starts it, and it is never "active" (it is "activating"
        # while it runs). Judge its timer, then its last run.
        timer = unit if unit.endswith(".timer") else f"{unit.removesuffix('.service')}.timer"
        tprops = props if timer == unit else properties(timer, runner=runner)
        tactive, tsub = tprops.get("ActiveState", ""), tprops.get("SubState", "")
        prefix = "" if timer == unit else f"{timer}: "
        if tactive != "active":
            return False, f"{prefix}the timer is {tactive or 'unknown'} ({tsub or 'no state'})"
        if timer == unit:
            return True, f"the timer is active ({tsub or 'waiting'})"
        if active == "failed" or result not in ("", "success"):
            return False, f"{prefix}the timer is active, but its last run failed (Result={result or 'unknown'})"
        if active == "activating":
            return True, f"{prefix}the timer is active and a run is in progress"
        return True, f"{prefix}the timer is active" + ("; its last run succeeded" if ran else "; it has not run yet")
    if kind == "oneshot" or props.get("Type") == "oneshot":
        if result != "success":
            return False, f"its last run failed (Result={result or 'unknown'})"
        if not ran:
            return False, f"it has not run to its end ({active or 'unknown'} {sub})"
        return True, "its last run succeeded"
    if active == "active":
        return True, f"active ({sub or 'running'})"
    return False, f"{active or 'unknown'} ({sub or 'no state'}), result {result or 'unknown'}"


def container_of(unit, runner=None):
    """The container a Quadlet unit runs, or None when the unit runs no container."""
    if not unit.endswith(".service"):
        return None
    stem = unit[: -len(".service")]
    for name in (f"systemd-{stem}", stem):
        proc = host(f"podman container exists {shlex.quote(name)}", runner=runner)
        if proc.returncode == 0:
            return name
        if proc.returncode != 1:  # 1 is "no such container"
            raise Unreachable(f"podman container exists {name}: {output(proc)}")
    return None


def container_verdict(name, runner=None):
    """(healthy, detail) for a container's HealthCmd, or None when it has none."""
    proc = host(f"podman inspect --format '{{{{.Config.Healthcheck}}}}' {shlex.quote(name)}",
                runner=runner)
    if proc.returncode != 0:
        raise Unreachable(f"podman inspect {name}: {output(proc)}")
    spec = (proc.stdout or "").strip()
    if not spec or spec in ("<nil>", "<no value>", "map[]"):
        return None
    proc = host(f"podman healthcheck run {shlex.quote(name)}", runner=runner)
    out = output(proc)
    if proc.returncode == 0:
        return True, "the container's health check passed"
    if proc.returncode in (125, 126, 127):
        raise Unreachable(f"podman healthcheck run {name} (exit {proc.returncode}): {out}")
    return False, f"the container's health check failed: {out or 'unhealthy'}"


def command_verdict(command, runner=None):
    """(healthy, detail) for the change's own check, or None when it has none."""
    if not command.strip():
        return None
    # What is left of the script's budget bounds the command too, always with
    # SSH_MARGIN spare so its own timeout fires first.
    limit = int(min(CHECK_TIMEOUT, left() - SSH_MARGIN))
    if limit < 1:
        raise Unreachable(f"the check used its {SCRIPT_BUDGET}s before `{clip(command, 120)}`")
    script = f"timeout {limit} bash -c {shlex.quote(command)} </dev/null"
    proc = host(script, timeout=limit + SSH_MARGIN, runner=runner, own_timeout=True)
    if proc.returncode == 0:
        return True, f"`{clip(command, 160)}` passed"
    if proc.returncode == 124:
        return False, f"`{clip(command, 160)}` did not finish in {limit}s"
    return False, f"`{clip(command, 160)}` exited {proc.returncode}: {output(proc) or 'no output'}"


def feedback_path(request):
    """Where this verdict is written for the next attempt to read.

    The undo step names its own file, so an undo's verdict never overwrites the
    settle verdict that made the undo necessary.
    """
    pass_dir = Path(request.get("pass_dir") or f"/srv/marble/passes/{request.get('pass', 'manual')}")
    name = request.get("feedback") or f"{request.get('change', 'change')}-check-feedback.md"
    return pass_dir / name


def feedback(request, rows, verdicts):
    """The markdown the next attempt reads: what is not up yet, and why."""
    kind = request.get("kind") or "settle"
    lines = [f"# {kind.capitalize()} check for {request.get('change')}: not healthy yet", "",
             f"Pass {request.get('pass')}, change {request.get('change')}, "
             f"checked {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}.", "",
             f"The {kind} step runs this check again while its attempts last, so a unit that is",
             "still starting needs no action. Something that stays listed here is broken.", ""]
    if rows:
        lines += ["## Units", "", "| Unit | State |", "|---|---|"]
        lines += [f"| {unit} | {detail} |" for unit, detail in rows]
        lines.append("")
    if verdicts:
        lines += ["## The change's own check", ""]
        lines += [f"- {detail}" for detail in verdicts]
        lines.append("")
    return "\n".join(lines)


def main():
    """check(), bounded by SCRIPT_BUDGET."""
    global DEADLINE
    DEADLINE = clock() + SCRIPT_BUDGET
    try:
        return check()
    finally:
        DEADLINE = None


def check():
    try:
        if not shutil.which("ssh"):
            raise Missing("ssh is not on the PATH the check runs with")
        probe = host(PROBE)
        for name in TOOLS:
            if f"missing {name}" in (probe.stdout or ""):
                raise Missing(f"the host has no {name}")
        request = json.loads(REQUEST.read_text())
    except Missing as e:
        print(str(e), file=sys.stderr)
        return EX_CONFIG
    except Unreachable as e:
        print(f"the check could not reach the host: {clip(e, 300)}", file=sys.stderr)
        return EX_TEMPFAIL
    except (OSError, ValueError) as e:
        print(f"the settle request {REQUEST} is missing or unreadable: {clip(e, 200)}", file=sys.stderr)
        return EX_CONFIG

    kind = request.get("kind") or "settle"
    if request.get("deploy") != "applied":
        why = ("the change is healthy, so it is not undone" if kind == "undo"
               else "the deploy applied nothing")
        print(f"nothing to {kind}: {why} ({request.get('deploy') or 'missing'})")
        return EX_OK

    units = request.get("units") or []
    kinds = request.get("kinds") or {}
    rows, verdicts = [], []
    try:
        for unit in units:
            ok, detail = unit_verdict(unit, kinds.get(unit, "service"))
            if not ok:
                rows.append((unit, detail))
                continue
            container = container_of(unit)
            verdict = container_verdict(container) if container else None
            if verdict and not verdict[0]:
                rows.append((f"{unit} ({container})", verdict[1]))
        # On undo, the change's own check asserts the reverted new state;
        # verify only the restored units and container healthchecks.
        if kind != "undo":
            verdict = command_verdict(request.get("check") or "")
            if verdict and not verdict[0]:
                verdicts.append(verdict[1])
    except Unreachable as e:
        print(f"the check could not reach the host: {clip(e, 300)}", file=sys.stderr)
        return EX_TEMPFAIL
    except Missing as e:
        print(str(e), file=sys.stderr)
        return EX_CONFIG

    if rows or verdicts:
        path = feedback_path(request)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(feedback(request, rows, verdicts))
            note = f"; wrote {path}"
        except OSError as e:
            note = f"; could not write {path}: {clip(e, 200)}"
        for unit, detail in rows:
            print(f"{unit}: {detail}")
        for detail in verdicts:
            print(detail)
        print(f"{request.get('change')} is not healthy yet{note}")
        return EX_NOT_YET

    checked = bool(request.get("check")) and kind != "undo"
    print(f"{request.get('change')} is healthy: {len(units)} units up"
          + ("" if not checked else ", its check passed"))
    return EX_OK


if __name__ == "__main__":
    sys.exit(main())
