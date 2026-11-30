#!/usr/bin/env python3
"""Zerobyte submission and offline-first receipt verification (issue #27 backups).

A Zerobyte run is asynchronous. It cannot be used as a migration/deletion
guard from a Formula step: run-step.py stops a step after STEP_TIMEOUT=270s,
while a backup can take much longer. This helper never waits for a backup and
never treats a POST response, lastBackupAt, or a warning snapshot as proof.

    zerobyte.py submit <job>          acknowledge a task ID and exit pending (4)
    zerobyte.py verify <job> <taskId> verify the exact task-linked receipt

verify accepts only a terminal successful task for the requested job, an exit
code of zero, the fresh snapshot that task names, its published artifact
manifest, and byte-exact read-backs of every artifact.  The artifact set covers
every live database: PostgreSQL logical dumps (readeck, miniflux, tracearr,
joshu) and Redis RDB snapshots (blot-redis, tracearr-redis).  It is still only
an offline receipt: no step calls it a backup-first guard, and a restore is not
proven.  Migrations and deletions stay blocked in assets/steps/plan.py.

It calls Zerobyte's API on openclaw_default (http://zerobyte:4096) with the API
key in /run/secrets/factory_zerobyte_api_key. Only a signed-in user can make
that key, so without it this exits 3.
Exit codes: 0 receipt verified, 1 rejected/unknown receipt, 2 usage,
3 no key, 4 submitted but pending (not a backup proof).
"""
import hashlib
import json
import re
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "http://zerobyte:4096/api/v1"
KEY = Path("/run/secrets/factory_zerobyte_api_key")
SUBMIT_TIMEOUT = 30  # short admission call; never a 3600s synchronous step
READ_TIMEOUT = 60
PENDING_EXIT = 4
RECEIPT_FORMAT = 1

SUCCESS_TASKS = {"succeeded", "success"}
SUCCESS_JOBS = {"success"}
DATABASES = ("readeck", "miniflux", "tracearr", "joshu",
             "blot-redis", "tracearr-redis")
REDIS_DATABASES = frozenset({"blot-redis", "tracearr-redis"})
PG_ARTIFACT_SUFFIXES = (".dump", ".globals.sql", ".globals.restore.sql",
                        ".catalog.json", ".bundle")
REDIS_ARTIFACT_SUFFIXES = (".rdb", ".info.json")
REQUIRED_ARTIFACTS = {"manifest.json", "catalog.sql"} | {
    f"{name}{suffix}" for name in DATABASES
    for suffix in (REDIS_ARTIFACT_SUFFIXES if name in REDIS_DATABASES
                   else PG_ARTIFACT_SUFFIXES)
}
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
SNAPSHOT_RE = re.compile(r"[0-9a-f]{8,64}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


class ReceiptError(ValueError):
    """The state fetched from Zerobyte is not a verified backup receipt."""


def call(method, path, key, stream=False, timeout=READ_TIMEOUT):
    req = urllib.request.Request(API + path, method=method,
                                 headers={"x-api-key": key, "Accept": "application/json"})
    res = urllib.request.urlopen(req, timeout=timeout)
    if stream:
        return res
    with res:
        raw = res.read()
        return json.loads(raw) if raw else None


def _text(value, label):
    if not isinstance(value, str) or not ID_RE.fullmatch(value.strip()):
        raise ReceiptError(f"{label} is missing or invalid")
    return value.strip()


def _int(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReceiptError(f"{label} is missing or invalid")
    return value


def _field(*sources):
    """Read one field from nested API objects; conflicting copies fail closed."""
    name = sources[-1]
    values = [source[name] for source in sources[:-1]
              if isinstance(source, dict) and name in source]
    if not values:
        return None
    if any(value != values[0] for value in values[1:]):
        raise ReceiptError(f"conflicting {name} in the task")
    return values[0]


def _job_identity(job):
    if not isinstance(job, dict):
        raise ReceiptError("job metadata is not an object")
    return (_text(job.get("shortId"), "job shortId"), _int(job.get("id"), "job id"),
            _text((job.get("repository") or {}).get("shortId"), "repository shortId"),
            job.get("lastBackupStatus"), _int(job.get("lastBackupAt"), "lastBackupAt"))


def _manifest(task, inner):
    raw = _field(inner, task, "manifest")
    if isinstance(raw, dict):
        entries = raw.items()
    elif isinstance(raw, list):
        entries = [(item.get("path"), item.get("sha256"))
                   for item in raw if isinstance(item, dict)]
    else:
        raise ReceiptError("the task has no artifact manifest")
    manifest = {}
    for path, digest in entries:
        if not isinstance(path, str) or path != Path(path).name or not path:
            raise ReceiptError(f"artifact path {path!r} is not a plain file name")
        if not isinstance(digest, str) or not SHA_RE.fullmatch(digest):
            raise ReceiptError(f"artifact {path} has no SHA-256 checksum")
        if path in manifest:
            raise ReceiptError(f"artifact {path} is listed twice")
        manifest[path] = digest
    if not REQUIRED_ARTIFACTS <= set(manifest):
        missing = ", ".join(sorted(REQUIRED_ARTIFACTS - set(manifest)))
        raise ReceiptError(f"the manifest lacks required artifacts: {missing}")
    return manifest


def _history(history, task_id):
    if not isinstance(history, list) or not history:
        raise ReceiptError("task history is missing; taskId is not proven unique")
    found = 0
    for item in history:
        if not isinstance(item, dict):
            raise ReceiptError("task history holds an invalid entry")
        other = item.get("id") if "id" in item else item.get("taskId")
        if _text(other, "history taskId") == task_id:
            found += 1
    if found != 1:
        raise ReceiptError(f"taskId {task_id!r} is missing or duplicated")


def verify_receipt(job_name, job, task, task_id, snapshots, files, *, history=None,
                   not_before=0, after=None, repository=None):
    """Verify already-fetched API state. Return a receipt or raise ReceiptError.

    No API calls, no timers, no restores: this is the strict offline contract
    the async guard will need before it could ever be enabled.
    """
    job_name = _text(job_name, "job")
    task_id = _text(task_id, "taskId")
    if not isinstance(task, dict):
        raise ReceiptError("task metadata is not an object")
    task_id_field = _field(task, "id")
    if task_id_field is None:
        task_id_field = _field(task, "taskId")
    if task_id_field != task_id or ("taskId" in task and task["taskId"] != task_id):
        raise ReceiptError("the task endpoint returned another taskId")
    _history(history, task_id)

    job_id, job_number, repo_id, job_status, completed = _job_identity(job)
    if job_id != job_name:
        raise ReceiptError("the job endpoint returned another job")
    if job_status not in SUCCESS_JOBS:
        raise ReceiptError(f"job status {job_status!r} is not a clean success")
    if repository is not None and _text(repository, "repository") != repo_id:
        raise ReceiptError("the job points at another repository")
    not_before = _int(not_before, "not_before")

    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    inner = result.get("result") if isinstance(result.get("result"), dict) else {}
    schedule = task.get("input") if isinstance(task.get("input"), dict) else {}
    if task.get("kind") != "backup" or schedule.get("kind") != "backup":
        raise ReceiptError("the task is not a scheduled backup for this job")
    status = task.get("status")
    if status not in SUCCESS_TASKS:
        raise ReceiptError(f"task status {status!r} is not a successful terminal status")
    if _field(schedule, task, "scheduleId") != job_number:
        raise ReceiptError("the task belongs to another job id")
    if _field(schedule, task, "scheduleShortId") != job_id:
        raise ReceiptError("the task belongs to another job short id")
    exit_code = _field(result, task, "exitCode")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != 0:
        raise ReceiptError("the task did not exit zero")
    if _field(result, task, "warningDetails") is not None or task.get("warning"):
        raise ReceiptError("the task completed with warnings")

    snapshot_id = _field(inner, result, task, "snapshot_id")
    if snapshot_id is None:
        snapshot_id = _field(inner, result, task, "snapshotId")
    if not isinstance(snapshot_id, str) or not SNAPSHOT_RE.fullmatch(snapshot_id):
        raise ReceiptError("the task has no usable snapshot id")
    started = _int(task.get("startedAt"), "startedAt")
    finished = _int(task.get("finishedAt"), "finishedAt")
    if started < not_before or finished < started:
        raise ReceiptError("the task is stale or has no valid time range")
    if not isinstance(snapshots, list):
        raise ReceiptError("the snapshot list is invalid")
    matches = [s for s in snapshots if isinstance(s, dict)
               and isinstance(s.get("short_id"), str)
               and SNAPSHOT_RE.fullmatch(s["short_id"])
               and (snapshot_id.startswith(s["short_id"])
                    or s["short_id"].startswith(snapshot_id))]
    if len(matches) != 1:
        raise ReceiptError("the task snapshot is missing or ambiguous")
    when = _int(matches[0].get("time"), "snapshot time")
    if completed != when or not started <= when <= finished:
        raise ReceiptError("the task snapshot is not the job's fresh snapshot")
    if completed < not_before or any(_int(s.get("time", 0), "snapshot time") > when
                                     for s in snapshots if isinstance(s, dict)):
        raise ReceiptError("a newer snapshot exists; this receipt is stale")
    tags = matches[0].get("tags")
    if tags is not None and (not isinstance(tags, list) or job_id not in tags):
        raise ReceiptError("the fresh snapshot is not tagged for this job")

    manifest = _manifest(task, inner)
    if not isinstance(files, dict) or set(files) != set(manifest):
        raise ReceiptError("the read-back does not match the manifest file set")
    artifacts = {}
    for name, expected in sorted(manifest.items()):
        data = files[name]
        if not isinstance(data, bytes) or len(data) > MAX_ARTIFACT_BYTES:
            raise ReceiptError(f"artifact {name} is not a bounded byte read-back")
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected:
            raise ReceiptError(f"artifact {name} failed its SHA-256 read-back")
        artifacts[name] = digest
    if after is not None and _job_identity(after) != _job_identity(job):
        raise ReceiptError("the job changed during the read-back")

    return {"format": RECEIPT_FORMAT, "job": job_id, "job_id": job_number,
            "repository": repo_id, "taskId": task_id, "status": status,
            "exitCode": exit_code, "snapshot": snapshot_id,
            "artifacts": artifacts}


def submit(job, key):
    """POST once, keep the acknowledged task ID, and return pending.

    A lost or malformed response is never retried: that would risk a second
    non-idempotent backup for the same resource.
    """
    reply = call("POST", f"/backups/{job}/run", key, timeout=SUBMIT_TIMEOUT)
    if not isinstance(reply, dict):
        raise ReceiptError("the run response has no taskId")
    return _text(reply.get("taskId"), "taskId")


def fetch_task(task_id, key):
    """Read the exact acknowledged task, never the job's newest snapshot."""
    task_id = _text(task_id, "taskId")
    return call("GET", "/tasks/" + urllib.parse.quote(task_id, safe=""), key)


def read_snapshot(key, repo, snapshot_id):
    """Read the task-linked snapshot's regular files into memory, bounded."""
    if not SNAPSHOT_RE.fullmatch(snapshot_id):
        raise ReceiptError("snapshot id is invalid")
    path = (f"/repositories/{urllib.parse.quote(repo, safe='')}/snapshots/"
            f"{snapshot_id}/dump?kind=dir")
    files = {}
    with call("GET", path, key, stream=True) as response, \
            tarfile.open(fileobj=response, mode="r|*") as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise ReceiptError("the snapshot holds a special file")
            source = tar.extractfile(member)
            data = source.read(MAX_ARTIFACT_BYTES + 1) if source else b""
            if len(data) > MAX_ARTIFACT_BYTES:
                raise ReceiptError(f"artifact {member.name} exceeds the read-back limit")
            files[member.name] = data
    return files


def verify_command(job, key, task_id):
    """Fetch the task-linked state and verify it. Used only by an operator."""
    before = call("GET", f"/backups/{job}", key)
    job_id, _, repo_id, _, _ = _job_identity(before)
    if job_id != job:
        raise ReceiptError("the job endpoint returned another job")
    task = fetch_task(task_id, key)
    snapshots = call("GET", f"/repositories/{repo_id}/snapshots?backupId={job}", key)
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    inner = result.get("result") if isinstance(result.get("result"), dict) else {}
    snapshot_id = _field(inner, result, task, "snapshot_id")
    if snapshot_id is None:
        snapshot_id = _field(inner, result, task, "snapshotId")
    files = read_snapshot(key, repo_id, snapshot_id)
    after = call("GET", f"/backups/{job}", key)
    return verify_receipt(job, before, task, task_id, snapshots, files,
                          history=before.get("tasks") if isinstance(before, dict) else None,
                          after=after, repository=repo_id)


def main():
    args = sys.argv[1:]
    if (len(args) == 2 and args[0] == "submit") or \
            (len(args) == 3 and args[0] == "verify"):
        job = args[1]
    else:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if not KEY.exists():
        print(f"zerobyte: no API key in {KEY}. Only a signed-in user can make one", file=sys.stderr)
        return 3
    key = KEY.read_text().strip()
    try:
        if args[0] == "submit":
            task_id = submit(job, key)
            print(json.dumps({"job": job, "taskId": task_id, "state": "pending"}))
            return PENDING_EXIT
        print(json.dumps(verify_command(job, key, args[2]), sort_keys=True))
        return 0
    except (ReceiptError, urllib.error.URLError, OSError, ValueError, tarfile.TarError) as e:
        print(f"zerobyte: {args[0]} {job} failed: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
