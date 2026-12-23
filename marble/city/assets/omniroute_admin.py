#!/usr/bin/env python3
"""Run a gateway admin action in the omniroute-admin@ unit, not in the pass
(bead home-manager-832c.10.23, ADR-0003).

The pass session mounts only `factory_omniroute_api_key`, the restricted key
that reaches the free models and nothing else. The OmniRoute dashboard password
and the raw provider keys are mounted only into the systemd template
`systemd/user/omniroute-admin@.service`, a oneshot container that runs one
action from this tree and exits. Marble starts it herself over her existing
host shell (`ssh host systemctl --user start omniroute-admin@<action>.service`,
marble/ssh_config), so re-ranking and connection repair still need no human.

Why a script and not just ExecStart: systemd hands a template unit only its
instance name, and the pass step needs the action's JSON answer back. The unit
writes that answer to /srv/marble/state/omniroute/<action>.json on the shared
work volume, and the step reads it once `systemctl start` returns. The answer
is the same JSON the program prints: status codes and model ids, never a
credential.

    omniroute_admin.py serve ACTION     inside the unit: run ACTION, write its report
    omniroute_admin.py ACTION           in the city: start the unit, print its report

Actions: apply, plan, verify, check-free-only, health (assets/omniroute-free.py,
with the ranking the city renders) and catalog (assets/model_catalog.py). health
reads the gateway's per-member request counts for assets/combo-health.py: the
counts sit behind the dashboard login, so only this unit can read them. The exit
code is the action's own; 78 is usage, 75 means the unit did not answer
(assets/exitcodes.py).
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# assets/exitcodes.py: the one exit-code contract (bead home-manager-832c.11.16).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
from exitcodes import EX_CONFIG, EX_TEMPFAIL  # noqa: E402
from marble_core.adapters.ssh_peer import SshPeerAdapter  # noqa: E402

sys.dont_write_bytecode = True  # no __pycache__ in the city

ASSETS = Path(__file__).resolve().parent
STATE = Path(os.environ.get("MARBLE_STATE") or "/srv/marble/state")
REPORTS = STATE / "omniroute"
RANKING = STATE / "models" / "model-ranking.json"
UNIT = "omniroute-admin@{}.service"
APPLIER = str(ASSETS / "omniroute-free.py")
ACTIONS = {
    "apply": [APPLIER, "--apply", "--ranking", str(RANKING)],
    "plan": [APPLIER, "--ranking", str(RANKING)],
    "verify": [APPLIER, "--verify", "--ranking", str(RANKING)],
    "check-free-only": [APPLIER, "--check-free-only"],
    "health": [APPLIER, "--health"],
    "catalog": [str(ASSETS / "model_catalog.py")],
}
ACTION_TIMEOUT = 240
NO_ANSWER = EX_TEMPFAIL  # was 3: the unit or the gateway gave no answer, a retry can work


def stamp(moment=None):
    return (moment or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def last_json(text):
    """The last stdout line that parses as JSON: the program's report."""
    for line in reversed((text or "").strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def serve(action, reports=REPORTS, runner=subprocess.run):
    """Run one action and write its report; return the action's exit code."""
    started = stamp()
    try:
        proc = runner([sys.executable, *ACTIONS[action]], capture_output=True, text=True,
                      timeout=ACTION_TIMEOUT, cwd=str(ASSETS.parent),
                      stdin=subprocess.DEVNULL)
        code, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        code, out, err = NO_ANSWER, "", f"{action} did not finish within {ACTION_TIMEOUT}s"
    report = {"action": action, "exit": code, "started": started, "finished": stamp(),
              "report": last_json(out),
              "stderr": [line[:300] for line in (err or "").strip().splitlines()[-3:]]}
    reports = Path(reports)
    reports.mkdir(parents=True, exist_ok=True)
    target = reports / f"{action}.json"
    partial = target.with_suffix(".json.tmp")
    partial.write_text(json.dumps(report, sort_keys=True) + "\n")
    partial.replace(target)
    return code


PEER = SshPeerAdapter(connect_timeout=10)


def start_unit(action, timeout):
    """Start the oneshot on the host and wait for it; its exit (124 out of
    time, 255 or 127 no host); never raises. The same host path as
    steps/_common.host(): marble/ssh_config, Host host."""
    return PEER.run("host", f"systemctl --user start {UNIT.format(action)}", timeout=timeout).rc


def request(action, timeout=ACTION_TIMEOUT + 30, reports=REPORTS, start=start_unit):
    """(exit, report, stderr) of one action run in the admin unit.

    A report older than this call is not an answer: the unit failed to start or
    to write, so the exit is NO_ANSWER and the caller retries later.
    """
    asked = stamp()
    time.sleep(0.01)  # a report from this run is strictly newer than `asked`
    started = start(action, timeout)
    try:
        report = json.loads((Path(reports) / f"{action}.json").read_text())
    except (OSError, ValueError):
        report = None
    if not isinstance(report, dict) or str(report.get("started") or "") < asked:
        return NO_ANSWER, None, [f"{UNIT.format(action)} gave no answer (start exit {started})"]
    return report.get("exit"), report.get("report"), report.get("stderr") or []


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "serve" and argv[1] in ACTIONS:
        return serve(argv[1])
    if len(argv) == 1 and argv[0] in ACTIONS:
        code, report, err = request(argv[0])
        print(json.dumps(report, sort_keys=True))
        for line in err:
            print(f"omniroute-admin: {line}", file=sys.stderr)
        return code if isinstance(code, int) else NO_ANSWER
    print(__doc__.strip(), file=sys.stderr)
    return EX_CONFIG


if __name__ == "__main__":
    sys.exit(main())
