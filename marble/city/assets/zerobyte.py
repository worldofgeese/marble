#!/usr/bin/env python3
"""Run a Zerobyte backup job on demand and read its snapshot back (spec:
Forgejo issue #27, "Backups"; built in issue #32). The backup-first guard
runs `zerobyte.py run <job>` before a migration or a deletion, and the
change goes ahead only when it exits 0.

    zerobyte.py run <job>     start the job, wait for it, check its newest snapshot
    zerobyte.py check <job>   check the job's newest snapshot

<job> is the job's short id (Zerobyte's UI shows it in the job's URL). A
snapshot passes the check when Zerobyte can dump it as a readable tar with
at least one file in it.

It calls Zerobyte's API on openclaw_default (http://zerobyte:4096) with the
API key in /run/secrets/factory_zerobyte_api_key. Only a signed-in user can
make that key, so without it this exits 3 and the guard refuses the change.
Exit codes: 0 done, 1 the job failed or its snapshot doesn't read back,
2 usage, 3 no key.
"""
import json
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "http://zerobyte:4096/api/v1"
KEY = Path("/run/secrets/factory_zerobyte_api_key")
RUN_TIMEOUT = 3600


def call(method, path, key, stream=False):
    req = urllib.request.Request(API + path, method=method,
                                 headers={"x-api-key": key, "Accept": "application/json"})
    res = urllib.request.urlopen(req, timeout=60)
    if stream:
        return res
    with res:
        raw = res.read()
        return json.loads(raw) if raw else None


def check(job, key):
    schedule = call("GET", f"/backups/{job}", key)
    repo = schedule["repository"]["shortId"]
    snapshots = call("GET", f"/repositories/{repo}/snapshots?backupId={job}", key) or []
    if not snapshots:
        print(f"zerobyte: job {job} has no snapshot", file=sys.stderr)
        return 1
    newest = max(snapshots, key=lambda s: s["time"])
    files = 0
    with call("GET", f"/repositories/{repo}/snapshots/{newest['short_id']}/dump?kind=dir", key,
              stream=True) as res, tarfile.open(fileobj=res, mode="r|*") as tar:
        for member in tar:
            if member.isfile():
                files += 1
                tar.extractfile(member).read()
    if not files:
        print(f"zerobyte: snapshot {newest['short_id']} of job {job} holds no file", file=sys.stderr)
        return 1
    print(f"zerobyte: snapshot {newest['short_id']} of job {job} reads back ({files} files)")
    return 0


def run(job, key):
    before = call("GET", f"/backups/{job}", key).get("lastBackupAt")
    call("POST", f"/backups/{job}/run", key)
    deadline = time.monotonic() + RUN_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(10)
        schedule = call("GET", f"/backups/{job}", key)
        status = schedule.get("lastBackupStatus")
        if schedule.get("lastBackupAt") != before and status not in (None, "in_progress"):
            if status not in ("success", "warning"):
                print(f"zerobyte: job {job} ended {status}: {schedule.get('lastBackupError')}",
                      file=sys.stderr)
                return 1
            return check(job, key)
    print(f"zerobyte: job {job} did not finish within {RUN_TIMEOUT}s", file=sys.stderr)
    return 1


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("run", "check"):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if not KEY.exists():
        print(f"zerobyte: no API key in {KEY}. Only a signed-in user can make one", file=sys.stderr)
        return 3
    key = KEY.read_text().strip()
    try:
        return (run if sys.argv[1] == "run" else check)(sys.argv[2], key)
    except (urllib.error.URLError, OSError, KeyError, ValueError, tarfile.TarError) as e:
        print(f"zerobyte: {sys.argv[1]} {sys.argv[2]} failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
