#!/usr/bin/env python3
"""Verify the stack after a pass's changes (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #33).

Reads the failed units and unhealthy containers on the host again and compares
them with the context step's reading from before the changes. A unit or a
container that broke during the pass fails this step, and so the pass.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, done, host  # noqa: E402

READ = r"""
# Podman's transient health-check units (<container id>-<hex>.service) fail while a
# container starts; the container's health status is what counts.
echo '== failed'; systemctl --user list-units --failed --plain --no-legend 2>/dev/null | awk '{print $1}' \
  | grep -Ev '^[0-9a-f]{64}-[0-9a-f]+[.](service|timer)$'
echo '== unhealthy'; podman ps --filter health=unhealthy --format '{{.Names}}' </dev/null
"""


def main():
    try:
        before = json.loads((PASS_DIR / "context.json").read_text())
    except (OSError, ValueError) as e:
        done("fail", f"No context to compare with: {e}")
    proc = host(READ, timeout=90)
    if proc.returncode != 0:
        done("fail", f"Could not read the host's units: {proc.stderr.decode(errors='replace')[-200:]}")
    now, name = {"failed": [], "unhealthy": []}, None
    for line in proc.stdout.decode(errors="replace").splitlines():
        if line.startswith("== "):
            name = line[3:].strip()
        elif name and line.strip():
            now[name].append(line.strip())
    broke = sorted(set(now["failed"]) - set(before["failed_units"]))
    sick = sorted(set(now["unhealthy"]) - set(before["unhealthy_containers"]))
    summary = (f"Failed units: {', '.join(now['failed']) or 'none'}. Unhealthy containers: "
               f"{', '.join(now['unhealthy']) or 'none'}.")
    if broke or sick:
        done("fail", summary + " New during this pass: " + ", ".join(broke + sick) + ".",
             {"marble.broke": ", ".join(broke + sick)})
    done("pass", summary + " Nothing broke during this pass.")


if __name__ == "__main__":
    main()
