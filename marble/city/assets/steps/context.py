#!/usr/bin/env python3
"""Gather what the classify step decides from (spec: Forgejo issue #27,
"Change classes and guards" and "Deploying a change"; built in issue #33).

- Claims: another agent's work on the host, which the pass leaves alone. That
  is every file with uncommitted changes in the live checkout
  (~/openclaw-config), every file in commits it has that main hasn't, and
  every installed quadlet unit that differs from the bundle (./quadlet-drift.py).
  A path git ignores is build output, not another agent's claim (Forgejo #249:
  pass ma-mhcc left a `__pycache__/*.pyc` alone as a claim of an agent nobody ran).
- Failed units (`systemctl --user list-units --failed`) and unhealthy
  containers.
- The open log-pattern issues.
- Whether the backup-first and rehearsal guards can run. Zerobyte backups are
  asynchronous and outlive a step's deadline, so an offline task receipt is not
  a guard: the flag stays false until a verified backup and rehearsal exist.
- The unit map: every unit the stack runs, and the facts about it a plan may not
  guess (its Quadlet section, image, AutoUpdate setting, the host files and
  environment files it reads, its HealthCmd, its Type and whether a timer runs
  it). classify may name only the units and files in this map (ticket
  home-manager-832c.5.7: pass ma-piu11 named calendar units that do not exist).

Writes context.json and units.json in the pass directory.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))
from _common import PASS_DIR, REPO, HTTPError, URLError, claims, done, forgejo_all, host  # noqa: E402
import tombstones  # noqa: E402
import playbooks  # noqa: E402
from marble_core.adapters import commission_probe  # noqa: E402
import deploy  # noqa: E402

from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
GATHER = r"""
set -eu -o pipefail
cd {checkout} || exit 3
echo '== status'; git status --porcelain=v1 --untracked-files=all --ignored=matching
echo '== ahead'; for _i in 1 2 3; do git fetch -q origin && break; [ "$_i" -eq 3 ] && exit 128; sleep $(( _i * 3 )); done; git diff --name-only origin/main...HEAD
echo '== drift'
if drift=$(./quadlet-drift.py </dev/null); then
  [ "$drift" = "no drift" ] || { echo "unexpected drift output" >&2; exit 1; }
else
  status=$?
  [ "$status" -eq 1 ] || { echo "drift check failed: $status" >&2; exit 1; }
  expected=$(printf '%s\n' "$drift" | tail -n 1)
  [[ $expected =~ ^[0-9]+\ unit\(s\)\ differ$ ]] || { echo "incomplete drift output" >&2; exit 1; }
  count=$(printf '%s\n' "$drift" | awk '/^(DRIFT|MISSING|EXTRA)[[:space:]]/ {n++} END {print n+0}')
  [ "$count" = "${expected%% *}" ] || { echo "incomplete drift list" >&2; exit 1; }
  printf '%s\n' "$drift" | awk '/^(DRIFT|MISSING|EXTRA)[[:space:]]/ {print $1, $2}'
fi
# Podman's transient health-check units (<container id>-<hex>.service) fail while a
# container starts; the container's health status is what counts.
echo '== failed'; systemctl --user list-units --failed --plain --no-legend | \
  awk '$1 !~ /^[0-9a-f]{64}-[0-9a-f]+[.](service|timer)$/ {print $1}'
echo '== unhealthy'; podman ps --filter health=unhealthy --format '{{.Names}}' </dev/null
echo '== end'
"""


def sections(text):
    out, name = {}, None
    for line in text.splitlines():
        m = re.fullmatch(r"== (\w+)", line.strip())
        if m:
            name = m.group(1)
            out[name] = []
        elif name and line.strip():
            out[name].append(line.rstrip())
    return out


def write_unit_map(units: dict | None = None) -> int:
    """Write units.json, the only names classify may use, and return its size.

    The map comes from the same parser the deploy restarts with, so a name in it
    is a name a deploy can act on. An empty map would forbid every name, so an
    empty checkout fails the step instead of writing one.
    """
    if units is None:
        units = deploy.unit_map()
    if not units:
        done("fail", f"The unit map is empty: {deploy.WORKTREE} holds no Quadlet bundle "
                     "and no systemd user unit")
    PASS_DIR.mkdir(parents=True, exist_ok=True)
    (PASS_DIR / "units.json").write_text(json.dumps(units, indent=2, sort_keys=True) + "\n")
    return len(units)


def main():
    proc = host(GATHER.replace("{checkout}", STATE_REPO.host_checkout), timeout=120)
    text = proc.stdout.decode(errors="replace")
    got = sections(text)
    if proc.returncode != 0 or not {"status", "ahead", "drift", "failed", "unhealthy", "end"} <= got.keys():
        done("fail", f"Cannot read the host's state (exit {proc.returncode}): "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    claimed_files = claims(got["status"], got["ahead"])
    drifted = sorted({line.split()[1] for line in got["drift"] if len(line.split()) > 1
                      and line.split()[0] in ("DRIFT", "MISSING", "EXTRA")})
    try:
        issues = [{"number": i["number"], "title": i["title"]}
                  for i in forgejo_all(f"/repos/{REPO}/issues?state=open&type=issues&labels=log-pattern")]
    except (HTTPError, URLError, OSError) as e:
        done("fail", f"Cannot list the open log-pattern issues: {e}")
    active_tombs = tombstones.active_tombstones()
    adoption_gaps = []
    fleet_at = None
    fleet_map_path = Path("/srv/marble/fleet-map.json")
    if fleet_map_path.is_file():
        try:
            fleet = json.loads(fleet_map_path.read_text())
            fleet_at = fleet.get("generated_at")
            adoption_gaps = fleet.get("adoption_gaps") or []
        except (OSError, ValueError, AttributeError):
            adoption_gaps = []
    free_tier_candidates = []
    ftc_path = Path("/srv/marble/state/free-tier-candidates.json")
    if ftc_path.is_file():
        try:
            free_tier_candidates = [
                {"title": c.get("title", ""), "urls": c.get("urls") or []}
                for c in (json.loads(ftc_path.read_text()).get("candidates") or [])[:10]
            ]
        except (OSError, ValueError):
            free_tier_candidates = []
    unadmitted_models = []
    rank_path = Path("/srv/marble/state/models/model-ranking.json")
    if rank_path.is_file():
        try:
            unadmitted_models = [
                m.get("ref") for m in (json.loads(rank_path.read_text()).get("not_admitted") or [])
                if isinstance(m, dict) and m.get("ref")
            ]
        except (OSError, ValueError):
            unadmitted_models = []
    context = {
        "claims": {"files": claimed_files, "units": drifted},
        "failed_units": got["failed"],
        "unhealthy_containers": got["unhealthy"],
        "open_pattern_issues": sorted(issues, key=lambda i: i["number"]),
        "tombstones": active_tombs,
        "adoption_gaps": adoption_gaps, "fleet_at": fleet_at,
        "free_tier_candidates": free_tier_candidates,
        "unadmitted_models": unadmitted_models,
        "backup_guard": False,
    }
    units = deploy.unit_map()
    unit_count = write_unit_map(units)
    context["playbook_candidates"] = playbooks.candidates(context, units)
    context["consumer_observations"] = (commission_probe.observations()
                                        if "socat-proxy.service" in units else {})
    (PASS_DIR / "context.json").write_text(json.dumps(context, indent=1) + "\n")
    summary = [
        f"Claims: {len(claimed_files)} files"
        + (f" ({', '.join(claimed_files[:12])}{', …' if len(claimed_files) > 12 else ''})" if claimed_files else "")
        + f" and {len(drifted)} drifted units" + (f" ({', '.join(drifted)})" if drifted else "") + ".",
        f"Failed units: {', '.join(got['failed']) or 'none'}. Unhealthy containers: "
        f"{', '.join(got['unhealthy']) or 'none'}.",
        f"{len(issues)} open log-pattern issues. Backup-first and rehearsal guards: "
        "unavailable; an asynchronous Zerobyte receipt is not run proof.",
        f"Unit map: {unit_count} units in units.json, the only names a plan may use.",
    ]
    done("pass", "\n".join(summary), {"marble.claimed_files": len(claimed_files),
                                       "marble.drifted_units": len(drifted),
                                       "marble.units": unit_count})


if __name__ == "__main__":
    main()
