#!/usr/bin/env python3
"""Gather what the classify step decides from (spec: Forgejo issue #27,
"Change classes and guards" and "Deploying a change"; built in issue #33).

- Claims: another agent's work on the host, which the pass leaves alone. That
  is every file with uncommitted changes in the live checkout
  (~/openclaw-config), every file in commits it has that main hasn't, and
  every installed quadlet unit that differs from the bundle (./quadlet-drift.py).
- Failed units (`systemctl --user list-units --failed`) and unhealthy
  containers.
- The open log-pattern issues.
- Whether the backup-first guard can run: it needs the Zerobyte API key.

Writes context.json in the pass directory.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, REPO, HTTPError, URLError, done, forgejo_all, host  # noqa: E402

GATHER = r"""
cd ~/openclaw-config || exit 3
echo '== status'; git status --porcelain=v1 --untracked-files=all
echo '== ahead'; git fetch -q origin 2>/dev/null; git diff --name-only origin/main...HEAD 2>/dev/null
echo '== drift'; ./quadlet-drift.py </dev/null 2>&1 | grep -E '^DRIFT|^MISSING|^EXTRA|no drift' | head -50
# Podman's transient health-check units (<container id>-<hex>.service) fail while a
# container starts; the container's health status is what counts.
echo '== failed'; systemctl --user list-units --failed --plain --no-legend 2>/dev/null | awk '{print $1}' \
  | grep -Ev '^[0-9a-f]{64}-[0-9a-f]+[.](service|timer)$'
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


def main():
    proc = host(GATHER, timeout=120)
    text = proc.stdout.decode(errors="replace")
    got = sections(text)
    if proc.returncode != 0 or "end" not in got:
        done("fail", f"Could not read the host's state (exit {proc.returncode}): "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    claimed_files = sorted({line[3:].split(" -> ")[-1].strip('"') for line in got["status"]}
                           | set(got["ahead"]))
    drifted = sorted({line.split()[1] for line in got["drift"] if len(line.split()) > 1
                      and line.split()[0] in ("DRIFT", "MISSING", "EXTRA")})
    try:
        issues = [{"number": i["number"], "title": i["title"]}
                  for i in forgejo_all(f"/repos/{REPO}/issues?state=open&type=issues&labels=log-pattern")]
    except (HTTPError, URLError, OSError) as e:
        done("fail", f"Could not list the open log-pattern issues: {e}")
    context = {
        "claims": {"files": claimed_files, "units": drifted},
        "failed_units": got["failed"],
        "unhealthy_containers": got["unhealthy"],
        "open_pattern_issues": sorted(issues, key=lambda i: i["number"]),
        "backup_guard": os.path.exists("/run/secrets/factory_zerobyte_api_key"),
    }
    PASS_DIR.mkdir(parents=True, exist_ok=True)
    (PASS_DIR / "context.json").write_text(json.dumps(context, indent=1) + "\n")
    summary = [
        f"Claims: {len(claimed_files)} files"
        + (f" ({', '.join(claimed_files[:12])}{', …' if len(claimed_files) > 12 else ''})" if claimed_files else "")
        + f" and {len(drifted)} drifted units" + (f" ({', '.join(drifted)})" if drifted else "") + ".",
        f"Failed units: {', '.join(got['failed']) or 'none'}. Unhealthy containers: "
        f"{', '.join(got['unhealthy']) or 'none'}.",
        f"{len(issues)} open log-pattern issues. Backup-first guard: "
        + ("available." if context["backup_guard"] else "unavailable (no Zerobyte API key)."),
    ]
    done("pass", "\n".join(summary), {"marble.claimed_files": len(claimed_files),
                                       "marble.drifted_units": len(drifted)})


if __name__ == "__main__":
    main()
