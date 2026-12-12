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

import json
import re
from datetime import datetime, time, timedelta, timezone

STATE_VERSION = 1

# The census line class that is backlog; `faststart` files are already fine.
BACKLOG_CLASS = "mdat_first"
SHARE_ROOT = "/volume1/video/"  # the share on mother (stat, the NAS side)
TDARR_ROOT = "/media/"  # the same share as the Tdarr server sees it (its file IDs)

# Stop gates. Skipping is silent; only pauses mail.
QUIET_START = time(4, 0)  # Tdarr self-update ~05:04, homes snapshot 06:00,
QUIET_END = time(6, 30)  # DSM updates Monday 04:00: never submit in between
MAX_LOAD5 = 4.0  # NAS 5-minute load
MIN_FREE_BYTES = 1_500_000_000_000  # free space on /volume1
MAX_CACHE_BYTES = 150_000_000_000  # /volume1/video/tdarr-cache
# A batch must end before QUIET_START. The estimate is the worst measured case,
# audio re-encode at 9x realtime with one job at a time (remux is ~55 s/GB).
SECONDS_PER_GB = 300

# Batches.
FIRST_BATCH = 5
MAX_BATCH = 25
GROW_AFTER = 100  # clean files in a row until the batch reaches MAX_BATCH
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

# Outcomes. Tdarr writes an error reason as "<plugin Name>: <message>". An
# error from our plugins' own checks is about the file: it needs attention.
# The same prefix on a failure of Tdarr, Node or the disk is not: it pauses.
PLUGIN_MARKS = ("H264 QSV 8-bit AAC Direct Play", "Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay",
                "Verify_Output", "Verify transcode output before replacement", "verifier")
INFRA_MARKS = ("failed to install", "cannot find module", "no such file or directory",
               "enoent", "enospc", "eacces", "eperm", "emfile", "econnreset", "etimedout",
               "out of memory", "sigkill", "sigsegv", "sigterm", "killed",
               "worker died", "worker crashed", "ffprobe could not run")
VERIFY_WINDOW = 50
VERIFY_MAX_SHARE = 0.05
VERIFY_IN_A_ROW = 3
SIZE_MIN, SIZE_MAX = 0.9, 1.1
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
    """[{path, size, mtime}] in census order for every backlog line. Raises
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
            if path in seen:
                raise ValueError(f"duplicate path {path!r}")
        except (ValueError, KeyError, AttributeError, TypeError) as e:
            bad.append(f"line {number}: {e}")
            continue
        seen.add(path)
        entries.append({"path": path, "size": size, "mtime": float(mtime)})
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
    (size, mtime seconds) from the NAS, or None when the file is gone."""
    if stat is None:
        return "missing"
    size, mtime = stat
    if size != entry["size"] or abs(int(mtime) - int(entry["mtime"])) > 1:
        return "changed"
    return None


# ---------------------------------------------------------------- state

def fresh_state():
    return {"version": STATE_VERSION, "files": {}, "batches": [], "history": [],
            "streak": 0, "paused": None, "errors_seen_ms": None, "outbox": [],
            "summary_date": None, "last_run": None, "resumes": []}


SHAPE = {"version": int, "files": dict, "batches": list, "history": list, "streak": int,
         "outbox": list, "resumes": list}


def check_state(data):
    """data when it has the state's shape; ValueError otherwise."""
    if not isinstance(data, dict):
        raise ValueError("the state is not an object")
    for key, kind in SHAPE.items():
        if not isinstance(data.get(key), kind):
            raise ValueError(f"state field {key!r} is missing or not a {kind.__name__}")
    if data["version"] != STATE_VERSION:
        raise ValueError(f"state version {data['version']}, expected {STATE_VERSION}")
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
    if data.get("paused") and not isinstance(data["paused"].get("reason"), str):
        raise ValueError("the pause has no reason")
    return data


def open_batch(state):
    for batch in state["batches"]:
        if not batch.get("closed"):
            return batch
    return None


def pause_mail_key(since):
    return f"tdarr-backlog-pause-{int(datetime.fromisoformat(since).timestamp())}"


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
            "key": pause_mail_key(since)}


def resume(state, now):
    """Clear the pause. False when it was not paused."""
    if not state["paused"]:
        return False
    state["resumes"].append({"at": now.isoformat(), "was": state["paused"]})
    state["paused"] = None
    state["streak"] = 0  # back to small batches after any stop
    # Error rows written during the pause are not news: the next run takes a
    # new baseline instead of pausing again on them.
    state["errors_seen_ms"] = None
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


def estimate_seconds(total_bytes):
    return total_bytes / 1e9 * SECONDS_PER_GB


def tdarr_busy(tdarr, node_name):
    """Why Tdarr has other work (normal imports go first), or None."""
    reasons = []
    queued = int((tdarr.get("queue") or {}).get("totalCount") or 0)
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
    if not any(n.get("nodeName") == node_name for n in (tdarr.get("nodes") or {}).values()):
        reasons.append(f"Tdarr node {node_name} is not connected")
    return reasons


def parse_mother(sections):
    """The NAS facts from the gate script's @@sections; a value that cannot be
    read is None, and a None blocks the batch (fail closed)."""
    facts = {"load5": None, "free_bytes": None, "cache_bytes": None,
             "snapshots": None, "playing": None}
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
    return facts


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
    Jellyfin process itself must have been read (`@@fdok <read> <root read>`)
    and the container must mount the video share somewhere (`@@mounts`)."""
    state = (sections.get("jellyfin") or [""])[0].split()
    if not state or state[0] not in ("true", "false") or "end" not in sections:
        return None
    if state[0] == "false":
        return 0
    fdok = (sections.get("fdok") or [""])[0].split()
    if len(fdok) != 2 or fdok[1] != "1" or "media" not in sections \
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
    return reasons + list(busy)


def nas_gates(facts):
    """The reasons read on mother; None facts (no answer) is one reason."""
    if facts is None:
        return ["cannot read the NAS"]
    reasons = []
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
    return reasons


# ---------------------------------------------------------------- batches

def batch_size(streak):
    """FIRST_BATCH, growing with the clean streak to MAX_BATCH at GROW_AFTER."""
    grown = (MAX_BATCH - FIRST_BATCH) * min(max(streak, 0), GROW_AFTER) // GROW_AFTER
    return FIRST_BATCH + grown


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


def classify(row, submitted_ms, seen_queued=False):
    """(kind, reason) of one batch file's Tdarr row: pending, ok, not-required,
    plugin-error, error or gone (Tdarr no longer has the file). A row ends the
    file when Tdarr wrote it after the submit, or when the controller saw the
    file Queued after the submit and it no longer is (a decision Tdarr wrote
    without a new lastTranscodeDate)."""
    if not row:
        return "gone", "Tdarr has no row for the file"
    decision = row.get("TranscodeDecisionMaker") or ""
    if decision == "Queued":
        return "pending", ""
    if ms(row.get("lastTranscodeDate")) < submitted_ms - SUBMIT_SLACK_MS and not seen_queued:
        return "pending", ""
    if decision in DONE:
        return DONE[decision], ""
    if decision in ERRORED:
        reason = str(row.get("transcodeErrorReason") or decision)
        return ("plugin-error" if plugin_error(reason) else "error"), reason
    return "pending", ""


def plugin_error(reason):
    """True when an error reason comes from our decision or verifier plugin's
    own checks of the file, not from Tdarr, Node, ffmpeg or the disk failing
    under it (a dependency install, a crash, a missing file)."""
    text = str(reason or "")
    lower = text.lower()
    return any(m.lower() in lower for m in PLUGIN_MARKS) \
        and not any(m in lower for m in INFRA_MARKS)


def size_ok(census_size, new_size):
    return census_size > 0 and SIZE_MIN <= new_size / census_size <= SIZE_MAX


def verify_breach(history):
    """Why the plugin errors (decision or verifier) are too many, or None. The
    share is over the last VERIFY_WINDOW backlog outcomes, or over all of them
    while there are fewer: an early plugin error pauses, which is the point of
    measuring."""
    window = history[-VERIFY_WINDOW:]
    errors = window.count("plugin-error")
    tail = history[-VERIFY_IN_A_ROW:]
    if len(tail) == VERIFY_IN_A_ROW and all(k == "plugin-error" for k in tail):
        return f"{VERIFY_IN_A_ROW} plugin failures in a row"
    if window and errors / len(window) > VERIFY_MAX_SHARE:
        return (f"{errors} plugin failures in the last {len(window)} backlog files "
                f"(more than {VERIFY_MAX_SHARE:.0%})")
    return None


def new_errors(rows, seen_ms, batch_ids):
    """Error rows Tdarr wrote after seen_ms for files outside the open batch."""
    return [r for r in rows if ms(r.get("lastTranscodeDate")) > seen_ms
            and r.get("_id") not in batch_ids]


def newest(rows):
    return max([ms(r.get("lastTranscodeDate")) for r in rows] or [0])


def submitted_ids(state):
    """Tdarr IDs of every file the controller ever submitted: their errors are
    batch outcomes (or needs-attention files Tdarr retried), not news."""
    return {tdarr_id(p) for p, f in state["files"].items() if f.get("batch") is not None}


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
    if first and done_bytes:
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
             f"Remaining: {p['remaining']} files ({gb(p['remaining_bytes'])})",
             "Pace: " + (f"done in about {said(p['eta'])} at the pace so far"
                         if p["eta"] is not None else "not measured yet")]
    if state["paused"]:
        lines.append(f"Paused since {state['paused']['since'][:16]}: {state['paused']['reason']}")
    if state.get("last_submit"):
        lines.append(f"Last batch submitted {state['last_submit'][:16]} UTC")
    if state.get("last_run"):
        lines.append(f"Last run: {state['last_run']['did']}")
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
             f"next batch: {batch_size(state['streak'])} files (clean streak {state['streak']})"]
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
    if state.get("last_run"):
        lines.append(f"last run: {state['last_run']['at'][:16]}: {state['last_run']['did']}")
    return "\n".join(lines)
