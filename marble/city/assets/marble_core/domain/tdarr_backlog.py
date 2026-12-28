"""Pure rules of the Tdarr backlog controller (bead home-manager-zv28.11).

The controller (`assets/tdarr-backlog.py`, order `tdarr-backlog`) feeds the
census backlog of MP4s with the old layout to Tdarr in small batches, by
explicit file ID, and only when nothing else needs the NAS. Every decision it
makes lives here: the quiet window, the stop gates, batch size and order, the
census re-check, how a Tdarr row ends a file, the plugin error limits, the size
ratio, pauses, and the texts a person reads. The script only reads and writes.

Zero I/O: enforced by test_hex_boundaries.py. Times come in as aware datetimes;
the caller converts to Europe/Copenhagen (`local`) before the window rules.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, time, timedelta, timezone

STATE_VERSION = 2

# The census line class that is backlog; `faststart` files are already fine.
BACKLOG_CLASS = "mdat_first"
SHARE_ROOT = "/volume1/video/"  # the share on mother (stat, the NAS side)
TDARR_ROOT = "/media/"  # the same share as the Tdarr server sees it (its file IDs)

# Stop gates. Skipping is silent; only pauses mail.
QUIET_START = time(4, 0)  # Tdarr self-update ~05:04, homes snapshot 06:00,
QUIET_END = time(6, 30)  # DSM updates Monday 04:00: never submit in between
# podman-auto-update.timer on loving-kypris (OnCalendar=daily, RandomizedDelaySec=900)
# may recreate tdarr-node and kill its jobs 00:00-00:15 UTC. In UTC, so DST cannot
# shift it: no new batch 23:30-01:00 UTC, and a batch must end before 23:45 UTC.
NODE_UPDATE_START = time(23, 30)  # UTC
NODE_UPDATE_END = time(1, 0)  # UTC
NODE_UPDATE_END_BY = time(23, 45)  # UTC
MAX_LOAD5 = 4.0  # NAS 5-minute load
MIN_FREE_BYTES = 1_500_000_000_000  # free space on /volume1
MAX_CACHE_BYTES = 150_000_000_000  # /volume1/video/tdarr-cache
RECYCLE = "/volume1/video/#recycle"  # empty today (recycle bin off); absent passes too
# A batch must end before QUIET_START. The estimate is the worst measured case,
# audio re-encode at 9x realtime with one job at a time (remux is ~55 s/GB).
SECONDS_PER_GB = 300

# Batches.
SMALLEST_FIRST = 50  # the first files submitted go smallest first, to measure
MEASURE_MIN = 300_000_000  # ... of the files of at least this size
TINY = 1_000_000  # files under this go last; an error on one needs attention
STUCK_AFTER = timedelta(hours=12)  # a batch still open this long pauses
# A row counts for a batch only when Tdarr touched it after the submit; the
# slack covers a clock difference between the container and mother.
SUBMIT_SLACK_MS = 10 * 60 * 1000

# Census paths that are not imported, and extras that go after the films and
# episodes. Directory names compare case-insensitively, with - _ . as spaces.
SAMPLE_DIRS = frozenset({"sample", "samples"})
SAMPLE_NAME = re.compile(r"(^|[._ -])sample([._ -]|$)", re.IGNORECASE)
EXTRA_DIRS = frozenset({"featurettes", "extras", "behind the scenes", "deleted scenes",
                        "interviews", "scenes", "shorts", "trailers", "other"})

# Outcomes. Tdarr writes every failure as "<plugin Name>: <message>", so the
# name proves nothing. A plugin decision is an error whose message is one of
# the two deliberate rejections our v2.2 plugins throw (failJob in main.body.js,
# the "output rejected" throw in verify.body.js); every other error pauses at once.
# Tdarr stores only the first 500 characters. Match the fixed envelope,
# never the filename or decoder text. Keep legacy messages during rollout.
CONTENT_V1 = re.compile(
    r"^(?:H264 QSV 8-bit AAC Direct Play: )?"
    r"Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay v\d+(?:\.\d+)*: \[DP1:CONTENT\] \S")
VERIFY_V1 = re.compile(
    r"^(?:Verify transcode output before replacement: )?"
    r"Tdarr_Plugin_local_Verify_Output \(policy v\d+(?:\.\d+)*\): \[DP1:VERIFY\] \S")
# Only allowlisted bounded reason codes have meaning; free text can contain
# filenames and must never be scanned for words such as EIO or timeout.
RESULT_V2 = re.compile(
    r"^(?:(?:H264 QSV 8-bit AAC Direct Play: )?"
    r"Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay v\d+(?:\.\d+)*: "
    r"\[DP2:(CONTENT):([A-Z_]{1,32})\]|"
    r"(?:Verify transcode output before replacement: )?"
    r"Tdarr_Plugin_local_Verify_Output \(policy v\d+(?:\.\d+)*\): "
    r"\[DP2:(VERIFY):([A-Z_]{1,32})\])(?: |$)")
PRODUCTION_RESULT = re.compile(
    r"^(?:(?:Reviewed media policy: )?Tdarr_Plugin_local_Policy_Production v\d+(?:\.\d+)*: "
    r"\[DP2:(CONTENT):([A-Z_]{1,32})\]|"
    r"(?:Independent media verification: )?Tdarr_Plugin_local_Policy_Production_Verify "
    r"\(policy v\d+(?:\.\d+)*\): \[DP2:(VERIFY):([A-Z_]{1,32})\])(?: |$)")
RESULT_REASONS = {
    "CONTENT": frozenset({"SOURCE_INVALID", "NAME_CONFLICT", "METADATA_AMBIGUOUS"}),
    "VERIFY": frozenset({"OUTPUT_INVALID", "TRACK_MISSING", "SOURCE_CHANGED"}),
}
DECISION_MARK = re.compile(
    r"Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay v\d+(?:\.\d+)*: \S.*"
    r"\. Failing the job instead of skipping it\.", re.DOTALL)
VERIFY_MARK = re.compile(
    r"Tdarr_Plugin_local_Verify_Output \(policy v\d+(?:\.\d+)*\): "
    r"output rejected, original left untouched: \S", re.DOTALL)
# v2.2 throws tool and environment failures without these markers ("... tool
# failure (policy ...)"), so they pause already. This list is a second guard: a
# marker message that names a tool, disk or Tdarr failure is no decision either.
TOOL_FAILURE = re.compile(r"""
    could\ not\ run | could\ not\ read | cannot\ be\ read | unreadable
  | ffprobe\ failed | scan\ metadata\ missing | live\ ffprobe\ audio\ tag\ check\ failed
  | \bspawn(?:Sync)?\b | \bE(?:NOENT|IO|XDEV|NOSPC|ROFS|BUSY|ACCES|PERM|MFILE|NFILE|NOMEM
       |TIMEDOUT|CONNRESET|CONNREFUSED|PIPE|AGAIN|STALE|NOBUFS|NOTCONN|HOSTUNREACH)\b
  | timed\ out | \btimeout\b | maxBuffer | out\ of\ memory | Command\ failed
  | \bexit(?:ed)?(?:\ code)?:?\ (?:137|143|255|null)\b | \bSIG(?:KILL|TERM|SEGV|ABRT|BUS|INT)\b
  | MFX\ session | Device\ creation\ failed | Failed\ to\ install | Cannot\ find\ module
  | originalLibraryFile\ is\ missing | has\ no\ size/mtime | has\ no\ path
  | no\ file\ object | has\ no\ file\ path
""", re.IGNORECASE | re.VERBOSE)
VERIFY_WINDOW = 50
VERIFY_MAX_SHARE = 0.05
VERIFY_IN_A_ROW = 3
# The new size against the census size, by the work the decision plugin will
# do (read from the file's Tdarr row before the submit). The bounds catch a
# truncated or runaway output, not a legitimate re-encode.
AUDIO_BPS = 192_000  # the plugin's audio_bitrate (192k AAC stereo per audio stream)
ESTIMATE_SLACK = 0.05  # bit rates from the scan are estimates
VIDEO_BOUNDS = (0.1, 2.0)  # a video transcode: only a gross truncation shows
UNKNOWN_BOUNDS = (0.5, 2.0)  # an input of the plugin's decision is not in the row
# max_bitrate (kb/s) in the decision plugin's InputsDB of both libraries (movies_lib,
# tv_lib; LibrarySettingsJSONDB, read 2026-12-12), which is also the plugin default.
PLUGIN_MAX_BITRATE_KBPS = 10_000
DONE = {"Transcode success": "ok", "Not required": "not-required"}
ERRORED = ("Transcode error", "Transcode cancelled")
SUMMARY_HOUR = 8  # local hour after which the day's summary mails
SHOWN = 5

# File states in state["files"]; a census path that is not there is pending.
FINISHED = ("ok", "not-required")
SKIPPED = ("changed", "missing", "unknown")  # left to Tdarr's normal flow
STOPPED = ("needs-attention", "error", "size-mismatch", "gone")


class CensusError(ValueError):
    """A census line that cannot be imported."""


# ---------------------------------------------------------------- census

def parse_census(lines):
    """[{path, size, mtime[, inode]}] in census order for every backlog line. Raises
    CensusError naming the first bad lines: an import is all or nothing."""
    entries, seen, bad = [], set(), []
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if row.get("class") != BACKLOG_CLASS:
                continue
            path, size, mtime = row["path"], row["size"], row["mtime"]
            if not isinstance(path, str) or not path or path.startswith("/") \
                    or "\n" in path or ".." in path.split("/"):
                raise ValueError(f"bad path {path!r}")
            if not isinstance(size, int) or size <= 0:
                raise ValueError(f"bad size {size!r}")
            if not isinstance(mtime, (int, float)) or isinstance(mtime, bool):
                raise ValueError(f"bad mtime {mtime!r}")
            inode = row.get("inode")
            if inode is not None and (not isinstance(inode, int) or isinstance(inode, bool)):
                raise ValueError(f"bad inode {inode!r}")
            if path in seen:
                raise ValueError(f"duplicate path {path!r}")
        except (ValueError, KeyError, AttributeError, TypeError) as e:
            bad.append(f"line {number}: {e}")
            continue
        seen.add(path)
        entry = {"path": path, "size": size, "mtime": float(mtime)}
        if inode is not None:
            entry["inode"] = inode
        entries.append(entry)
    if bad:
        raise CensusError("; ".join(bad[:SHOWN]) + (f" and {len(bad) - SHOWN} more"
                                                     if len(bad) > SHOWN else ""))
    if not entries:
        raise CensusError(f"no {BACKLOG_CLASS} lines")
    return entries


def _words(part):
    return re.sub(r"[-_.]+", " ", part).strip().lower()


def is_sample(path):
    """True for a sample clip: a Sample(s) folder, or "sample" as a word of the
    file name. Samples are not imported."""
    *dirs, name = path.split("/")
    return any(_words(d) in SAMPLE_DIRS for d in dirs) or bool(SAMPLE_NAME.search(name))


def is_extra(path):
    """True for a featurette, trailer or other extra: it goes after the rest."""
    return any(_words(d) in EXTRA_DIRS for d in path.split("/")[:-1])


def group(entry):
    """0 for films and episodes, 1 for extras, 2 for files under TINY."""
    if entry["size"] < TINY:
        return 2
    return 1 if is_extra(entry["path"]) else 0


def backlog_from_census(entries):
    """(backlog, counts): the census without samples, in census order (pick
    puts extras and tiny files last), and how many each rule touched."""
    kept = [e for e in entries if not is_sample(e["path"])]
    groups = [group(e) for e in kept]
    return kept, {"census": len(entries), "samples": len(entries) - len(kept),
                  "extras": groups.count(1), "tiny": groups.count(2)}


def tdarr_id(path):
    return TDARR_ROOT + path


def nas_path(path):
    return SHARE_ROOT + path


def census_check(entry, stat):
    """None when the file is as the census saw it, else why not. stat is
    (size, mtime seconds, inode) from the NAS, or None when the file is gone.
    The inode is compared when the census has one."""
    if stat is None:
        return "missing"
    size, mtime, inode = stat
    if size != entry["size"] or abs(int(mtime) - int(entry["mtime"])) > 1:
        return "changed"
    if entry.get("inode") is not None and inode != entry["inode"]:
        return "changed"
    return None


def replaced(entry, stat, submitted_ms):
    """True when the file on the NAS is newer than the census and the submit:
    Tdarr wrote it after it was asked to."""
    if stat is None:
        return False
    mtime = stat[1]
    return mtime > int(entry["mtime"]) + 1 and mtime * 1000 >= submitted_ms - SUBMIT_SLACK_MS


# ---------------------------------------------------------------- state

def fresh_state():
    return {"version": STATE_VERSION, "files": {}, "batches": [], "history": [],
            "streak": 0, "paused": None, "errors_seen_ms": None, "outbox": [],
            "summary_date": None, "last_run": None, "resumes": [], "recycle": None}


SHAPE = {"version": int, "files": dict, "batches": list, "history": list, "streak": int,
         "outbox": list, "resumes": list}


def check_state(data):
    """data when it has the state's shape; ValueError otherwise."""
    if not isinstance(data, dict):
        raise ValueError("the state is not an object")
    for key, kind in SHAPE.items():
        if not isinstance(data.get(key), kind):
            raise ValueError(f"state field {key!r} is missing or not a {kind.__name__}")
    if type(data["version"]) is not int or data["version"] not in (1, STATE_VERSION):
        raise ValueError(f"unsupported state version {data['version']}")
    if data.get("paused") is not None and not isinstance(data["paused"], dict):
        raise ValueError("state field 'paused' is not an object")
    for batch in data["batches"]:
        if not isinstance(batch, dict) or not isinstance(batch.get("files"), list) \
                or not isinstance(batch.get("outcomes"), dict) \
                or not isinstance(batch.get("n"), int) \
                or not isinstance(batch.get("submitted_ms"), int) \
                or not isinstance(batch.get("submitted"), str):
            raise ValueError("a batch lacks n, submitted, submitted_ms, files or outcomes")
        datetime.fromisoformat(batch["submitted"])  # ValueError when it is not a time
    for path, record in data["files"].items():
        if not isinstance(record, dict) or not isinstance(record.get("status"), str):
            raise ValueError(f"file {path!r} has no status")
    for note in data["outbox"]:
        if not isinstance(note, dict) or not all(isinstance(note.get(k), str)
                                                 for k in ("subject", "text", "key")):
            raise ValueError("an outbox mail lacks subject, text or key")
    if data.get("paused") and not (isinstance(data["paused"].get("reason"), str)
                                   and isinstance(data["paused"].get("since"), str)):
        raise ValueError("the pause has no reason or start")
    if data.get("paused"):
        datetime.fromisoformat(data["paused"]["since"])
    if not _number(data.get("errors_seen_ms"), none=True):
        raise ValueError("state field 'errors_seen_ms' is not a number")
    seen_ids = data.get("errors_seen_ids")
    if seen_ids is not None and (not isinstance(seen_ids, list)
                                 or not all(isinstance(value, str) for value in seen_ids)):
        raise ValueError("state field 'errors_seen_ids' is invalid")
    for key in ("held_imports", "error_dispositions"):
        if not isinstance(data.get(key, {}), dict):
            raise ValueError(f"state field {key!r} is invalid")
    observation = data.get("paused_observation")
    if observation is not None and not (isinstance(observation, dict)
            and isinstance(observation.get("at"), str)
            and isinstance(observation.get("batch"), int)
            and isinstance(observation.get("counts"), dict)):
        raise ValueError("state field 'paused_observation' is invalid")
    for key in ("summary_date", "last_submit"):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise ValueError(f"state field {key!r} is not a string")
    if data.get("last_run") is not None and not isinstance(data["last_run"], dict):
        raise ValueError("state field 'last_run' is not an object")
    recycle = data.get("recycle")
    if recycle is not None and not (isinstance(recycle, dict)
                                    and _number(recycle.get("bytes"), none=True)):
        raise ValueError("state field 'recycle' lacks bytes")
    if not all(isinstance(k, str) for k in data["history"]):
        raise ValueError("state field 'history' holds a non-string")
    verification_history = data.get("verification_history", [])
    if not isinstance(verification_history, list) or not all(
            value in ("ok", "plugin-error") for value in verification_history):
        raise ValueError("state field 'verification_history' is invalid")
    for batch in data["batches"]:
        if not all(isinstance(v, str) for v in batch["outcomes"].values()) \
                or not all(isinstance(p, str) for p in batch["files"]) \
                or batch.get("closed") is not None and not isinstance(batch["closed"], str) \
                or not isinstance(batch.get("verified", False), bool):
            raise ValueError(f"batch {batch['n']} has a bad outcome, file, closed or verified")
    for batch in data["batches"]:
        for key in ("held", "submit_error"):
            if batch.get(key) is not None and not isinstance(batch[key], str):
                raise ValueError(f"batch {batch['n']} has a bad {key}")
        if not isinstance(batch.get("seen_queued", []), list) \
                or not all(isinstance(p, str) for p in batch.get("seen_queued", [])):
            raise ValueError(f"batch {batch['n']} has a bad seen_queued")
        if not _number(batch.get("bytes"), none=True):
            raise ValueError(f"batch {batch['n']} has bad bytes")
        if batch.get("recycle") is not None and not (
                isinstance(batch["recycle"], dict)
                and _number(batch["recycle"].get("bytes"), none=True)):
            raise ValueError(f"batch {batch['n']} has a bad recycle")
        before = batch.get("before", {})
        if not isinstance(before, dict) or not all(
                isinstance(b, dict) and _number(b.get("ms"))
                and (b.get("decision") is None or isinstance(b["decision"], str))
                for b in before.values()):
            raise ValueError(f"batch {batch['n']} has a bad before")
        if batch.get("abandoned") is not None and not isinstance(batch["abandoned"], dict):
            raise ValueError(f"batch {batch['n']} has a bad abandoned")
    if data.get("next_batch") is not None and (not isinstance(data["next_batch"], int)
                                               or isinstance(data["next_batch"], bool)):
        raise ValueError("state field 'next_batch' is not an integer")
    for r in data["resumes"]:
        if not isinstance(r, dict) or not isinstance(r.get("at"), str):
            raise ValueError("a resume has no time")
        datetime.fromisoformat(r["at"])
    if not isinstance(data.get("returned", {}), dict):
        raise ValueError("state field 'returned' is not an object")
    for path, record in data["files"].items():
        if not isinstance(record.get("at"), str):
            raise ValueError(f"file {path!r} has no time")
        datetime.fromisoformat(record["at"])
        if record.get("batch") is not None and (not isinstance(record["batch"], int)
                                                or isinstance(record["batch"], bool)):
            raise ValueError(f"file {path!r} has a bad batch number")
        if not _number(record.get("row_ms"), none=True):
            raise ValueError(f"file {path!r} has a bad row_ms")
        work = record.get("work")
        if work is not None and not (isinstance(work, dict) and _number(work.get("min"))
                                     and _number(work.get("max"))):
            raise ValueError(f"file {path!r} has bad size bounds")
    return data


def _number(value, none=False):
    if value is None:
        return none
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def open_batch(state):
    for batch in state["batches"]:
        if not batch.get("closed"):
            return batch
    return None


def pause_mail_key(reason, day):
    """The same reason on the same day is one mail, however often it is sent."""
    digest = hashlib.sha256(reason.encode()).hexdigest()[:12]
    return f"tdarr-backlog-pause-{day}-{digest}"


def error_shape(error):
    """The error without what changes from run to run (paths, numbers such as
    a pid in a temporary file name), so one cause is one mail key."""
    text = f"{type(error).__name__}: {error}"
    text = re.sub(r"'[^']*/[^']*'|\"[^\"]*/[^\"]*\"|\S*/\S*", "<path>", text)
    return re.sub(r"\d+", "N", text)


def crash_mail(error, day):
    """The mail for an exception the controller did not expect."""
    text = f"{type(error).__name__}: {error}"
    digest = hashlib.sha256(error_shape(error).encode()).hexdigest()[:12]
    return {"subject": "Marble: Tdarr backlog controller failed",
            "text": f"A run of the Tdarr backlog controller stopped on an unexpected error, "
                    f"without saving its state: {text[:300]}. It tries again every 15 "
                    f"minutes; nothing is submitted while it fails. See the order's log.",
            "key": f"tdarr-backlog-crash-{day}-{digest}"}


def save_failed_mail(error, day):
    """The mail when the state cannot be saved: one key a day, whatever the error."""
    return {"subject": "Marble: Tdarr backlog controller cannot save its state",
            "text": f"The Tdarr backlog controller cannot save its state: "
                    f"{type(error).__name__}: {str(error)[:300]}. It submits nothing and "
                    f"sends no other mail until a save works. Check the disk of the Marble "
                    f"state dir.",
            "key": f"tdarr-backlog-save-failed-{day}"}


def stuck_since(state, batch):
    """When the stuck timer of a batch started: its submit or the last resume."""
    start = datetime.fromisoformat(batch["submitted"])
    for r in state["resumes"]:
        start = max(start, datetime.fromisoformat(r["at"]))
    return start


def new_batch_number(state):
    """A number no batch had, also not one that was dropped."""
    n = max([state.get("next_batch") or 1] + [b["n"] + 1 for b in state["batches"]])
    state["next_batch"] = n + 1
    return n


def abandon(state, why, now):
    """Close the open batch by hand. A file that never ended goes back to the
    backlog once (marked in state["returned"]); one Tdarr was seen to hold
    Queued, or one that came back once already, needs attention instead.
    Returns lines for the log, or None when no batch is open."""
    batch = open_batch(state)
    if batch is None:
        return None
    returned = state.setdefault("returned", {})
    seen = batch.get("seen_queued", [])
    lines = []
    for path in batch["files"]:
        if path in batch["outcomes"]:
            continue
        if path in seen or path in returned:
            record = dict(state["files"].get(path) or {})
            record.update(status="needs-attention", batch=batch["n"], at=now.isoformat(),
                          reason=f"batch {batch['n']} abandoned by hand ({why}): " + "; ".join(
                              text for test, text in (
                                  (path in seen, "Tdarr held it Queued and it never ended"),
                                  (path in returned,
                                   "it was returned to the backlog once already")) if test))
            state["files"][path] = record
            batch["outcomes"][path] = "abandoned"
            lines.append(f"{path}: needs-attention")
        else:
            state["files"].pop(path, None)
            returned[path] = {"at": now.isoformat(), "batch": batch["n"], "why": why}
            batch["outcomes"][path] = "returned"
            lines.append(f"{path}: back to the backlog")
    batch["closed"] = now.isoformat()
    batch["abandoned"] = {"at": now.isoformat(), "why": why}
    state["streak"] = 0
    return lines


def pause(state, reason, now, by="controller"):
    """Pause the controller. Returns the mail to send when this starts a pause
    (None when it was paused already: the reason is added to the open pause)."""
    if state["paused"]:
        also = state["paused"].setdefault("also", [])
        if reason not in also and reason != state["paused"]["reason"]:
            also.append(reason)
        return None
    since = now.isoformat()
    state["paused"] = {"reason": reason, "since": since, "by": by}
    if by != "controller":
        return None  # a person paused it and knows
    return {"subject": "Marble: Tdarr backlog paused",
            "text": " ".join([f"The Tdarr backlog controller paused: {reason}",
                              "It submits nothing until someone resumes it.",
                              "Check: python3 assets/tdarr-backlog.py --status in the city.",
                              "Resume: python3 assets/tdarr-backlog.py --resume."]),
            "key": pause_mail_key(reason, now.date().isoformat())}


def resume(state, now):
    """Clear the pause. False when it was not paused."""
    if not state["paused"]:
        return False
    state["resumes"].append({"at": now.isoformat(), "was": state["paused"]})
    state["paused"] = None
    state["streak"] = 0  # back to small batches after any stop
    # Preserve the error cursor: events that arrived during a pause still need
    # a durable disposition. The next run establishes a new recycle baseline.
    state["recycle"] = None
    return True


# ---------------------------------------------------------------- gates

def quiet(local):
    return QUIET_START <= local.time() < QUIET_END


def seconds_to_quiet(local):
    """Real seconds from local to the next QUIET_START (in UTC, so a night
    when the clocks change counts the hour it gains or loses)."""
    start = local.replace(hour=QUIET_START.hour, minute=QUIET_START.minute,
                          second=0, microsecond=0)
    if local.replace(tzinfo=None) >= start.replace(tzinfo=None):
        start = (start.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=local.tzinfo)
    return (start.astimezone(timezone.utc) - local.astimezone(timezone.utc)).total_seconds()


def node_update(now):
    """True inside the tdarr-node auto-update window, NODE_UPDATE_START to
    NODE_UPDATE_END UTC (across midnight)."""
    t = now.astimezone(timezone.utc).time()
    return t >= NODE_UPDATE_START or t < NODE_UPDATE_END


def seconds_to_node_update(now):
    """Seconds from now to the next NODE_UPDATE_END_BY UTC."""
    utc = now.astimezone(timezone.utc)
    end = utc.replace(hour=NODE_UPDATE_END_BY.hour, minute=NODE_UPDATE_END_BY.minute,
                      second=0, microsecond=0)
    if utc >= end:
        end += timedelta(days=1)
    return (end - utc).total_seconds()


def estimate_seconds(total_bytes):
    return total_bytes / 1e9 * SECONDS_PER_GB


class Shape(ValueError):
    """A Tdarr answer that is not what Tdarr 3.12 answers: the run skips."""


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def check_table(found, name):
    """A status-tables answer: {"array": [rows], "totalCount": int}."""
    if not isinstance(found, dict) or not _int(found.get("totalCount")) \
            or not isinstance(found.get("array"), list) \
            or not all(isinstance(r, dict) for r in found["array"]):
        raise Shape(f"Tdarr {name}: not an array of rows with a totalCount")
    return found


def check_nodes(nodes, node_name):
    """get-nodes: {id: node}; every node has a nodeName and workers, and ours
    also nodePaused and integer transcode worker limits."""
    if not isinstance(nodes, dict) or not all(
            isinstance(n, dict) and isinstance(n.get("nodeName"), str)
            and isinstance(n.get("workers"), dict)
            and all(isinstance(w, dict) for w in n["workers"].values())
            for n in nodes.values()):
        raise Shape("Tdarr nodes: not a map of nodes with a nodeName and workers")
    for node in nodes.values():
        if node["nodeName"] == node_name:
            limits = node.get("workerLimits")
            if not isinstance(node.get("nodePaused"), bool) or not isinstance(limits, dict) \
                    or not all(_int(limits.get(k)) for k in ("transcodecpu", "transcodegpu")):
                raise Shape(f"Tdarr node {node_name}: no nodePaused or transcode worker limits")
    return nodes


def check_staged(staged):
    if not isinstance(staged, list) or not all(isinstance(r, dict) for r in staged):
        raise Shape("Tdarr staged files: not a list of rows")
    return staged


def check_row(row):
    """A FileJSONDB getById answer: a row, or nothing for an unknown file."""
    if row in (None, {}, ""):
        return None
    if not isinstance(row, dict) or not isinstance(row.get("_id"), str):
        raise Shape("Tdarr file row: not a row with an _id")
    return row


def tdarr_busy(tdarr, node_name):
    """Why Tdarr has other work (normal imports go first), or cannot take the
    batch; empty when it is free."""
    reasons = []
    queued = tdarr["queue"]["totalCount"]
    if queued:
        reasons.append(f"{queued} file{'s' if queued != 1 else ''} in the Tdarr queue")
    busy = sum(1 for node in (tdarr.get("nodes") or {}).values()
               for worker in (node.get("workers") or {}).values()
               if not worker.get("idle", False))
    if busy:
        reasons.append(f"{busy} Tdarr worker{'s' if busy != 1 else ''} busy")
    staged = len(tdarr.get("staged") or [])
    if staged:
        reasons.append(f"{staged} file{'s' if staged != 1 else ''} staged in Tdarr")
    ours = [n for n in (tdarr.get("nodes") or {}).values() if n.get("nodeName") == node_name]
    if not ours:
        reasons.append(f"Tdarr node {node_name} is not connected")
    for node in ours:
        if node.get("nodePaused") is not False:
            reasons.append(f"Tdarr node {node_name} is paused")
        limits = node.get("workerLimits") or {}
        if not (limits.get("transcodecpu") or 0) + (limits.get("transcodegpu") or 0):
            reasons.append(f"Tdarr node {node_name} has no transcode workers")
    return reasons


def parse_mother(sections):
    """The NAS facts from the gate script's @@sections; a value that cannot be
    read is None, and a None blocks the batch (fail closed)."""
    facts = {"load5": None, "free_bytes": None, "cache_bytes": None,
             "snapshots": None, "playing": None, "recycle": None,
             "sudo": "nosudo" not in sections}
    try:
        facts["load5"] = float(sections["load"][0].split()[1])
    except (KeyError, IndexError, ValueError):
        pass
    for line in reversed(sections.get("df") or []):
        parts = line.split()
        if len(parts) >= 5 and parts[3].isdigit():
            facts["free_bytes"] = int(parts[3]) * 1024
            break
    try:
        facts["cache_bytes"] = int(sections["cache"][-1].split()[0]) * 1024
    except (KeyError, IndexError, ValueError):
        pass
    facts["snapshots"] = snapshot_state(sections)
    facts["playing"] = playing(sections)
    facts["recycle"] = recycle_state(sections)
    if not facts["sudo"]:  # what sudo read cannot be trusted
        facts.update(cache_bytes=None, snapshots=None, playing=None, recycle=None)
    return facts


def recycle_state(sections):
    """{"bytes": None} when the video share has no #recycle folder, {"bytes": n}
    when it has one, None when that could not be read."""
    lines = [line.strip() for line in sections.get("recycle") or [] if line.strip()]
    if lines == ["none"]:
        return {"bytes": None}
    try:
        return {"bytes": int(lines[-1].split()[0]) * 1024}
    except (IndexError, ValueError):
        return None


def recycle_grew(state_recycle, recycle):
    """Why #recycle grew since the last batch, or None. No baseline (the first
    batch, or the first after a resume) passes; so does a share without one."""
    if state_recycle is None or recycle is None or recycle["bytes"] is None:
        return None
    before = state_recycle.get("bytes")
    if before is None:
        return f"{RECYCLE} appeared since the last batch ({gb(recycle['bytes'])})"
    if recycle["bytes"] > before:
        return f"{RECYCLE} grew from {gb(before)} to {gb(recycle['bytes'])} since the last batch"
    return None


def snapshot_state(sections):
    """"off" when the video share has no snapshots and no enabled snapshot
    task, "on" when it has either, None when unknown."""
    count = None
    for line in sections.get("snaplist") or []:
        words = line.split()
        if line.startswith("There has") and len(words) > 2 and words[2].isdigit():
            count = int(words[2])
    task = None
    for line in sections.get("snaptask") or []:
        line = line.strip()
        if line == "none":
            task = "none"
        elif line.startswith("State:"):
            task = line.split("[", 1)[-1].rstrip("]").strip()
    if count is None or task is None:
        return None
    return "on" if count or task not in ("none", "disabled") else "off"


def playing(sections):
    """How many library files Jellyfin and its children hold open (0 when it is
    not running), or None when that could not be read: the fd list of the
    Jellyfin process and of every process below it must have been read
    (`@@fdok <read> <root read> <listed>`), and the container must mount the
    video share somewhere (`@@mounts`)."""
    state = (sections.get("jellyfin") or [""])[0].split()
    if not state or state[0] not in ("true", "false") or "end" not in sections:
        return None
    if state[0] == "false":
        return 0
    fdok = (sections.get("fdok") or [""])[0].split()
    if len(fdok) != 3 or fdok[1] != "1" or fdok[0] != fdok[2] or "media" not in sections \
            or not [m for m in sections.get("mounts") or [] if m.strip()]:
        return None
    return len([line for line in sections["media"] if line.strip()])


def gates(facts, busy, local, batch_bytes):
    """Every reason not to submit now; empty means go."""
    return early_gates(busy, local, batch_bytes) + nas_gates(facts)


def early_gates(busy, local, batch_bytes):
    """The reasons that need no NAS call: the clock and Tdarr's own work."""
    reasons = []
    if quiet(local):
        reasons.append(f"it is {local:%H:%M} in Copenhagen, inside the quiet hours "
                       f"{QUIET_START:%H:%M}-{QUIET_END:%H:%M}")
    elif estimate_seconds(batch_bytes) > seconds_to_quiet(local):
        reasons.append(f"the batch could run past {QUIET_START:%H:%M}")
    if node_update(local):
        reasons.append(f"it is {local.astimezone(timezone.utc):%H:%M} UTC, inside the "
                       f"tdarr-node auto-update window {NODE_UPDATE_START:%H:%M}-"
                       f"{NODE_UPDATE_END:%H:%M} UTC")
    elif estimate_seconds(batch_bytes) > seconds_to_node_update(local):
        reasons.append(f"the batch could run past {NODE_UPDATE_END_BY:%H:%M} UTC "
                       f"(tdarr-node auto-update)")
    return reasons + list(busy)


def nas_gates(facts):
    """The reasons read on mother; None facts (no answer) is one reason."""
    if facts is None:
        return ["cannot read the NAS"]
    reasons = []
    if not facts.get("sudo", True):
        reasons.append("sudo -n does not work on mother")
    if facts["playing"] is None:
        reasons.append("cannot tell whether Jellyfin is playing")
    elif facts["playing"]:
        reasons.append(f"Jellyfin has {facts['playing']} library file(s) open")
    if facts["load5"] is None:
        reasons.append("cannot read the NAS load")
    elif facts["load5"] > MAX_LOAD5:
        reasons.append(f"NAS 5-minute load {facts['load5']:.2f} is above {MAX_LOAD5:g}")
    if facts["free_bytes"] is None:
        reasons.append("cannot read the free space on /volume1")
    elif facts["free_bytes"] < MIN_FREE_BYTES:
        reasons.append(f"/volume1 has {facts['free_bytes'] / 1e12:.2f} TB free, "
                       f"below {MIN_FREE_BYTES / 1e12:g} TB")
    if facts["cache_bytes"] is None:
        reasons.append("cannot read the size of tdarr-cache")
    elif facts["cache_bytes"] > MAX_CACHE_BYTES:
        reasons.append(f"tdarr-cache holds {facts['cache_bytes'] / 1e9:.0f} GB, "
                       f"above {MAX_CACHE_BYTES / 1e9:g} GB")
    if facts["snapshots"] is None:
        reasons.append("cannot tell whether the video share takes snapshots")
    elif facts["snapshots"] == "on":
        reasons.append("the video share takes snapshots")
    if facts.get("recycle") is None:
        reasons.append(f"cannot read {RECYCLE}")
    return reasons


# ---------------------------------------------------------------- batches

def pick(entries, files, limit):
    """Up to limit pending census entries, in the order to try them. Until
    SMALLEST_FIRST files were submitted, the smallest films and episodes of at
    least MEASURE_MIN go first, to measure the pace. Then census order, with
    the extras after the films and episodes, and the files under TINY last."""
    pending = sorted((e for e in entries if e["path"] not in files), key=group)  # stable
    submitted = sum(1 for f in files.values() if f.get("batch") is not None)
    small = max(SMALLEST_FIRST - submitted, 0)
    if not small:
        return pending[:limit]
    first = sorted((e for e in pending if group(e) == 0 and e["size"] >= MEASURE_MIN),
                   key=lambda e: (e["size"], e["path"]))[:min(small, limit)]
    chosen = {e["path"] for e in first}
    return first + [e for e in pending if e["path"] not in chosen][:limit - len(first)]


def ms(value):
    """A Tdarr time field as a number; 0 when it is missing or not a number."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def classify(row, submitted_ms, moved=False):
    """(kind, reason) of one batch file's Tdarr row: pending, ok, not-required,
    plugin-error, error or gone (Tdarr no longer has the file). A row ends the
    file when Tdarr wrote it after the submit, or when it moved since the
    submit (moved: seen Queued, or its decision or date differ from before the
    submit) and is no longer Queued: a decision Tdarr wrote without a new
    lastTranscodeDate."""
    if not row:
        return "gone", "Tdarr has no row for the file"
    decision = row.get("TranscodeDecisionMaker") or ""
    if decision == "Queued":
        return "pending", ""
    if ms(row.get("lastTranscodeDate")) < submitted_ms - SUBMIT_SLACK_MS and not moved:
        return "pending", ""
    if decision in DONE:
        return DONE[decision], ""
    if decision in ERRORED:
        reason = str(row.get("transcodeErrorReason") or decision)
        return ("plugin-error" if plugin_error(reason) else "error"), reason
    return "pending", ""


def row_before(row):
    """What a file row shows before the submit: its decision and date."""
    return {"decision": (row or {}).get("TranscodeDecisionMaker"),
            "ms": ms((row or {}).get("lastTranscodeDate"))}


def moved(row, before):
    """True when the row's decision or date differ from before the submit."""
    return bool(row) and before is not None and row_before(row) != before


def result_category(reason):
    """Return an explicit category and bounded reason, or conservative unknown."""
    text = str(reason or "")
    match = RESULT_V2.match(text) or PRODUCTION_RESULT.match(text)
    if match:
        kind, code = ((match.group(1), match.group(2)) if match.group(1)
                      else (match.group(3), match.group(4)))
        if code in RESULT_REASONS[kind]:
            return kind.lower(), code
        return "unknown", "UNKNOWN_REASON"
    if CONTENT_V1.match(text):
        return "content", "LEGACY_V1"
    if VERIFY_V1.match(text):
        return "verify", "LEGACY_V1"
    if "[DP" in text:
        return "unknown", "UNKNOWN_ENVELOPE"
    if (DECISION_MARK.search(text) or VERIFY_MARK.search(text)) and not tool_failure(text):
        return ("verify" if VERIFY_MARK.search(text) else "content"), "LEGACY"
    return "unknown", "UNCLASSIFIED"


def plugin_error(reason):
    """True only for a deliberate rejection by our decision or verifier plugin
    (DECISION_MARK, VERIFY_MARK) that shows no tool failure: a decision about
    the file. Everything else, the plugin's display name in front of a failed
    dependency install included, is not."""
    return result_category(reason)[0] in {"content", "verify"}


def tool_failure(reason):
    return bool(TOOL_FAILURE.search(str(reason or "")))


def _streams(row, kind):
    streams = ((row or {}).get("ffProbeData") or {}).get("streams")
    if not isinstance(streams, list):
        return None
    return [s for s in streams if isinstance(s, dict) and s.get("codec_type") == kind]


def _rate(stream):
    try:
        return float(stream.get("bit_rate"))
    except (TypeError, ValueError):
        return None


def _whole(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def plugin_video_stream(row):
    """The stream the decision plugin judges: the first video stream that is no
    cover picture (shared-policy.js parse: mjpeg and png are skipped)."""
    for stream in _streams(row, "video") or []:
        if str(stream.get("codec_name") or "").lower() not in ("mjpeg", "png"):
            return stream
    return None


def plugin_copies_video(stream, max_kbps=PLUGIN_MAX_BITRATE_KBPS):
    """The v2.2 decision plugin's video copy rule (canVideoCopy, main.body.js
    Path 1): H.264, 8-bit (bits_per_raw_sample), pix_fmt yuv420p, width at most
    1920, and a video bit rate at most max_bitrate. True or False when the row
    decides it; None when an input the decision needs is not in the row. Keep
    this in step with the plugin."""
    codec = str(stream.get("codec_name") or "").lower() or None
    pix = str(stream.get("pix_fmt") or "").lower() or None
    bits, width, rate = (_whole(stream.get("bits_per_raw_sample")),
                         _whole(stream.get("width")) or None, _rate(stream))
    tests = [None if codec is None else codec == "h264",
             None if bits is None else bits <= 8,
             None if pix is None else pix == "yuv420p",
             None if width is None else width <= 1920,
             None if not rate else rate <= max_kbps * 1000]
    if False in tests:
        return False
    return None if None in tests else True


def expected_work(row, census_size):
    """The work the decision plugin will do on this file and the size bounds
    of its output, as ratios of the census size: {"kind", "min", "max"}.
    video: the plugin will not copy the video (plugin_copies_video), a
    transcode (VIDEO_BOUNDS). audio: video copied, audio copied or re-encoded
    to AUDIO_BPS stereo per stream; the bounds span both, from the scan's bit
    rates and duration, +-ESTIMATE_SLACK. unknown (UNKNOWN_BOUNDS): an input
    of that decision or of the estimate is not in the row."""
    unknown = {"kind": "unknown", "min": UNKNOWN_BOUNDS[0], "max": UNKNOWN_BOUNDS[1]}
    video = plugin_video_stream(row)
    if video is None:
        return unknown
    copies = plugin_copies_video(video)
    if copies is None:
        return unknown
    if not copies:
        return {"kind": "video", "min": VIDEO_BOUNDS[0], "max": VIDEO_BOUNDS[1]}
    audio = _streams(row, "audio")
    try:
        duration = float(row.get("duration"))
    except (TypeError, ValueError):
        duration = 0.0
    rates = [_rate(s) for s in audio]
    if duration <= 0 or census_size <= 0 or None in rates:
        return unknown
    audio_in = sum(rates) * duration / 8
    audio_out = len(audio) * AUDIO_BPS * duration / 8
    copy = 1.0
    reencode = (census_size - audio_in + audio_out) / census_size
    return {"kind": "audio",
            "min": round(max(min(copy, reencode) * (1 - ESTIMATE_SLACK), VIDEO_BOUNDS[0]), 3),
            "max": round(max(copy, reencode) * (1 + ESTIMATE_SLACK), 3)}


def size_ok(census_size, new_size, work):
    return census_size > 0 and work["min"] <= new_size / census_size <= work["max"]


def verify_breach(history):
    """Stop after three consecutive failures or >5% in a full sample of 50."""
    window = history[-VERIFY_WINDOW:]
    errors = window.count("plugin-error")
    tail = history[-VERIFY_IN_A_ROW:]
    if len(tail) == VERIFY_IN_A_ROW and all(k == "plugin-error" for k in tail):
        return f"{VERIFY_IN_A_ROW} plugin failures in a row"
    if len(window) == VERIFY_WINDOW and errors / len(window) > VERIFY_MAX_SHARE:
        return (f"{errors} plugin failures in the last {len(window)} backlog files "
                f"(more than {VERIFY_MAX_SHARE:.0%})")
    return None


def new_errors(rows, seen_ms, state):
    """Error rows Tdarr wrote after seen_ms that are news: not a file of the
    open batch (its outcome), and not the row a closed batch recorded as a
    file's outcome. A later row for a file of a closed batch is news."""
    batch = open_batch(state)
    in_flight = {tdarr_id(p) for p in (batch or {}).get("files", [])}
    recorded = {tdarr_id(p): f["row_ms"] for p, f in state["files"].items()
                if f.get("batch") is not None and f.get("row_ms") is not None}
    seen_ids = set(state.get("errors_seen_ids") or [])
    return [r for r in rows if (ms(r.get("lastTranscodeDate")) > seen_ms
            or "errors_seen_ids" in state and ms(r.get("lastTranscodeDate")) == seen_ms
            and r.get("_id") not in seen_ids)
            and r.get("_id") not in in_flight
            and ms(r.get("lastTranscodeDate")) > recorded.get(r.get("_id"), -1)]


def newest(rows):
    return max([ms(r.get("lastTranscodeDate")) for r in rows] or [0])


# ---------------------------------------------------------------- reports

def gb(value):
    if abs(value) < 1e9:
        return f"{value / 1e6:,.0f} MB"
    return f"{value / 1e9:,.1f} GB"


def progress(state, entries, now):
    """Counts, bytes and the pace estimate from the state."""
    files, size = state["files"], {e["path"]: e["size"] for e in entries}
    counts = {}
    for f in files.values():
        counts[f["status"]] = counts.get(f["status"], 0) + 1
    done = [p for p, f in files.items() if f["status"] in FINISHED]
    pending = [e for e in entries if e["path"] not in files]
    queued = [p for p, f in files.items() if f["status"] == "queued"]
    done_bytes = sum(size.get(p, 0) for p in done)
    remaining_bytes = sum(e["size"] for e in pending) + sum(size.get(p, 0) for p in queued)
    first = min((b["submitted"] for b in state["batches"]), default=None)
    eta = None
    day = now - timedelta(days=1)
    if first and done_bytes and not state.get("paused"):
        elapsed = (now - datetime.fromisoformat(first)).total_seconds()
        rate = done_bytes / max(elapsed, 1)  # bytes per wall-clock second, all waits included
        eta = timedelta(seconds=remaining_bytes / rate) if remaining_bytes else timedelta(0)
    return {"total": len(entries), "total_bytes": sum(size.values()), "counts": counts,
            "done": len(done), "done_bytes": done_bytes,
            "done_day": sum(1 for p in done if files[p].get("at", "") >= day.isoformat()),
            "pending": len(pending), "queued": len(queued),
            "remaining": len(pending) + len(queued), "remaining_bytes": remaining_bytes,
            "eta": eta, "attention": [p for p, f in files.items()
                                      if f["status"] == "needs-attention"]}


def said(delta):
    hours = delta.total_seconds() / 3600
    if hours < 48:
        return f"{hours:.0f} hours"
    return f"{hours / 24:.0f} days"


def summary_text(state, entries, now):
    p = progress(state, entries, now)
    lines = [f"Processed {p['done']} of {p['total']} backlog files ({gb(p['done_bytes'])}), "
             f"{p['done_day']} in the last 24 hours",
             f"Needs attention: {len(p['attention'])}"
             + (f" ({', '.join(a.rsplit('/', 1)[-1] for a in p['attention'][:SHOWN])})"
                if p["attention"] else ""),
             f"Left to Tdarr's normal flow (changed, missing or unknown since the census): "
             f"{sum(p['counts'].get(k, 0) for k in SKIPPED)}",
             f"Remaining: {p['remaining']} files ({gb(p['remaining_bytes'])})"]
    if state["paused"]:
        lines.insert(0, f"The backlog has been paused since {state['paused']['since'][:10]}. "
                     "This count excludes new imports and separate quality checks")
    else:
        lines.append("Pace: " + (f"done in about {said(p['eta'])} at the pace so far"
                                if p["eta"] is not None else "not measured yet"))
    lines.append(f"Held imports: {len(state.get('held_imports', {}))}")
    unverified = sum(r.get("acceptance") == "unverified" for r in state["files"].values())
    if unverified:
        lines.append(f"Historical results awaiting acceptance checks: {unverified}")
    if state.get("paused_observation"):
        observed = state["paused_observation"]
        lines.append(f"Paused batch observation: {observed['batch']} at {observed['at'][:16]} UTC")
    if state.get("last_submit"):
        lines.append(f"Last batch submitted {state['last_submit'][:16]} UTC")
    if state.get("last_run"):
        lines.append(f"Last run: {state['last_run']['did']}")
    successes = [r["at"] for r in state["files"].values()
                 if r.get("status") == "ok" and isinstance(r.get("at"), str)]
    lines.append("Last recorded success: " + (max(successes)[:16] + " UTC" if successes else "none"))
    categories = {}
    for r in state["files"].values():
        if r.get("status") in STOPPED and isinstance(r.get("reason"), str):
            category, _ = result_category(r["reason"])
            categories[category] = categories.get(category, 0) + 1
    if categories:
        lines.append("Held failure categories: " + ", ".join(
            f"{k} {v}" for k, v in sorted(categories.items())))
    retry = state.get("tdarr_read_retry")
    if retry:
        try:
            eligible = datetime.fromtimestamp(retry["eligible_at"], timezone.utc)
            lines.append(f"Read retries: {retry['attempt']}, next eligible {eligible:%Y-%m-%d %H:%M} UTC")
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            lines.append("Read retry timing unavailable")
    else:
        lines.append("Read retries pending: 0")
    lines.append("Acquisitions, remuxes and encodes: no verified counters available")
    return ". ".join(line.rstrip(".") for line in lines) + "."


def summary_due(state, local):
    return local.hour >= SUMMARY_HOUR and state.get("summary_date") != local.date().isoformat()


def status_text(state, entries, now):
    p = progress(state, entries, now)
    lines = [f"backlog: {p['total']} files, {gb(p['total_bytes'])}",
             f"processed: {p['done']} ({gb(p['done_bytes'])}), {p['done_day']} in 24 h"
             + "".join(f"; {k} {v}" for k, v in sorted(p["counts"].items())),
             f"remaining: {p['remaining']} ({gb(p['remaining_bytes'])}), pending {p['pending']}",
             "pace: " + (f"about {said(p['eta'])} to go" if p["eta"] is not None
                         else "not measured yet"),
             f"next batch: {state.get('rollout', {}).get('tier', 1)} files (clean streak {state['streak']})"]
    batch = open_batch(state)
    if batch:
        lines.append(f"in flight: batch {batch['n']}, {len(batch['files'])} files, "
                     f"{len(batch['outcomes'])} done, submitted {batch['submitted'][:16]}")
    lines.append("paused: " + (f"since {state['paused']['since'][:16]} by "
                               f"{state['paused'].get('by', 'controller')}: "
                               f"{state['paused']['reason']}" if state["paused"] else "no"))
    for extra in (state["paused"] or {}).get("also", []):
        lines.append(f"  also: {extra}")
    for path in p["attention"]:
        lines.append(f"needs attention: {path}: {state['files'][path].get('reason', '')}")
    if state["outbox"]:
        lines.append(f"mail waiting to be sent: {len(state['outbox'])}")
    unverified = sum(r.get("acceptance") == "unverified" for r in state["files"].values())
    if unverified:
        lines.append(f"historical results awaiting acceptance checks: {unverified}")
    if state.get("last_run"):
        lines.append(f"last run: {state['last_run']['at'][:16]}: {state['last_run']['did']}")
    return "\n".join(lines)
