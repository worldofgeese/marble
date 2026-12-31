#!/usr/bin/env python3
"""Watch Tdarr, its node, Jellyfin's transcode space and the NAS (bead
home-manager-zv28.10), and record or escalate each finding.

The tdarr-watch order runs this every 15 minutes, with no model. Each run reads
three sources, all read-only:

- the Tdarr server's API on mother (http://192.168.99.200:8265, no auth),
- loving-kypris over `ssh host`: the tdarr-node log,
- mother over `ssh mother`: Jellyfin's /transcode, the NAS's /volume1 and the
  Tdarr drift check (tdarr/drift-check.py from kypris/mother-stack).

Each check is a small function in CHECKS. It reads what the sources returned
and gives back findings: an id, a title and a text. A finding that lasts is an
episode. Safety gates alert on first observation. Other episodes open after
CONFIRM runs in a row find them (so the 05:04 Tdarr
self-update, the node's midnight image update or a container restart do not
page). Only a successful delivery or durable local record advances the cursor.
A confirmed recovery is recorded locally. An ongoing operational delay can
still escalate; an unknown error or protection failure is not routine.

A source that does not answer, exits non-zero (a host-side timeout is 124) or
cuts its output short is its own episode, and the checks that need it are
skipped. A check that misses a section it needs is skipped too. A skipped
check leaves its open episodes as they were, so an outage is never read as a
recovery.

To add a check, write a function of (data, state, now) that returns findings
(or raises Missing when its input is not there) and add it to CHECKS with the
sources it needs.

`--dry-run` reads everything, prints the mails it would send and writes nothing.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parent / "steps"))
from workflows import budget, deadline, run, time_left  # noqa: E402
from _common import clip, host_command, sentences  # noqa: E402
from marble_core.adapters.gc_mail import producer_notice  # noqa: E402
from marble_core.domain.attention import TDARR_URGENT, tdarr_episode, tdarr_errors  # noqa: E402

TDARR = os.environ.get("MARBLE_TDARR_URL") or "http://192.168.99.200:8265"
NODE_NAME = "LovingKypris"
# Qualification permits one conversion at a time. Zero workers is a valid
# drained state. Worker limits are also checked when a node re-registers.
WORKER_CAPS = {"healthcheckcpu": 0, "healthcheckgpu": 0,
               "transcodecpu": 1, "transcodegpu": 1}
WORKER_NO_PROGRESS = timedelta(hours=1)  # percentage unchanged this long
WORKER_STALE = timedelta(minutes=30)  # statusTs older than this
STAGED_MAX_AGE = timedelta(hours=2)
NODE_STALE = timedelta(minutes=5)
QUEUE_STALL = timedelta(hours=2)
PLUGINS_STALE = timedelta(hours=3)
TRANSCODE_FULL_PCT = 80
NAS_FREE_MIN_PCT = 10
ERROR_ROWS = 10  # the newest error rows read each run, to name new messages
SHOWN = 5  # error messages or log lines named in one mail
CONFIRM = 2  # runs in a row that open an episode, and clean runs that end it

# StagedJSONDB holds every job in flight (status "processing", "queued:..."),
# not only files waiting for a person. These are the statuses of a held job
# whose transcode is done: the Tdarr 3.12 UI offers Accept for the first two
# and Reviewed for the third (public/static/js/main.*.js, renderActions).
WAITING = {"transcodeSuccess": "transcoded", "conditionsMet": "meets the conditions",
           "requireReview": "needs review"}

NODE_LOG = "/app/logs/Tdarr_Node_Log.txt"  # rotated by rename at 10 MiB to .txt.1
BAD_LOG = "Failed to install|pnpm add|EEXIST|ENOENT"
PLUGINS_DONE = "Finished downloading plugins"
DOCKER_DIR = "/volume1/homes/taohansen/docker"  # kypris/mother-stack on mother
DRIFT_TIMEOUT = 60
DRIFT_LINES = 6  # report lines named in a drift mail

# The run fits the order's 180 s (less the 10 s deadline margin). The sources
# run one after the other; each gets its weight's share of what is left after
# MAIL_RESERVE (time the mails keep), at most its cap, so a slow Tdarr cannot
# starve the ssh calls. Mother's share holds the drift check's 60 s.
ORDER_TIMEOUT = 240  # orders/tdarr-watch.toml timeout
HTTP_TIMEOUT = 10
MAIL_TIMEOUT = 20
MAIL_RESERVE = 40
MIN_SHARE = 5  # below this a source is skipped for the run, not called down
SHARES = (("tdarr", 1, 25), ("kypris", 1, 25), ("mother", 3, 80),
          ("runtime", 3, 55))  # weight, cap (s)
REMOTE_MARGIN = 5  # the remote timeout ends this long before the local one

# /srv/marble is the openclaw_marble_work volume: it outlives the container and
# sits outside the city tree that city-apply rewrites.
STATE = Path(os.environ.get("MARBLE_TDARR_STATE") or "/srv/marble/state/tdarr-watch.json")
STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)")
GREP_B = re.compile(r"^(\d+):(.*)$")  # grep -b: "<byte offset>:<line>"


class Unreachable(Exception):
    """A source did not answer, or did not answer whole."""


class NeedsAuth(Unreachable):
    """The Tdarr API asked for credentials."""


class Missing(Exception):
    """A check's input is not in what the source returned: skip the check."""


class Finding:
    def __init__(self, id, title, text, event=False, key=None, commit=None, kind="exception"):
        self.kind = kind
        self.id, self.title, self.text, self.event, self.key = id, title, text, event, key
        self.commit = commit  # run once the mail went


# ---------------------------------------------------------------- sources

def http(path, payload=None, end=None):
    """One Tdarr API call, cut to the source's share (end, monotonic)."""
    timeout = HTTP_TIMEOUT
    if end is not None:
        left = end - time.monotonic()
        if left < 1:
            raise Unreachable(f"{path}: no time left in this source's share")
        timeout = min(timeout, left)
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(TDARR + path, data=data,
                                     headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=budget(timeout)) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise NeedsAuth(f"{path}: HTTP {e.code}") from e
        raise Unreachable(f"{path}: HTTP {e.code}") from e
    except (OSError, ValueError) as e:  # URLError, timeouts and bad JSON
        raise Unreachable(f"{path}: {e}") from e


def fetch_tdarr(limit):
    """Everything the checks read from the Tdarr server. The table numbers, from
    the live server (3.12): table1 is the transcode queue, table2 transcode
    success or not required, table3 transcode errors, table6 health errors."""
    end = time.monotonic() + limit

    def crud(collection, mode, doc=None):
        data = {"collection": collection, "mode": mode}
        if doc:
            data["docID"] = doc
        return http("/api/v2/cruddb", {"data": data}, end)

    def table(name, sort, size):
        """The newest rows of one status table (the one the Tdarr UI pages)."""
        return http("/api/v2/client/status-tables", {"data": {
            "start": 0, "pageSize": size, "filters": [],
            "sorts": [{"id": sort, "desc": True}], "opts": {"table": name}}}, end) or {}

    http("/api/v2/status", end=end)
    staged = crud("StagedJSONDB", "getAll") or []
    found = {
        "stats": crud("StatisticsJSONDB", "getById", "statistics") or {},
        "staged": staged,
        "nodes": http("/api/v2/get-nodes", end=end) or {},
        "done": table("table2", "lastTranscodeDate", 1).get("array") or [],
        "transcode_errors": table("table3", "lastTranscodeDate", ERROR_ROWS).get("array") or [],
        "health_errors": table("table6", "lastHealthCheckDate", ERROR_ROWS).get("array") or [],
        "auto_accept": None,
    }
    # Keep only the boolean. An absent setting is unknown and must not be
    # interpreted as proof that automatic acceptance is disabled.
    settings = crud("SettingsGlobalJSONDB", "getById", "globalsettings") or {}
    value = settings.get("autoAcceptTranscodes")
    found["auto_accept"] = value if isinstance(value, bool) else None
    found["stage_limit"] = settings.get("stagedFileLimit")
    return found


def ssh(host, script, limit):
    """sections() of script run on host under timeout(1), the ssh call itself
    cut to limit. Anything but a whole answer is Unreachable."""
    try:
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host,
                              host_command(script, max(limit - REMOTE_MARGIN, 1))],
                             stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=budget(limit))
    except subprocess.TimeoutExpired as e:
        raise Unreachable(f"ssh {host}: no answer within {e.timeout:.0f} s") from e
    err = (out.stderr.strip().splitlines() or [""])[-1]
    if out.returncode == 124:
        raise Unreachable(f"ssh {host}: the command ran out of time on the host (exit 124)")
    if out.returncode == 255:  # ssh's own failure: the host did not let us in
        raise Unreachable(f"ssh {host}: {err or 'exit 255'}")
    if out.returncode:
        raise Unreachable(f"ssh {host}: exit {out.returncode}" + (f": {err}" if err else ""))
    found = sections(out.stdout)
    if "end" not in found:
        raise Unreachable(f"ssh {host}: the answer was cut short")
    return found


def sections(text):
    """{name: [lines]} from output cut by `@@name` lines."""
    found, current = {}, None
    for line in text.splitlines():
        if line.startswith("@@"):
            current = found.setdefault(line[2:].strip(), [])
        elif current is not None:
            current.append(line)
    return found


def fetch_kypris(limit):
    """The node log's bad lines (with byte offsets) and last plugin download,
    by the node's own clock (the log has local times with no zone), the log
    files' identity."""
    node = (f"echo @@now; date +%Y-%m-%dT%H:%M:%S; "
            f"echo @@stat; stat -c '%i %s' {NODE_LOG}; "
            f"echo @@stat1; stat -c '%i %s' {NODE_LOG}.1 2>/dev/null; "
            f"echo @@bad; grep -bE '{BAD_LOG}' {NODE_LOG} | tail -n 200; "
            f"echo @@bad1; grep -bE '{BAD_LOG}' {NODE_LOG}.1 2>/dev/null | tail -n 200; "
            f"echo @@plugins; cat {NODE_LOG}.1 {NODE_LOG} 2>/dev/null "
            f"| grep -F '{PLUGINS_DONE}' | tail -n 1")
    script = (f"podman exec tdarr-node sh -c \"{node}\"; echo @@node-rc; echo $?; echo @@end")
    return ssh("host", script, limit)


def fetch_mother(limit):
    drift = max(min(DRIFT_TIMEOUT, int(limit - REMOTE_MARGIN - 10)), 0)
    if drift >= 10:
        check = (f"if [ -f {DOCKER_DIR}/tdarr/drift-check.py ]; then "
                 f"out=$(cd {DOCKER_DIR} && timeout {drift} python3 tdarr/drift-check.py "
                 f"--node-ssh \"\" 2>&1); rc=$?; "
                 # the report ends at the first blank line; the JSON after it is not read
                 f"echo @@drift-rc; echo $rc; echo @@drift; "
                 f"printf '%s\\n' \"$out\" | sed -n '1,/^$/p' | head -n 40; "
                 f"else echo @@drift-rc; echo missing; fi; ")
    else:
        check = "echo @@drift-rc; echo skipped; "
    return ssh("mother", "echo @@transcode; "
                         "sudo -n /usr/local/bin/docker exec jellyfin df -P /transcode; "
                         "echo @@nas; df -P /volume1; " + check + "echo @@end", limit)


def fetch_runtime(limit):
    """Run the read-only host probe and read the local controller timestamp."""
    source = Path(__file__).with_name("tdarr-runtime-probe.py").read_bytes()
    try:
        result = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                 "host", "python3", "-B", "-", "--host"], input=source,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                                timeout=budget(limit))
        data = json.loads(result.stdout)
        path = Path(os.environ.get("MARBLE_TDARR_BACKLOG_STATE") or "/srv/marble/state/tdarr-backlog")
        state = json.loads((path / "state.json").read_text())
        data["controller_at"] = state["last_run"]["at"]
        data["paused"] = bool(state.get("paused"))
        commission = STATE.with_name("tdarr-import-commission.json")
        if commission.is_file():
            data["route_held"] = json.loads(commission.read_text()).get("route_held") is True
        return data
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise Unreachable("runtime health evidence is incomplete") from None


SOURCES = {"tdarr": fetch_tdarr, "kypris": fetch_kypris, "mother": fetch_mother,
           "runtime": fetch_runtime}
SOURCE_NAMES = {"tdarr": "the Tdarr server on mother", "kypris": "loving-kypris",
                "mother": "mother", "runtime": "the Tdarr runtime health probe"}


# ---------------------------------------------------------------- helpers

def ms_time(value):
    """A Tdarr time (milliseconds, or seconds from some fields) as a UTC datetime."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)


def log_time(text):
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def aware(text):
    """An ISO time with a zone from the state, or None."""
    value = log_time(text) if isinstance(text, str) else None
    return value if value is not None and value.tzinfo is not None else None


def said(age):
    minutes = int(age.total_seconds() // 60)
    if minutes < 120:
        return plural(max(minutes, 1), "minute")
    if minutes < 48 * 60:
        return plural(minutes // 60, "hour")
    return plural(minutes // (24 * 60), "day")


def plural(count, unit):
    return f"{count} {unit}" + ("" if count == 1 else "s")


def need(found, name):
    """The lines of one section a check cannot do without."""
    if name not in found:
        raise Missing(f"no @@{name} section")
    return found[name]


def first(lines):
    return (lines[0] if lines else "").strip()


def df(lines):
    """(percent used, percent free) from `df -P` output, or None."""
    for line in reversed(lines or []):
        parts = line.split()
        if len(parts) >= 5 and parts[1].isdigit() and parts[3].isdigit():
            size, avail = int(parts[1]), int(parts[3])
            if size:
                return int(parts[4].rstrip("%")), 100 * avail / size
    return None


def messages(rows, field, since_ms):
    """The new rows' error messages, the most frequent first, as sentences."""
    counts = {}
    for row in rows:
        if (row.get(field) or 0) <= since_ms:
            continue
        reason = row.get("transcodeErrorReason") or row.get("healthCheckErrorReason") \
            or row.get("errorMessage") or "no message recorded"
        name = Path(str(row.get("file") or row.get("_id") or "?")).name
        counts.setdefault(clip(reason, 160), []).append(name)
    return [f"{reason} ({clip(', '.join(files[:2]), 120)}"
            + (f" and {len(files) - 2} more" if len(files) > 2 else "") + ")"
            for reason, files in sorted(counts.items(), key=lambda kv: -len(kv[1]))][:SHOWN]


def waiting(entry):
    return isinstance(entry, dict) and entry.get("status") in WAITING


def progress(data, state, now):
    """[(id, label, worker, moved, advancing)] for every worker, worked out once
    per run: moved is when its percentage last changed, advancing whether its
    percentage or statusTs moved since the last run (on first sight: whether
    its statusTs is fresh). Saves what it saw in state["workers"]."""
    tdarr = data["tdarr"]
    if "_progress" in tdarr:
        return tdarr["_progress"]
    saved, seen, rows = state.get("workers") or {}, {}, []
    for node in tdarr["nodes"].values():
        for wid, worker in (node.get("workers") or {}).items():
            label = clip(f"{node.get('nodeName')} worker {wid}", 80)
            file = str(worker.get("file") or "")
            pct, ts = worker.get("percentage"), worker.get("statusTs")
            old = saved.get(wid)
            if old and old.get("file") != file:
                old = None  # a new file on the same worker
            fresh = bool(ms_time(ts)) and now - ms_time(ts) <= WORKER_STALE
            if old is None:
                moved, advancing = now, fresh
            else:
                moved = aware(old.get("moved")) or now
                if pct != old.get("percentage"):
                    moved = now
                newer = isinstance(ts, (int, float)) and ts > (old.get("statusTs") or 0)
                advancing = pct != old.get("percentage") or (newer and fresh)
            seen[wid] = {"file": file, "percentage": pct, "statusTs": ts,
                         "moved": moved.isoformat()}
            rows.append((wid, label, worker, moved, advancing))
    state["workers"] = seen
    tdarr["_progress"] = rows
    return rows


# ---------------------------------------------------------------- checks

ERROR_KINDS = (("transcode", "table3Count", "transcode_errors", "lastTranscodeDate"),
               ("health", "table6Count", "health_errors", "lastHealthCheckDate"))


def check_errors(data, state, now):
    """Error counts above the saved baseline, with the new messages. The first
    run saves the counts and records one summary. A rise advances the baseline
    only after recording or delivering it, so failures retry next run."""
    tdarr, first_run = data["tdarr"], "errors" not in state
    saved, found, summary, pending = state.get("errors") or {}, [], [], {}
    for kind, count_field, rows_field, date_field in ERROR_KINDS:
        count = int(tdarr["stats"].get(count_field) or 0)
        rows = tdarr[rows_field]
        newest = max([r.get(date_field) or 0 for r in rows] or [0])
        base = saved.get(kind) or {"count": count, "newest": newest}
        mark = {"count": count, "newest": max(newest, base["newest"])}
        if first_run:
            summary.append(f"{plural(count, kind + ' error')} now")
            summary += messages(rows, date_field, 0)[:2] if count else []
            pending[kind] = mark
        elif count > base["count"]:
            new = messages(rows, date_field, base["newest"])
            found.append(Finding(
                f"{kind}-errors", f"{kind} errors rose",
                sentences([f"Tdarr has {plural(count - base['count'], 'new ' + kind + ' error')}"
                           f", {count} in all"] + (new or ["The new rows do not show yet"])),
                event=True, key=f"tdarr-{kind}-errors-{count}-{int(newest)}",
                kind=tdarr_errors(kind, count - base["count"],
                                  [r for r in rows if (r.get(date_field) or 0) > base["newest"]],
                                  tdarr.get("auto_accept") is False and str(tdarr.get("stage_limit")) == "1"),
                commit=lambda kind=kind, mark=mark: state.setdefault("errors", {})
                .__setitem__(kind, mark)))
        else:
            saved[kind] = mark
    if first_run:
        def saved_baseline() -> None:
            state["errors"] = pending
            state.pop("lost_baseline", None)

        lost = state.get("lost_baseline")
        found.append(Finding("baseline", "error baseline lost" if lost else "watch started",
                             sentences(["Tdarr could not recover its previous error counts" if lost else
                                        "The Tdarr watch started and saved these counts"] + summary),
                             event=True, key=f"tdarr-baseline-{int(now.timestamp())}",
                             kind="exception" if lost else "tdarr-baseline",
                             commit=saved_baseline))
    else:
        state["errors"] = saved
    return found


def check_workers(data, state, now):
    """A worker whose percentage stopped moving or that stopped reporting, a
    staged file waiting too long for a person, or one waiting while Tdarr
    accepts transcodes by itself. Elapsed time alone is no problem: a slow
    transcode that keeps moving runs as long as it needs."""
    tdarr, found = data["tdarr"], []
    for wid, label, worker, moved, _ in progress(data, state, now):
        file = Path(str(worker.get("file") or "")).name
        on = f", on {clip(file, 100)}" if file else ""
        if now - moved > WORKER_NO_PROGRESS:
            found.append(Finding(f"worker-stuck-{wid}", "worker making no progress", sentences([
                f"{label} has stayed at {worker.get('percentage')}% for {said(now - moved)}{on}",
                f"The limit is {said(WORKER_NO_PROGRESS)}"])))
        status = ms_time(worker.get("statusTs"))
        if status and now - status > WORKER_STALE:
            found.append(Finding(f"worker-stale-{wid}", "worker stopped reporting", sentences([
                f"{label} has sent no status for {said(now - status)}{on}",
                f"The limit is {said(WORKER_STALE)}"])))
    seen = state.setdefault("staged_seen", {})
    staged = {str(e.get("_id") or i): e for i, e in enumerate(tdarr["staged"]) if waiting(e)}
    for sid in staged:
        seen.setdefault(sid, now.isoformat())
    for sid in list(seen):
        if sid not in staged:
            del seen[sid]
    old = []
    for sid, entry in staged.items():
        # The wait starts when the job was first seen waiting; `start` (when
        # the job started) only bounds it, since a long transcode is no wait.
        since = max(filter(None, [ms_time(entry.get("start")), aware(seen[sid])]))
        if now - since > STAGED_MAX_AGE:
            old.append(f"{clip(Path(sid).name, 100)} ({WAITING[entry['status']]}) "
                       f"has waited {said(now - since)}")
    if old:
        found.append(Finding("staged-old", "staged file waiting", sentences(
            [f"{plural(len(old), 'staged file')} waited more than {said(STAGED_MAX_AGE)} "
             f"for review"] + old[:SHOWN])))
    if staged and tdarr["auto_accept"]:
        found.append(Finding("staged-autoaccept", "staged file while auto-accept is on", sentences([
            f"{plural(len(staged), 'finished file')} "
            f"{'waits' if len(staged) == 1 else 'wait'} in staging for a person "
            f"while the global setting autoAcceptTranscodes is on",
            "Tdarr should have accepted them by itself"])))
    return found


def check_node(data, state, now):
    """The node is registered, seen in the last minutes, and keeps its limits."""
    nodes = [n for n in data["tdarr"]["nodes"].values() if n.get("nodeName") == NODE_NAME]
    if not nodes:
        return [Finding("node-missing", "node missing", sentences([
            f"The Tdarr server has no node named {NODE_NAME}",
            "Check the tdarr-node container on loving-kypris"]))]
    node, found = nodes[0], []
    seen = ms_time(node.get("lastSeenTime"))
    if not seen or now - seen > NODE_STALE:
        found.append(Finding("node-stale", "node not seen", sentences([
            f"The Tdarr server last saw {NODE_NAME} "
            + (f"{said(now - seen)} ago" if seen else "never"),
            f"The limit is {said(NODE_STALE)}"])))
    limits = node.get("workerLimits") or {}
    wrong = [f"{k} is {limits.get(k)}, expected {'0' if cap == 0 else '0 or 1'}"
             for k, cap in WORKER_CAPS.items()
             if type(limits.get(k)) is not int or not 0 <= limits[k] <= cap]
    if not wrong and limits["transcodecpu"] + limits["transcodegpu"] > 1:
        wrong.append("More than one conversion worker is enabled")
    if wrong:
        found.append(Finding("node-limits", "node worker limits changed", sentences(
            [f"{NODE_NAME} has other worker limits than expected"] + wrong)))
    return found


def check_queue(data, state, now):
    """Files are queued, nothing finished for a while, and no worker moves. A
    backlog of thousands that workers keep working through is normal."""
    tdarr = data["tdarr"]
    queued = int(tdarr["stats"].get("table1Count") or 0)
    if any(advancing for *_, advancing in progress(data, state, now)):
        return []
    last = max([ms_time(r.get("lastTranscodeDate")) for r in tdarr["done"]
                if ms_time(r.get("lastTranscodeDate"))] or [None], default=None)
    if queued and (last is None or now - last > QUEUE_STALL):
        return [Finding("queue-stalled", "queue stalled", sentences([
            f"{plural(queued, 'file')} {'waits' if queued == 1 else 'wait'} in the transcode queue",
            f"The last file finished {said(now - last)} ago" if last
            else "No finished file is recorded",
            "No worker is making progress",
            f"The limit is {said(QUEUE_STALL)}"]))]
    return []


def stat(lines):
    """(inode, size) from `stat -c '%i %s'`, or None."""
    parts = first(lines).split()
    return (int(parts[0]), int(parts[1])) if len(parts) == 2 and all(
        p.isdigit() for p in parts) else None


def offsets(lines):
    """[(byte offset, line)] of `grep -b` output, stamped lines only."""
    found = []
    for line in lines or []:
        m = GREP_B.match(line)
        if m and STAMP.match(m.group(2)):
            found.append((int(m.group(1)), m.group(2)))
    return found


def check_node_log(data, state, now):
    """New plugin-install failures in the node log, or no plugin download lately.
    Lines are new by byte offset in the same file (inode); after a rotation
    the rest of the rotated file (.txt.1) and the whole new one count."""
    kypris, found = data["kypris"], []
    rc = first(need(kypris, "node-rc"))
    if rc != "0":
        return [Finding("node-log-unreadable", "node log unreadable", sentences([
            "The watch cannot read the tdarr-node log on loving-kypris",
            f"podman exec tdarr-node exited {clip(rc or '?', 20)}",
            "The tdarr-node container may be stopped"]))]
    clock = log_time(first(need(kypris, "now")))
    log = stat(need(kypris, "stat"))
    if clock is None or log is None:
        raise Missing("no node clock or log file identity")
    bad, rotated = offsets(need(kypris, "bad")), stat(kypris.get("stat1"))
    saved = state.get("node_log")
    mark = {"inode": log[0], "size": log[1], "offset": bad[-1][0] if bad else -1}
    if saved is None:
        new = []  # the first run only saves where the log is
    elif saved["inode"] == log[0] and log[1] >= saved["size"]:
        new = [b for b in bad if b[0] > saved["offset"]]
    elif rotated and rotated[0] == saved["inode"]:
        new = [b for b in offsets(kypris.get("bad1")) if b[0] > saved["offset"]] + bad
    else:  # rotated twice, or truncated: all of the current file is new
        new = bad
    if new:
        found.append(Finding(
            "node-log-errors", "node log errors", sentences(
                [f"The tdarr-node log has {plural(len(new), 'new error line')}"]
                + [clip(line, 200) for _, line in new[-SHOWN:]]),
            event=True, key=f"tdarr-node-log-{log[0]}-{new[-1][0]}",
            commit=lambda: state.__setitem__("node_log", mark)))
    else:
        state["node_log"] = mark
    plugins = first(kypris.get("plugins"))
    last = log_time(STAMP.match(plugins).group(1)) if STAMP.match(plugins) else None
    # No line in either log file (20 MiB of log) is unknown, not a finding.
    if last is not None and clock - last > PLUGINS_STALE:
        found.append(Finding("node-plugins", "node plugins not updated", sentences([
            f"The tdarr-node last finished downloading plugins {said(clock - last)} ago",
            f"The limit is {said(PLUGINS_STALE)}"])))
    return found


def check_space(data, state, now):
    """Jellyfin's transcode space and the NAS's free space."""
    mother, found = data["mother"], []
    transcode, nas = df(need(mother, "transcode")), df(need(mother, "nas"))
    if transcode is None:
        found.append(Finding("jellyfin-transcode", "Jellyfin transcode space", sentences([
            "The watch cannot read /transcode in the jellyfin container on mother"])))
    elif transcode[0] > TRANSCODE_FULL_PCT:
        found.append(Finding("jellyfin-transcode", "Jellyfin transcode space", sentences([
            f"Jellyfin's /transcode is {transcode[0]}% full",
            f"The limit is {TRANSCODE_FULL_PCT}%"])))
    if nas is None:
        found.append(Finding("nas-space", "NAS space", sentences([
            "The watch cannot read the free space of /volume1 on mother"])))
    elif nas[1] < NAS_FREE_MIN_PCT:
        found.append(Finding("nas-space", "NAS space", sentences([
            f"The NAS /volume1 has {nas[1]:.1f}% free",
            f"The limit is {NAS_FREE_MIN_PCT}%"])))
    return found


def check_drift(data, state, now):
    """tdarr/drift-check.py on mother: exit 0 clean, 1 drift (its report is
    mailed), 2 a source it could not read; a missing script or a timeout is
    the same "cannot check" episode as exit 2."""
    mother = data["mother"]
    rc = first(need(mother, "drift-rc"))
    if rc == "skipped":
        raise Missing("no time left for the drift check")
    report = [l.rstrip() for l in mother.get("drift") or [] if l.strip()]
    if rc == "0":
        return []
    if rc == "1":
        drift = [l.strip() for l in report if l.strip().startswith("DRIFT")]
        return [Finding("drift", "Tdarr config drift", sentences(
            [f"The Tdarr drift check on mother found {plural(len(drift), 'difference')} "
             f"from kypris/mother-stack"] + [clip(l, 200) for l in drift[:DRIFT_LINES]]
            + ([f"and {len(drift) - DRIFT_LINES} more"] if len(drift) > DRIFT_LINES else [])
            + [f"Run: cd {DOCKER_DIR} && python3 tdarr/drift-check.py"]))]
    if rc == "missing":
        why = [f"{DOCKER_DIR}/tdarr/drift-check.py is not on mother"]
    elif rc == "124":
        why = ["It ran out of its time (exit 124)"]
    else:
        errors = [l.strip() for l in report if l.strip().startswith(("ERROR", "error:"))]
        why = [f"It exited {clip(rc or '?', 20)}"] + [clip(l, 200) for l in
                                                     (errors or report[-2:])[:3]]
    return [Finding("drift-check", "Tdarr drift check cannot run", sentences(
        ["The watch cannot check the Tdarr config on mother for drift"] + why))]


def check_runtime(data, state, now):
    """Check actual service access and deployed files without starting work."""
    runtime = data["runtime"]
    findings = []
    if runtime.get("route_held") is True:
        findings.append(Finding("runtime-route-held", "Automatic conversions paused",
                                "Tdarr could not verify an output. The original stays protected. "
                                "The conversion route must pass its checks before it can resume."))
    for key, title in (("uid_access", "service permissions"), ("hashes_match", "plugin hashes"),
                       ("dependency_ok", "node dependency"), ("policy_approved", "approved production policy")):
        if runtime.get(key) is not True:
            findings.append(Finding("runtime-" + key, "Tdarr " + title, sentences([
                "The runtime probe could not confirm Tdarr " + title,
                "New conversions require a fresh preflight"])))
    age, free = runtime.get("archive_age"), runtime.get("free")
    if not isinstance(age, int) or not -120 <= age <= 5400:
        findings.append(Finding("runtime-archive", "Tdarr archive age", sentences([
            "The plugin archive is outside its 90-minute freshness window"])))
    if not isinstance(free, int) or free < 1_500_000_000_000:
        findings.append(Finding("runtime-budget", "Tdarr storage budget", sentences([
            "The NAS has less than the 1.5 TB recovery floor or its free space is unknown"])))
    at = aware(runtime.get("controller_at"))
    if at is None or not timedelta(minutes=-2) <= now - at <= timedelta(minutes=45):
        findings.append(Finding("runtime-controller", "Tdarr controller freshness", sentences([
            "The controller has no fresh run within 45 minutes"])))
    end = ms_time(runtime.get("job_end"))
    if end and now - end > timedelta(minutes=30) and runtime.get("report_match") is not True:
        findings.append(Finding("runtime-report", "Tdarr job report unconfirmed", sentences([
            "The latest completed transcode has no matching report in the bounded recent scan",
            "Check report creation and service permissions before further work"])))
    return findings


def check_acceptance(data, state, now):
    tdarr = data["tdarr"]
    value = tdarr.get("auto_accept")
    findings = []
    if value is not False:
        findings.append(Finding("acceptance-setting", "Tdarr acceptance setting", sentences([
            "Automatic acceptance is enabled" if value is True else
            "The automatic acceptance setting could not be confirmed",
            "Keep automatic acceptance disabled until the supervised trial passes"])))
    if str(tdarr.get("stage_limit")) != "1":
        findings.append(Finding("stage-limit", "Tdarr staging limit", sentences([
            "The staging limit could not be confirmed as one"])))
    return findings


# (name, sources it needs, function). The state records which check owns each
# episode, so an episode ends only when its own check ran and no longer finds it.
CHECKS = [
    ("errors", ("tdarr",), check_errors),
    ("workers", ("tdarr",), check_workers),
    ("node", ("tdarr",), check_node),
    ("queue", ("tdarr",), check_queue),
    ("node-log", ("kypris",), check_node_log),
    ("space", ("mother",), check_space),
    ("drift", ("mother",), check_drift),
    ("runtime", ("runtime",), check_runtime),
    ("acceptance", ("tdarr",), check_acceptance),
]


# ---------------------------------------------------------------- state and mail

def _int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value):
    return (_int(value) or isinstance(value, float))


def _episode(value):
    if not (isinstance(value, dict) and aware(value.get("since"))):
        return None
    episode = dict(value)
    episode["check"] = str(episode.get("check") or "")
    episode["title"] = str(episode.get("title") or "")
    episode["alerted"] = episode.get("alerted") is True
    for count in ("bad", "good"):
        episode[count] = episode[count] if _int(episode.get(count)) else 0
    return episode


def _valid_entries(section, valid):
    """The entries of a state section that pass valid, and how many did not."""
    kept = {k: valid(v) for k, v in section.items()}
    return {k: v for k, v in kept.items() if v is not None}, sum(v is None for v in kept.values())


STATE_SECTIONS = {
    "episodes": _episode,
    "errors": lambda v: v if isinstance(v, dict) and _int(v.get("count"))
    and _number(v.get("newest")) else None,
    "staged_seen": lambda v: v if aware(v) else None,
    "workers": lambda v: v if isinstance(v, dict) and aware(v.get("moved")) else None,
}


def load_state(dry_run=False):
    """The saved state, with every part that does not have the expected shape
    dropped (logged to stderr, the file kept as <state>.bad), so one bad write
    cannot break every later run."""
    try:
        text = STATE.read_text()
    except FileNotFoundError:
        return {}
    except OSError as e:
        print(f"tdarr-watch: cannot read the state {STATE}: {e}; starting over",
              file=sys.stderr)
        return {"lost_baseline": True}
    problems = []
    try:
        data = json.loads(text)
    except ValueError as e:
        data, problems = {}, [f"not JSON ({clip(str(e), 80)})"]
    if not isinstance(data, dict):
        data, problems = {}, problems or ["not a JSON object"]
    for name, valid in STATE_SECTIONS.items():
        if name not in data:
            continue
        if not isinstance(data[name], dict):
            problems.append(f"{name} is not an object")
            del data[name]
            continue
        data[name], dropped = _valid_entries(data[name], valid)
        if dropped:
            problems.append(f"{dropped} bad {'entry' if dropped == 1 else 'entries'} in {name}")
    log = data.get("node_log")
    if log is not None and not (isinstance(log, dict)
                                and all(_int(log.get(k)) for k in ("inode", "size", "offset"))):
        problems.append("node_log has the wrong shape")
        del data["node_log"]
    if "errors" in data and any(kind not in data["errors"] for kind, *_ in ERROR_KINDS):
        problems.append("incomplete error baseline")
        del data["errors"]
    if problems:
        if "errors" not in data:
            data["lost_baseline"] = True
        bad = STATE.with_suffix(STATE.suffix + ".bad")
        kept = "not kept (dry run)"
        if not dry_run:
            try:
                shutil.copyfile(STATE, bad)
                kept = f"kept as {bad}"
            except OSError as e:
                kept = f"cannot keep a copy: {e}"
        print(f"tdarr-watch: the state {STATE} was reset in part: {'; '.join(problems)}; "
              f"the old file is {kept}", file=sys.stderr)
    return data


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(STATE.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE)


def record_run(state, now, reasons):
    """Keep a bounded rolling record of skipped checks and their reasons."""
    cutoff = now - timedelta(hours=24)
    history = state.get("skip_history", [])
    if not isinstance(history, list):
        history = []
    history = [r for r in history if isinstance(r, dict) and aware(r.get("at"))
               and cutoff <= aware(r["at"]) <= now and isinstance(r.get("reasons"), list)]
    state["skip_history"] = (history + [{"at": now.isoformat(), "reasons": sorted(set(reasons))}])[-192:]


def skip_summary(state, now):
    history = state.get("skip_history", [])
    if not isinstance(history, list):
        history = []
    rows = [r for r in history if isinstance(r, dict) and aware(r.get("at"))
            and now - timedelta(hours=24) <= aware(r["at"]) <= now
            and isinstance(r.get("reasons"), list)]
    counts = {}
    for row in rows:
        for reason in set(x for x in row["reasons"] if isinstance(x, str)):
            counts[reason] = counts.get(reason, 0) + 1
    times = sorted({aware(r["at"]) for r in rows})
    start = now - timedelta(hours=24)
    points = [start, *times, now]
    gaps = [int((b - a).total_seconds()) for a, b in zip(points, points[1:])]
    # The watcher runs every 15 minutes. Report intervals over 20 minutes
    # including both window edges so a missing run remains visible.
    coverage = {"window_start": start.isoformat(), "window_end": now.isoformat(),
                "observed_span_seconds": int((times[-1] - times[0]).total_seconds()) if times else 0,
                "start_gap_seconds": gaps[0], "end_gap_seconds": gaps[-1],
                "max_gap_seconds": max(gaps), "gaps_over_20m": sum(g > 1200 for g in gaps)}
    return {"runs": len(rows), "first": times[0].isoformat() if times else None,
            "last": times[-1].isoformat() if times else None, "reasons": counts, "coverage": coverage}


def key(fid, since):
    return f"tdarr-{fid}-{int(datetime.fromisoformat(since).timestamp())}"


def mail(subject: str, text: str, dedup: str, dry_run: bool, kind: str = "exception") -> bool | None:
    return producer_notice(subject, text, dedup, kind, run=run, timeout=MAIL_TIMEOUT,
                           dry_run=dry_run, state=STATE)


def said_mail(sent, dry_run):
    if sent is None:
        return "would record locally" if dry_run else "recorded locally"
    if dry_run:
        return "printed, not mailed (dry run)"
    return "mailed Tao" if sent else "already mailed Tao"


def why(e):
    if isinstance(e, subprocess.TimeoutExpired):
        return f"no answer within {e.timeout:.0f} s"
    if isinstance(e, subprocess.CalledProcessError):
        return ((e.stderr or "").strip().splitlines() or [f"exit {e.returncode}"])[-1][:200]
    return clip(str(e), 200)


def gather():
    """Each source, one after the other, within its share of the time left.
    Returns (data, down, skipped): skipped sources had no time this run."""
    data, down, skipped = {}, {}, {}
    weights = sum(weight for _, weight, _ in SHARES)
    for name, weight, cap in SHARES:
        left = time_left()
        limit = cap if left is None else min(cap, (left - MAIL_RESERVE) * weight / weights)
        weights -= weight
        if limit < MIN_SHARE:
            skipped[name] = f"only {max(limit, 0):.0f} s left for it"
            continue
        try:
            data[name] = SOURCES[name](limit)
        except Unreachable as e:
            down[name] = e
    return data, down, skipped


def down_finding(source, e):
    if isinstance(e, NeedsAuth):
        return Finding(f"auth-{source}", "Tdarr API needs auth", sentences([
            "The Tdarr API on mother asks for credentials, and the watch has none",
            "The checks that need it wait until it answers without",
            f"Error: {clip(str(e), 200)}"]))
    return Finding(f"unreachable-{source}", f"cannot reach {source}", sentences([
        f"The watch cannot reach {SOURCE_NAMES[source]}",
        "The checks that need it wait until it answers",
        f"Error: {clip(str(e), 200)}"]))


def main(argv=None, now=None):
    args = argv if argv is not None else sys.argv[1:]
    dry_run = "--dry-run" in args
    now = now or datetime.now(timezone.utc)
    if "--skip-summary" in args:
        print(json.dumps(skip_summary(load_state(True), now), sort_keys=True))
        return 0
    state = load_state(dry_run)
    episodes = state.setdefault("episodes", {})
    data, down, skipped = gather()
    current, events, ran, failed, notes, skip_reasons = {}, [], set(), 0, [], []
    for source in SOURCES:
        if source in skipped:
            notes.append(f"source {source} skipped: {skipped[source]}")
            skip_reasons.append(f"source:{source}:time-budget")
            continue
        ran.add(f"source:{source}")
        if source in down:
            f = down_finding(source, down[source])
            current[f.id] = (f"source:{source}", f)
    for name, needs, check in CHECKS:
        if any(s not in data for s in needs):
            skip_reasons.extend(f"check:{name}:source-{s}-unavailable" for s in needs if s not in data)
            continue
        try:
            found = check(data, state, now)
        except Missing as e:
            notes.append(f"check {name} skipped: {e}")
            skip_reasons.append(f"check:{name}:missing-input:{clip(str(e), 120)}")
            continue
        except Exception as e:  # one broken check must not stop the others
            print(f"tdarr-watch: check {name} failed: {why(e)}", file=sys.stderr)
            failed += 1
            continue
        ran.add(name)
        for f in found:
            if f.event:
                events.append(f)
            else:
                current[f.id] = (name, f)
    lines = []
    for f in events:
        try:
            sent = mail(f"Marble: Tdarr — {f.title}", f.text, f.key, dry_run, f.kind)
            if f.commit:
                f.commit()
            lines.append(f"{f.id}: {said_mail(sent, dry_run)}")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError) as e:
            print(f"tdarr-watch: {f.id}: cannot mail: {why(e)}", file=sys.stderr)
            failed += 1
    pending = []
    for fid, (name, f) in current.items():
        episode = episodes.setdefault(fid, {"since": now.isoformat(), "check": name,
                                            "alerted": False, "title": f.title,
                                            "bad": 0, "good": 0})
        episode["bad"], episode["good"] = episode.get("bad", 0) + 1, 0
        kind = tdarr_episode(fid, (now - datetime.fromisoformat(episode["since"])).total_seconds())
        if episode.get("alerted") and not (episode.get("local_delay") and kind == "exception"):
            continue
        if episode["bad"] < CONFIRM and fid not in TDARR_URGENT:
            pending.append(fid)
            continue
        try:
            sent = mail(f"Marble: Tdarr — {f.title}", f.text, key(fid, episode["since"]), dry_run, kind)
            episode["alerted"] = True
            episode["local_delay"] = kind == "tdarr-delay"
            lines.append(f"{fid}: {said_mail(sent, dry_run)}")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError) as e:
            print(f"tdarr-watch: {fid}: cannot mail: {why(e)}", file=sys.stderr)
            failed += 1
    for fid, episode in list(episodes.items()):
        if fid in current or episode.get("check") not in ran:
            continue  # still on, or its check could not run this time
        if not episode.get("alerted"):
            del episodes[fid]  # seen once and gone: never an episode
            continue
        episode["good"], episode["bad"] = episode.get("good", 0) + 1, 0
        if episode["good"] < CONFIRM:
            continue
        try:
            mail(f"[silent] Marble: Tdarr — {episode.get('title') or fid} is fine again",
                 sentences([f"The problem \"{episode.get('title') or fid}\" ended",
                            f"It lasted {said(now - datetime.fromisoformat(episode['since']))}"]),
                 key(fid, episode["since"]) + "-clear", dry_run, "tdarr-recovery")
            lines.append(f"{fid}: cleared")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError) as e:
            print(f"tdarr-watch: {fid}: cannot mail the all-clear: {why(e)}", file=sys.stderr)
            failed += 1
            continue
        del episodes[fid]
    if dry_run:
        for note in notes:
            print(f"tdarr-watch: {note}")
        print(f"checks run: {', '.join(sorted(ran))}; sources down: "
              f"{', '.join(sorted(down)) or 'none'}; open problems: "
              f"{', '.join(sorted(set(current) - set(pending))) or 'none'}; "
              f"seen once, not yet mailed: {', '.join(sorted(pending)) or 'none'}")
    else:
        for note in notes:
            print(f"tdarr-watch: {note}", file=sys.stderr)
        record_run(state, now, skip_reasons)
        try:
            save_state(state)
        except OSError as e:
            print(f"tdarr-watch: cannot save the state: {e}", file=sys.stderr)
            failed += 1
    for line in lines:
        print(f"tdarr-watch: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
