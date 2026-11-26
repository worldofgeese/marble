#!/usr/bin/env python3
"""Verify the stack after a pass's changes (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #33).

Reads the failed units and unhealthy containers on the host again and compares
them with the context step's reading from before the changes. A unit or a
container that is failed or unhealthy fails this step, including problems
that existed before the pass.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, done, host  # noqa: E402

READ = r"""
set -e -o pipefail
# Podman's transient health-check units (<container id>-<hex>.service) fail while a
# container starts; the container's health status is what counts.
echo '== failed'
systemctl --user list-units --failed --plain --no-legend | \
  awk '$1 !~ /^[0-9a-f]{64}-[0-9a-f]+[.](service|timer)$/ {print $1}'
echo '== unhealthy'; podman ps --filter health=unhealthy --format '{{.Names}}' </dev/null
echo '== end'
"""


def main():
    try:
        before = json.loads((PASS_DIR / "context.json").read_text())
        if not isinstance(before["failed_units"], list) or not isinstance(before["unhealthy_containers"], list):
            raise ValueError("invalid health baseline")
    except (OSError, ValueError, KeyError, TypeError) as e:
        done("fail", f"No context to compare with: {e}")
    proc = host(READ, timeout=90)
    if proc.returncode != 0:
        done("fail", f"Cannot read the host's units: {proc.stderr.decode(errors='replace')[-200:]}")
    now, name, headers = {"failed": [], "unhealthy": []}, None, []
    for line in proc.stdout.decode(errors="replace").splitlines():
        if line.startswith("== "):
            name = line[3:].strip()
            headers.append(name)
        elif name in now and line.strip():
            now[name].append(line.strip())
        elif line.strip():
            done("fail", "Cannot read the host's units: unexpected output.")
    if headers != ["failed", "unhealthy", "end"]:
        done("fail", "Cannot read the host's units: incomplete health output.")
    broke = sorted(set(now["failed"]) - set(before["failed_units"]))
    sick = sorted(set(now["unhealthy"]) - set(before["unhealthy_containers"]))
    summary = (f"Failed units: {', '.join(now['failed']) or 'none'}. Unhealthy containers: "
               f"{', '.join(now['unhealthy']) or 'none'}.")
    if now["failed"] or now["unhealthy"]:
        new = " New during this pass: " + ", ".join(broke + sick) + "." if broke or sick else ""
        done("fail", summary + new,
             {"marble.broke": ", ".join(broke + sick)})
    done("pass", summary + " Nothing broke during this pass.")


if __name__ == "__main__":
    main()
