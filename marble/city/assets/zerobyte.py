#!/usr/bin/env python3
"""Zerobyte submission and offline-first receipt verification (issue #27 backups).

A Zerobyte run is asynchronous. It cannot be used as a migration/deletion
guard from a Formula step: run-step.py stops a step after STEP_TIMEOUT=270s,
while a backup can take much longer. This helper never waits for a backup and
never treats a POST response, lastBackupAt, or a warning snapshot as proof.

    zerobyte.py submit <job>          acknowledge a task ID and exit pending (4)
    zerobyte.py verify <job> <taskId> verify the exact task-linked receipt
    zerobyte.py schedules [--file P] [--apply] [--verify]
                                      diff the declarative schedules in
                                      assets/zerobyte-schedules.json against the
                                      live jobs, with --apply write them, and
                                      with --verify read every job back and
                                      report the cron it now has

verify accepts only a terminal successful task for the requested job, an exit
code of zero and the fresh, tagged snapshot that task names.  For a job whose
receipt is "dump-manifest" it also requires the published artifact manifest and
byte-exact read-backs of every artifact; that set covers every live database:
PostgreSQL logical dumps (readeck, miniflux, tracearr, joshu), Redis RDB
snapshots (blot-redis, tracearr-redis) and the SQLite online backup
(vaultwarden).  A "snapshot" job (an app volume) has no manifest, so its
receipt proves the run and a non-empty snapshot, not the bytes inside it.  It is still only
an offline receipt: no step calls it a backup-first guard, and a restore is not
proven.  Migrations and deletions stay blocked in assets/checks/classify.py.

It calls Zerobyte's API on openclaw_default (http://zerobyte:4096) with the API
key in /run/secrets/factory_zerobyte_api_key. Only a signed-in user can make
that key, so without it this exits 3.
Exit codes: 0 receipt verified or schedules reconciled, 1 rejected/unknown
receipt or schedule, 2 usage, 3 no key, 4 submitted but pending (not a backup
proof).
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
SCHEDULES_FILE = Path(__file__).resolve().parent / "zerobyte-schedules.json"
SUBMIT_TIMEOUT = 30  # short admission call; never a 3600s synchronous step
READ_TIMEOUT = 60
PENDING_EXIT = 4
RECEIPT_FORMAT = 1

SUCCESS_TASKS = {"succeeded", "success"}
SUCCESS_JOBS = {"success"}
DATABASES = ("readeck", "miniflux", "tracearr", "joshu",
             "blot-redis", "tracearr-redis", "vaultwarden")
REDIS_DATABASES = frozenset({"blot-redis", "tracearr-redis"})
SQLITE_DATABASES = frozenset({"vaultwarden"})
PG_ARTIFACT_SUFFIXES = (".dump", ".globals.sql", ".globals.restore.sql",
                        ".catalog.json", ".bundle")
REDIS_ARTIFACT_SUFFIXES = (".rdb", ".info.json")
SQLITE_ARTIFACT_SUFFIXES = (".sqlite3", ".info.json")


def _suffixes(name):
    if name in REDIS_DATABASES:
        return REDIS_ARTIFACT_SUFFIXES
    if name in SQLITE_DATABASES:
        return SQLITE_ARTIFACT_SUFFIXES
    return PG_ARTIFACT_SUFFIXES


REQUIRED_ARTIFACTS = {"manifest.json", "catalog.sql"} | {
    f"{name}{suffix}" for name in DATABASES for suffix in _suffixes(name)
}
# What `verify` proves depends on the job (assets/zerobyte-schedules.json,
# `receipt`): a job that copies the logical dump volume publishes a manifest
# and every artifact is read back byte for byte ("dump-manifest"); a job that
# copies an app volume has no manifest, so its receipt is the task, history and
# snapshot checks plus a non-empty snapshot ("snapshot"). A job the file does
# not declare has no contract and never verifies.
RECEIPTS = ("snapshot", "dump-manifest")
DUMP_VOLUME = "Database Logical Backups"
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
SNAPSHOT_RE = re.compile(r"[0-9a-f]{8,64}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


class ReceiptError(ValueError):
    """The state fetched from Zerobyte is not a verified backup receipt."""


def call(method, path, key, stream=False, timeout=READ_TIMEOUT, body=None):
    headers = {"x-api-key": key, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, method=method, headers=headers, data=data)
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


def _manifest(task, inner, files=None):
    """Return (manifest, published_by_snapshot).

    A task may carry the manifest itself. Zerobyte's backup task does not: the
    db-logical-backup job writes manifest.json (`artifacts`: name -> SHA-256)
    into the backed-up directory, so the snapshot publishes its own manifest.
    """
    raw = _field(inner, task, "manifest")
    in_snapshot = False
    if raw is None and isinstance(files, dict) and isinstance(files.get("manifest.json"), bytes):
        try:
            published = json.loads(files["manifest.json"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise ReceiptError("the snapshot manifest.json is not valid JSON") from e
        raw = published.get("artifacts") if isinstance(published, dict) else None
        in_snapshot = True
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
    required = REQUIRED_ARTIFACTS - {"manifest.json"} if in_snapshot else REQUIRED_ARTIFACTS
    if in_snapshot and "manifest.json" in manifest:
        raise ReceiptError("the snapshot manifest lists itself")
    if not required <= set(manifest):
        missing = ", ".join(sorted(required - set(manifest)))
        raise ReceiptError(f"the manifest lacks required artifacts: {missing}")
    return manifest, in_snapshot


def _history(history, task_id, job_id=None):
    """The task must appear exactly once in the job's history, as a success.

    Live entries come from GET /tasks/history (see fetch_history): a target
    naming the backup schedule and an outcome. Entries for another schedule
    are not this job's history and must not be passed in.
    """
    if not isinstance(history, list) or not history:
        raise ReceiptError("task history is missing; taskId is not proven unique")
    found = []
    for item in history:
        if not isinstance(item, dict):
            raise ReceiptError("task history holds an invalid entry")
        other = item.get("id") if "id" in item else item.get("taskId")
        if _text(other, "history taskId") == task_id:
            found.append(item)
    if len(found) != 1:
        raise ReceiptError(f"taskId {task_id!r} is missing or duplicated")
    entry = found[0]
    target = entry.get("target")
    if target is not None and job_id is not None and (
            not isinstance(target, dict) or target.get("kind") != "backupSchedule"
            or target.get("scheduleShortId") != job_id):
        raise ReceiptError("the task history entry belongs to another job")
    if "outcome" in entry and entry["outcome"] != "success":
        raise ReceiptError(f"task history outcome {entry['outcome']!r} is not success")
    if "status" in entry and entry["status"] not in SUCCESS_TASKS:
        raise ReceiptError(f"task history status {entry['status']!r} is not success")


def verify_receipt(job_name, job, task, task_id, snapshots, files, *, history=None,
                   not_before=0, after=None, repository=None, receipt="dump-manifest"):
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
    job_id, job_number, repo_id, job_status, completed = _job_identity(job)
    if job_id != job_name:
        raise ReceiptError("the job endpoint returned another job")
    _history(history, task_id, job_id)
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
    # Zerobyte stamps the snapshot inside the task's run and sets the job's
    # lastBackupAt a few milliseconds after the task finishes, so equality is
    # never true live. lastBackupAt must not predate this task's finish.
    if not started <= when <= finished or completed < finished:
        raise ReceiptError("the task snapshot is not the job's fresh snapshot")
    if completed < not_before or any(_int(s.get("time", 0), "snapshot time") > when
                                     for s in snapshots if isinstance(s, dict)):
        raise ReceiptError("a newer snapshot exists; this receipt is stale")
    tags = matches[0].get("tags")
    if tags is not None and (not isinstance(tags, list) or job_id not in tags):
        raise ReceiptError("the fresh snapshot is not tagged for this job")

    if receipt not in RECEIPTS:
        raise ReceiptError(f"receipt contract {receipt!r} is unknown")
    if receipt == "snapshot":
        if files is not None:
            raise ReceiptError("a snapshot receipt reads no artifacts back")
        summary = matches[0].get("summary")
        summary = summary if isinstance(summary, dict) else {}
        counted = _int(summary.get("total_files_processed"), "snapshot file count")
        size = _int(matches[0].get("size"), "snapshot size")
        if counted == 0 or size == 0:
            raise ReceiptError("the fresh snapshot is empty")
        if after is not None and _job_identity(after) != _job_identity(job):
            raise ReceiptError("the job changed during the read-back")
        return {"format": RECEIPT_FORMAT, "job": job_id, "job_id": job_number,
                "repository": repo_id, "taskId": task_id, "status": status,
                "exitCode": exit_code, "snapshot": snapshot_id, "receipt": receipt,
                "files": counted, "bytes": size}

    manifest, in_snapshot = _manifest(task, inner, files)
    expected_files = set(manifest) | ({"manifest.json"} if in_snapshot else set())
    if not isinstance(files, dict) or set(files) != expected_files:
        raise ReceiptError("the read-back does not match the manifest file set")
    artifacts = {}
    if in_snapshot:
        artifacts["manifest.json"] = hashlib.sha256(files["manifest.json"]).hexdigest()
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
            "exitCode": exit_code, "snapshot": snapshot_id, "receipt": receipt,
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


HISTORY_MAX_PAGES = 200  # 25 items a page; a fresh task is on page 1


def fetch_history(job, key, task, call_fn=None):
    """Read the job's entries from GET /tasks/history?kind=backup.

    The job object carries no task list. /tasks lists only active tasks;
    /tasks/history is the persisted list, newest first (createdAt, id desc),
    25 a page. Pages are read until one ends before the task was created, so
    every entry that could repeat its id has been seen.
    """
    call_fn = call_fn or call
    created = _int(task.get("createdAt") if isinstance(task, dict) else None,
                   "task createdAt")
    entries = []
    for page in range(1, HISTORY_MAX_PAGES + 1):
        reply = call_fn("GET", f"/tasks/history?kind=backup&page={page}", key)
        if not isinstance(reply, dict) or not isinstance(reply.get("items"), list):
            raise ReceiptError("the task history response is invalid")
        items = reply["items"]
        for item in items:
            if not isinstance(item, dict):
                raise ReceiptError("task history holds an invalid entry")
            target = item.get("target")
            if isinstance(target, dict) and target.get("scheduleShortId") == job:
                entries.append(item)
        total = _int(reply.get("totalPages"), "history totalPages")
        oldest = items[-1].get("createdAt") if items and isinstance(items[-1], dict) else None
        if page >= total or not items or (isinstance(oldest, int) and oldest < created):
            return entries
    raise ReceiptError("task history is too long to prove the taskId unique")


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


SCHEDULES_VERSION = 1
MIN_SLOT_MINUTES = 5   # bead home-manager-832c.8.2 asks for 5-10 minutes apart
NIGHT_END_HOUR = 6     # every derived slot must still land before 06:00 local
PRE_UPDATE_END_HOUR = 1  # 01:00 local is 00:00 UTC in winter, before auto-update
DEFAULT_RETENTION = {"keepLast": 3, "keepDaily": 7, "keepWeekly": 4, "keepMonthly": 6}
# Fields the server owns. Sending them back is ignored at best; the nested
# volume/repository objects could write state this applier never read. A PATCH
# carries the job's own editable fields plus the plan's change.
READ_ONLY_FIELDS = frozenset({
    "id", "shortId", "createdAt", "updatedAt", "lastBackupAt", "lastBackupError",
    "lastBackupStatus", "nextBackupAt", "volume", "repository",
})


class ScheduleError(ValueError):
    """The declarative schedule file cannot be reconciled with the live jobs."""


def cron_for(slot, start_hour, slot_minutes):
    """Derive the daily cron of one slot: `slot_minutes` after the one before."""
    minutes = start_hour * 60 + slot * slot_minutes
    if minutes >= 24 * 60:
        raise ScheduleError("a slot falls outside the day")
    return f"{minutes % 60} {minutes // 60} * * *"


def _string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ScheduleError(f"{label} is missing or invalid")
    return value.strip()


def _slots(raw, label, first, planned, names, retention, end_hour, start_bounds):
    """Append one group's jobs to `planned`, slot n at startHour + n * slotMinutes."""
    start_hour = raw.get("startHour")
    slot_minutes = raw.get("slotMinutes")
    low, high = start_bounds
    if isinstance(start_hour, bool) or not isinstance(start_hour, int) \
            or not low <= start_hour <= high:
        raise ScheduleError(f"{label}startHour must be {low}-{high}")
    if isinstance(slot_minutes, bool) or not isinstance(slot_minutes, int) \
            or not MIN_SLOT_MINUTES <= slot_minutes <= 60:
        raise ScheduleError(f"{label}slotMinutes must be {MIN_SLOT_MINUTES}-60")
    jobs = raw.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ScheduleError(f"{label}jobs is missing or empty")
    for slot, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise ScheduleError(f"{label}slot {slot} is not an object")
        name = _string(job.get("name"), f"{label}slot {slot} name")
        if name in names:
            raise ScheduleError(f"{name!r} is scheduled twice")
        names.add(name)
        enabled = job.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ScheduleError(f"{name} enabled is not a boolean")
        volume = _string(job.get("volume"), f"{name} volume")
        receipt = job.get("receipt", "snapshot")
        if receipt not in RECEIPTS:
            raise ScheduleError(f"{name} receipt must be one of {', '.join(RECEIPTS)}")
        if (volume == DUMP_VOLUME) != (receipt == "dump-manifest"):
            raise ScheduleError(f"{name}: only the {DUMP_VOLUME} volume has a "
                                f"dump-manifest receipt, and it must declare one")
        pinned = job.get("pinnedCron")
        if pinned is not None:
            # A disabled job never fires on its cron, so a pin cannot rebuild
            # the burst. The Mother checkpoint job needs one: its cron is part
            # of the approved binding mother_checkpoint.py hashes, and the first
            # stagger apply (2026-11-30) rewrote it and failed the checkpoint
            # (bead home-manager-832c.8.9).
            if enabled:
                raise ScheduleError(f"{name} pins its cron but is enabled; "
                                    "only a disabled job may stay outside the stagger")
            cron = _string(pinned, f"{name} pinnedCron")
            if len(cron.split()) != 5:
                raise ScheduleError(f"{name} pinnedCron is not a five-field cron")
        else:
            cron = cron_for(slot, start_hour, slot_minutes)
            hour = int(cron.split()[1])
            if hour >= end_hour:
                raise ScheduleError(f"{name} would run at {cron}, past the "
                                    f"{end_hour:02d}:00 end of its window")
        planned.append({"name": name, "volume": volume,
                        "repository": _string(job.get("repository"), f"{name} repository"),
                        "enabled": enabled, "cron": cron, "slot": slot, "group": first,
                        "receipt": receipt, "pinned": pinned is not None,
                        "retention": job.get("retention", retention)})
    return start_hour, slot_minutes


def load_schedule_plan(path=SCHEDULES_FILE):
    """Read the declarative file and derive one cron per job, in slot order.

    The order of `jobs` is the schedule: slot n runs at
    `startHour + n * slotMinutes`. A disabled job may carry `pinnedCron`
    instead: it keeps its slot in the order, but the applier holds it at that
    exact cron. Keeping one number (slotMinutes) as the
    only spacing input makes the stagger checkable instead of copied by hand.

    `preUpdate` is a second group with the same shape, for the volumes of the
    migrate-on-start apps (assets/migrating-units.json): it starts at local
    midnight and must end before 01:00 local, so in both winter (UTC+1) and
    summer (UTC+2) it runs after the 21:40 UTC logical dump and before podman
    auto-update at 00:00-00:15 UTC (bead home-manager-832c.11.28.2.1.1).
    """
    with Path(path).open("r", encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        raise ScheduleError("the schedule file is not an object")
    if raw.get("version") != SCHEDULES_VERSION:
        raise ScheduleError(f"the schedule file is not version {SCHEDULES_VERSION}")
    timezone = _string(raw.get("timezone"), "timezone")
    retention = raw.get("retention", DEFAULT_RETENTION)
    if not isinstance(retention, dict):
        raise ScheduleError("retention is not an object")
    planned, names = [], set()
    start_hour, slot_minutes = _slots(raw, "", "daily", planned, names, retention,
                                      NIGHT_END_HOUR, (0, NIGHT_END_HOUR - 1))
    pre = raw.get("preUpdate")
    if pre is not None:
        if not isinstance(pre, dict):
            raise ScheduleError("preUpdate is not an object")
        _slots(pre, "preUpdate ", "preUpdate", planned, names, retention,
               PRE_UPDATE_END_HOUR, (0, 0))
    crons = [job["cron"] for job in planned if job["enabled"]]
    if len(crons) != len(set(crons)):
        raise ScheduleError("two jobs share a slot")
    return {"timezone": timezone, "startHour": start_hour,
            "slotMinutes": slot_minutes, "jobs": planned}


def receipt_contract(name, path=SCHEDULES_FILE):
    """The receipt `verify` demands for the job called `name`."""
    for job in load_schedule_plan(path)["jobs"]:
        if job["name"] == name:
            return job["receipt"]
    raise ReceiptError(f"{name!r} is not declared in {Path(path).name}, so it has no "
                       f"receipt contract")


def plan_schedule_changes(plan, jobs):
    """Diff the plan against the live job list. No API calls, no writes.

    Jobs are matched by name, so re-running never creates a duplicate. A live
    job that the file does not name is reported as stale and left alone.
    """
    if not isinstance(jobs, list):
        raise ScheduleError("the live job list is not a list")
    by_name = {}
    for job in jobs:
        if not isinstance(job, dict):
            raise ScheduleError("a live job is not an object")
        name = job.get("name")
        if not isinstance(name, str) or not name:
            raise ScheduleError("a live job has no name")
        if name in by_name:
            raise ScheduleError(f"two live jobs are named {name!r}")
        by_name[name] = job
    changes, declared = [], set()
    for desired in plan["jobs"]:
        declared.add(desired["name"])
        job = by_name.get(desired["name"])
        if job is None:
            changes.append({"action": "create", "name": desired["name"],
                            "volume": desired["volume"], "repository": desired["repository"],
                            "cron": desired["cron"], "enabled": desired["enabled"],
                            "retention": desired["retention"]})
            continue
        fields = {}
        if job.get("cronExpression") != desired["cron"]:
            fields["cronExpression"] = desired["cron"]
        if bool(job.get("enabled")) != desired["enabled"]:
            fields["enabled"] = desired["enabled"]
        if fields:
            changes.append({"action": "update", "name": desired["name"],
                            "shortId": _text(job.get("shortId"), "job shortId"),
                            "from": job.get("cronExpression"), "fields": fields})
    stale = sorted(name for name in by_name if name not in declared)
    return {"changes": changes, "stale": stale}


def _by_name(items, label):
    """Index an API list by name; a missing or duplicated name fails closed."""
    if not isinstance(items, list):
        raise ScheduleError(f"the {label} list is not a list")
    indexed = {}
    for item in items:
        if not isinstance(item, dict):
            raise ScheduleError(f"a {label} is not an object")
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise ScheduleError(f"a {label} has no name")
        if name in indexed:
            raise ScheduleError(f"two {label} entries are named {name!r}")
        indexed[name] = item
    return indexed


def _schedule_call(call_fn, method, path, key, body=None):
    """Call the API for the schedule applier, keeping the server's error body.

    `urllib`'s HTTPError stringifies to "HTTP Error 400: Bad Request"; the body
    naming the rejected field lives only on the response. A failed write must
    report that body, or a schema change is invisible without a live probe.
    """
    try:
        return call_fn(method, path, key, body=body)
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", "replace").strip()
        except (OSError, ValueError):
            pass
        raise ScheduleError(
            f"{method} {path} was rejected with HTTP {error.code}"
            + (f": {detail}" if detail else "")) from error


def apply_schedule_changes(plan, changes, key, call_fn=None):
    """Write the plan: PATCH changed jobs, POST missing ones. Idempotent.

    PATCH is a full-object update: a body holding only the changed fields is
    rejected with `path: ["repositoryId"]`. Each update therefore reads the
    job first and sends that object back with the plan's fields merged in.
    """
    call_fn = call_fn or call
    volumes = _by_name(call_fn("GET", "/volumes", key), "volume")
    repositories = _by_name(call_fn("GET", "/repositories", key), "repository")
    applied = []
    for change in changes:
        if change["action"] == "update":
            path = "/backups/" + urllib.parse.quote(change["shortId"], safe="")
            current = _schedule_call(call_fn, "GET", path, key)
            if not isinstance(current, dict):
                raise ScheduleError(f"GET {path} did not return a backup object")
            body = {name: value for name, value in current.items()
                    if name not in READ_ONLY_FIELDS}
            body.update(change["fields"])
            _schedule_call(call_fn, "PATCH", path, key, body=body)
            applied.append({"action": "update", "name": change["name"],
                            "fields": change["fields"]})
            continue
        volume = volumes.get(change["volume"])
        if volume is None:
            raise ScheduleError(f"no volume named {change['volume']!r} for {change['name']}")
        repository = repositories.get(change["repository"])
        if repository is None:
            raise ScheduleError(
                f"no repository named {change['repository']!r} for {change['name']}")
        _schedule_call(call_fn, "POST", "/backups", key, body={
            "name": change["name"], "volumeId": volume.get("shortId"),
            "repositoryId": repository.get("id"), "enabled": change["enabled"],
            "cronExpression": change["cron"], "retentionPolicy": change["retention"]})
        applied.append({"action": "create", "name": change["name"],
                        "cron": change["cron"]})
    return applied


def verify_schedule(plan, jobs):
    """Re-read the live jobs and report the cron each declared job now has.

    A PATCH response is not proof of the schedule: this reads the jobs back so
    `--verify` shows the cron the server will actually run.
    """
    live = _by_name(jobs, "job")
    report, ok = [], True
    for desired in plan["jobs"]:
        job = live.get(desired["name"])
        cron = job.get("cronExpression") if job is not None else None
        match = cron == desired["cron"]
        ok = ok and match
        report.append({"name": desired["name"],
                       "shortId": job.get("shortId") if job is not None else None,
                       "cron": cron, "expected": desired["cron"], "ok": match})
    return {"ok": ok, "jobs": report}


def schedules_command(args):
    """`schedules [--file P] [--apply] [--verify]`: print the diff, write it.

    Dry run by default. The first run against the live instance is the
    one-time manual step: it turns 18 jobs that all fire at 03:00 into slots
    6 minutes apart. Re-running afterwards is a no-op. `--verify` reads every
    job back after the write and reports the cron it now has.
    """
    path, apply, verify = SCHEDULES_FILE, False, False
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--apply":
            apply = True
        elif arg == "--dry-run":
            apply = False
        elif arg == "--verify":
            verify = True
        elif arg == "--file" and rest:
            path = Path(rest.pop(0))
        else:
            print(__doc__.strip(), file=sys.stderr)
            return 2
    plan = load_schedule_plan(path)
    if not KEY.exists():
        print(f"zerobyte: no API key in {KEY}. Only a signed-in user can make one",
              file=sys.stderr)
        return 3
    key = KEY.read_text().strip()
    if not apply and not verify:
        planned = plan_schedule_changes(plan, call("GET", "/backups", key))
        print(json.dumps({"applied": False, "slotMinutes": plan["slotMinutes"],
                          "timezone": plan["timezone"], **planned}, sort_keys=True))
        return 0
    applied, stale = [], []
    if apply:
        planned = plan_schedule_changes(plan, call("GET", "/backups", key))
        stale = planned["stale"]
        applied = apply_schedule_changes(plan, planned["changes"], key)
    result = {"applied": apply, "changes": applied, "stale": stale}
    report = None
    if verify:
        report = verify_schedule(plan, call("GET", "/backups", key))
        result["verify"] = report
    print(json.dumps(result, sort_keys=True))
    return 0 if report is None or report["ok"] else 1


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
    receipt = receipt_contract(before.get("name"))
    history = fetch_history(job, key, task)
    files = None
    if receipt == "dump-manifest":
        if not isinstance(snapshot_id, str) or not SNAPSHOT_RE.fullmatch(snapshot_id):
            raise ReceiptError("the task has no usable snapshot id")
        files = read_snapshot(key, repo_id, snapshot_id)
    after = call("GET", f"/backups/{job}", key)
    return verify_receipt(job, before, task, task_id, snapshots, files,
                          history=history, after=after, repository=repo_id,
                          receipt=receipt)


def main():
    args = sys.argv[1:]
    if args and args[0] == "schedules":
        try:
            return schedules_command(args[1:])
        except (ScheduleError, urllib.error.URLError, OSError, ValueError) as e:
            print(f"zerobyte: schedules failed: {e}", file=sys.stderr)
            return 1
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
