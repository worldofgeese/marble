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
- Whether the backup-first and rehearsal guards can run.
- PostgreSQL backup status for Readeck PG19 and Miniflux.

Writes context.json in the pass directory.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, REPO, HTTPError, URLError, done, forgejo_all, host  # noqa: E402

GATHER = r"""
set -eu -o pipefail
cd ~/openclaw-config || exit 3
echo '== status'; git status --porcelain=v1 --untracked-files=all
echo '== ahead'; git fetch -q origin; git diff --name-only origin/main...HEAD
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

GATHER_BACKUP = r"""
set -eu -o pipefail
SECRETS_FILE="/var/home/worldofgeese/.local/share/containers/storage/secrets/filedriver/secretsdata.json"
KEY_ID="02c1985a9775ff0f77bdc708b"
API="http://localhost:4096/api/v1"

if [ ! -f "$SECRETS_FILE" ]; then
  echo "readeck:error (secrets file not found)"
  echo "miniflux:error (secrets file not found)"
  exit 0
fi

KEY=$(python3 -c "
import json, base64, sys
try:
  data = json.load(open('$SECRETS_FILE'))
  encoded = data.get('$KEY_ID')
  if encoded:
    print(base64.b64decode(encoded).decode())
except Exception:
  pass
")

if [ -z "$KEY" ]; then
  echo "readeck:error (no API key)"
  echo "miniflux:error (no API key)"
  exit 0
fi

JOBS=$(curl -s -H "x-api-key: $KEY" "$API/backups" 2>/dev/null)
if [ -z "$JOBS" ] || [ "$JOBS" = "null" ]; then
  echo "readeck:error (API request failed)"
  echo "miniflux:error (API request failed)"
  exit 0
fi

python3 -c "
import json, sys
jobs = json.load(sys.stdin)
readeck_status = 'missing'
miniflux_status = 'missing'

for job in jobs:
    volume = job.get('volume', {})
    vol_name = volume.get('name', '')
    vol_path = volume.get('config', {}).get('path', '')
    enabled = job.get('enabled', False)
    cron = job.get('cronExpression', '')
    repo = job.get('repository', {})
    repo_type = repo.get('type', '')

    is_recurring = enabled and bool(cron)
    is_off_host = repo_type == 'sftp'

    if 'readeck' in vol_name.lower() and 'db' in vol_name.lower():
        if 'pg19' in vol_path or 'pg19' in vol_name:
            if is_recurring and is_off_host:
                readeck_status = 'unverified (restore verification not tied to this job)'
            else:
                readeck_status = 'missing (no recurring off-host job for PG19)'
        elif 'pg18' in vol_path or 'pg18' in vol_name:
            readeck_status = 'unverified (job targets retired PG18 volume)'
        elif 'logical' in vol_name.lower() or 'snapshot' in vol_name.lower():
            if job.get('shortId') == 'ukQrVv-m':
                readeck_status = 'unverified (one-shot proof job, not recurring)'

    if 'miniflux' in vol_name.lower():
        if is_recurring and is_off_host:
            miniflux_status = 'unverified (restore verification not tied to this job)'
        else:
            miniflux_status = 'missing (no recurring off-host job)'

if readeck_status == 'missing':
    readeck_status = 'missing (no job targets Readeck PG19 volume)'
if miniflux_status == 'missing':
    miniflux_status = 'missing (no scheduled job for Miniflux)'

print(f'readeck:{readeck_status}')
print(f'miniflux:{miniflux_status}')
" <<< "$JOBS"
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


def parse_backup_output(text):
    result = {"readeck": "error (no output)", "miniflux": "error (no output)"}
    for line in text.splitlines():
        if line.startswith("readeck:"):
            result["readeck"] = line[8:]
        elif line.startswith("miniflux:"):
            result["miniflux"] = line[9:]
    return result


def main():
    proc = host(GATHER, timeout=120)
    text = proc.stdout.decode(errors="replace")
    got = sections(text)
    if proc.returncode != 0 or not {"status", "ahead", "drift", "failed", "unhealthy", "end"} <= got.keys():
        done("fail", f"Cannot read the host's state (exit {proc.returncode}): "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    claimed_files = sorted({line[3:].split(" -> ")[-1].strip('"') for line in got["status"]}
                           | set(got["ahead"]))
    drifted = sorted({line.split()[1] for line in got["drift"] if len(line.split()) > 1
                      and line.split()[0] in ("DRIFT", "MISSING", "EXTRA")})
    try:
        issues = [{"number": i["number"], "title": i["title"]}
                  for i in forgejo_all(f"/repos/{REPO}/issues?state=open&type=issues&labels=log-pattern")]
    except (HTTPError, URLError, OSError) as e:
        done("fail", f"Cannot list the open log-pattern issues: {e}")

    backup_proc = host(GATHER_BACKUP, timeout=60)
    backup_text = backup_proc.stdout.decode(errors="replace")
    pg_backup = parse_backup_output(backup_text)

    context = {
        "claims": {"files": claimed_files, "units": drifted},
        "failed_units": got["failed"],
        "unhealthy_containers": got["unhealthy"],
        "open_pattern_issues": sorted(issues, key=lambda i: i["number"]),
        "backup_guard": False,
        "postgres_backup": pg_backup,
    }
    PASS_DIR.mkdir(parents=True, exist_ok=True)
    (PASS_DIR / "context.json").write_text(json.dumps(context, indent=1) + "\n")
    summary = [
        f"Claims: {len(claimed_files)} files"
        + (f" ({', '.join(claimed_files[:12])}{', …' if len(claimed_files) > 12 else ''})" if claimed_files else "")
        + f" and {len(drifted)} drifted units" + (f" ({', '.join(drifted)})" if drifted else "") + ".",
        f"Failed units: {', '.join(got['failed']) or 'none'}. Unhealthy containers: "
        f"{', '.join(got['unhealthy']) or 'none'}.",
        f"{len(issues)} open log-pattern issues. Backup-first and rehearsal guards: "
        "unavailable (not implemented).",
        f"Readeck PG19 backup: {pg_backup['readeck']}.",
        f"Miniflux backup: {pg_backup['miniflux']}.",
    ]
    done("pass", "\n".join(summary), {"marble.claimed_files": len(claimed_files),
                                       "marble.drifted_units": len(drifted)})


if __name__ == "__main__":
    main()