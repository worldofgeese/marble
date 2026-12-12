#!/usr/bin/env python3
"""Watch Tdarr, its node, Jellyfin's transcode space and the NAS (bead
home-manager-zv28.10), and mail `human` once per problem.

The tdarr-watch order runs this every 15 minutes, with no model. Each run reads
three sources, all read-only:

- the Tdarr server's API on mother (http://192.168.99.200:8265, no auth),
- loving-kypris over `ssh host`: the tdarr-node log and media-conform-v2,
- mother over `ssh mother`: Jellyfin's /transcode and the NAS's /volume1.

Each check is a small function in CHECKS. It reads what the sources returned
and gives back findings: an id, a title and a text. A finding that lasts is an
episode: the watch records when it first saw it, mails it once (`gc mail send
human ... --dedup tdarr-<id>-<start>`) and mails a silent all-clear when it ends.
A finding that is an event (new errors, new node log lines) mails once with its
own key and is not kept. A source that does not answer is its own episode, and
the checks that need it are skipped: their open episodes stay as they were, so
an outage is never read as a recovery.

To add a check, write a function of (data, state, now) that returns findings and
add it to CHECKS with the sources it needs.

`--dry-run` reads everything, prints the mails it would send and writes nothing.
"""
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # no __pycache__ in the city
sys.path.insert(0, str(Path(__file__).resolve().parent / "steps"))
from workflows import budget, deadline, run  # noqa: E402
from _common import clip, host_command, sentences  # noqa: E402

TDARR = os.environ.get("MARBLE_TDARR_URL") or "http://192.168.99.200:8265"
NODE_NAME = "LovingKypris"
# The worker limits the node must keep. Tdarr writes them back from its UI, so a
# change there (or a node that re-registers with the defaults) shows up here.
EXPECTED_LIMITS = {"healthcheckcpu": 0, "healthcheckgpu": 0,
                   "transcodecpu": 1, "transcodegpu": 2}
WORKER_MAX_AGE = timedelta(hours=6)
WORKER_STALE = timedelta(minutes=30)
STAGED_MAX_AGE = timedelta(hours=2)
NODE_STALE = timedelta(minutes=5)
QUEUE_STALL = timedelta(hours=2)
PLUGINS_STALE = timedelta(hours=3)
TRANSCODE_FULL_PCT = 80
NAS_FREE_MIN_PCT = 10
ERROR_ROWS = 10  # the newest error rows read each run, to name new messages
SHOWN = 5  # error messages or log lines named in one mail

NODE_LOG = "/app/logs/Tdarr_Node_Log.txt"
BAD_LOG = "Failed to install|pnpm add|EEXIST|ENOENT"
PLUGINS_DONE = "Finished downloading plugins"
CONFORM_UNIT = "media-conform-v2.service"

# Every timeout here fits the order's 120 s (less the 10 s deadline margin):
# Tdarr stops at its first failed request (one 10 s wait when it is down),
# then two ssh calls (25 s each) and the mails (20 s each), all cut to the
# deadline by workflows.deadline().
ORDER_TIMEOUT = 120  # orders/tdarr-watch.toml timeout
HTTP_TIMEOUT = 10
SSH_TIMEOUT = 25
MAIL_TIMEOUT = 20

# /srv/marble is the openclaw_marble_work volume: it outlives the container and
# sits outside the city tree that city-apply rewrites.
STATE = Path(os.environ.get("MARBLE_TDARR_STATE") or "/srv/marble/state/tdarr-watch.json")
STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)")


class Unreachable(Exception):
    """A source did not answer."""


class Finding:
    def __init__(self, id, title, text, event=False, key=None):
        self.id, self.title, self.text, self.event, self.key = id, title, text, event, key


# ---------------------------------------------------------------- sources

def http(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(TDARR + path, data=data,
                                     headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=budget(HTTP_TIMEOUT)) as response:
            return json.loads(response.read() or b"null")
    except (OSError, ValueError) as e:  # URLError, timeouts and bad JSON
        raise Unreachable(f"{path}: {e}") from e


def crud(collection, mode, doc=None):
    data = {"collection": collection, "mode": mode}
    if doc:
        data["docID"] = doc
    return http("/api/v2/cruddb", {"data": data})


def table(name, sort, size):
    """The newest rows of one status table (the one the Tdarr UI pages)."""
    return http("/api/v2/client/status-tables", {"data": {
        "start": 0, "pageSize": size, "filters": [],
        "sorts": [{"id": sort, "desc": True}], "opts": {"table": name}}}) or {}


def fetch_tdarr():
    """Everything the checks read from the Tdarr server. The table numbers, from
    the live server (3.12): table1 is the transcode queue, table2 transcode
    success or not required, table3 transcode errors, table6 health errors."""
    http("/api/v2/status")
    settings = crud("SettingsGlobalJSONDB", "getById", "globalsettings") or {}
    return {
        "stats": crud("StatisticsJSONDB", "getById", "statistics") or {},
        "staged": crud("StagedJSONDB", "getAll") or [],
        "nodes": http("/api/v2/get-nodes") or {},
        # One setting only: the document also holds the server's secret key.
        "auto_accept": bool(settings.get("autoAcceptTranscodes")),
        "done": table("table2", "lastTranscodeDate", 1).get("array") or [],
        "transcode_errors": table("table3", "lastTranscodeDate", ERROR_ROWS).get("array") or [],
        "health_errors": table("table6", "lastHealthCheckDate", ERROR_ROWS).get("array") or [],
    }


def ssh(host, command):
    try:
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                              host, command], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=budget(SSH_TIMEOUT))
    except subprocess.TimeoutExpired as e:
        raise Unreachable(f"ssh {host}: no answer within {e.timeout:.0f} s") from e
    if out.returncode == 255:  # ssh's own failure: the host did not let us in
        raise Unreachable(f"ssh {host}: {(out.stderr.strip().splitlines() or ['exit 255'])[-1]}")
    return out.stdout


def sections(text):
    """{name: [lines]} from output cut by `@@name` lines."""
    found, current = {}, None
    for line in text.splitlines():
        if line.startswith("@@"):
            current = found.setdefault(line[2:].strip(), [])
        elif current is not None:
            current.append(line)
    return found


def fetch_kypris():
    """The node log's bad lines and last plugin download, by the node's own clock
    (the log has local times with no zone), and media-conform-v2's state."""
    node = (f"echo @@now; date +%Y-%m-%dT%H:%M:%S; "
            f"echo @@bad; grep -E '{BAD_LOG}' {NODE_LOG} | tail -n 200; "
            f"echo @@plugins; grep -F '{PLUGINS_DONE}' {NODE_LOG} | tail -n 1")
    script = (f"podman exec tdarr-node sh -c \"{node}\"; "
              f"echo @@conform; systemctl --user is-active {CONFORM_UNIT}; true")
    return sections(ssh("host", host_command(script, SSH_TIMEOUT - 5)))


def fetch_mother():
    return sections(ssh("mother", "echo @@transcode; "
                                  "sudo -n /usr/local/bin/docker exec jellyfin df -P /transcode; "
                                  "echo @@nas; df -P /volume1"))


SOURCES = {"tdarr": fetch_tdarr, "kypris": fetch_kypris, "mother": fetch_mother}
SOURCE_NAMES = {"tdarr": "the Tdarr server on mother", "kypris": "loving-kypris",
                "mother": "mother"}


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


def said(age):
    minutes = int(age.total_seconds() // 60)
    if minutes < 120:
        return plural(max(minutes, 1), "minute")
    if minutes < 48 * 60:
        return plural(minutes // 60, "hour")
    return plural(minutes // (24 * 60), "day")


def plural(count, unit):
    return f"{count} {unit}" + ("" if count == 1 else "s")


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


# ---------------------------------------------------------------- checks

ERROR_KINDS = (("transcode", "table3Count", "transcode_errors", "lastTranscodeDate"),
               ("health", "table6Count", "health_errors", "lastHealthCheckDate"))


def check_errors(data, state, now):
    """Error counts above the saved baseline, with the new messages. The first
    run saves the counts and sends one summary."""
    tdarr, first = data["tdarr"], "errors" not in state
    saved, found, summary = state.setdefault("errors", {}), [], []
    for kind, count_field, rows_field, date_field in ERROR_KINDS:
        count = int(tdarr["stats"].get(count_field) or 0)
        rows = tdarr[rows_field]
        newest = max([r.get(date_field) or 0 for r in rows] or [0])
        base = saved.get(kind) or {"count": count, "newest": newest}
        if first:
            summary.append(f"{plural(count, kind + ' error')} now")
            summary += messages(rows, date_field, 0)[:2] if count else []
        elif count > base["count"]:
            new = messages(rows, date_field, base["newest"])
            found.append(Finding(
                f"{kind}-errors", f"{kind} errors rose",
                sentences([f"Tdarr has {plural(count - base['count'], 'new ' + kind + ' error')}"
                           f", {count} in all"] + (new or ["The new rows do not show yet"])),
                event=True, key=f"tdarr-{kind}-errors-{count}-{int(newest)}"))
        saved[kind] = {"count": count, "newest": max(newest, base["newest"])}
    if first:
        found.append(Finding("baseline", "watch started",
                             sentences(["The Tdarr watch started and saved these counts. "
                                        "It alerts when they rise"] + summary),
                             event=True, key=f"tdarr-baseline-{int(now.timestamp())}"))
    return found


def check_workers(data, state, now):
    """A worker active too long or silent too long, a staged entry waiting too
    long, or anything staged while Tdarr accepts transcodes by itself."""
    tdarr, found = data["tdarr"], []
    for node in tdarr["nodes"].values():
        for wid, worker in (node.get("workers") or {}).items():
            label = clip(f"{node.get('nodeName')} worker {wid}", 80)
            file = Path(str(worker.get("file") or "")).name
            started = ms_time(worker.get("startTime"))
            if started and now - started > WORKER_MAX_AGE:
                found.append(Finding(f"worker-long-{wid}", "worker running too long", sentences([
                    f"{label} has run for {said(now - started)}"
                    + (f", on {clip(file, 100)}" if file else ""),
                    f"The limit is {said(WORKER_MAX_AGE)}"])))
            status = ms_time(worker.get("statusTs"))
            if status and now - status > WORKER_STALE:
                found.append(Finding(f"worker-stale-{wid}", "worker stopped reporting", sentences([
                    f"{label} has sent no status for {said(now - status)}",
                    f"The limit is {said(WORKER_STALE)}"])))
    seen = state.setdefault("staged_seen", {})
    staged = {str(e.get("_id") or i): e for i, e in enumerate(tdarr["staged"])}
    for sid, entry in staged.items():
        seen.setdefault(sid, now.isoformat())
    for sid in list(seen):
        if sid not in staged:
            del seen[sid]
    old = []
    for sid, entry in staged.items():
        since = ms_time(entry.get("createdAt")) or datetime.fromisoformat(seen[sid])
        if now - since > STAGED_MAX_AGE:
            old.append(f"{clip(Path(sid).name, 100)} has waited {said(now - since)}")
    if old:
        found.append(Finding("staged-old", "staged file waiting", sentences(
            [f"{plural(len(old), 'staged file')} waited more than {said(STAGED_MAX_AGE)} "
             f"for review"] + old[:SHOWN])))
    if staged and tdarr["auto_accept"]:
        found.append(Finding("staged-autoaccept", "staged file while auto-accept is on", sentences([
            f"{plural(len(staged), 'file')} {'is' if len(staged) == 1 else 'are'} in staging "
            f"while the global setting "
            f"autoAcceptTranscodes is on",
            "Tdarr replaces the originals with no review"])))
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
    wrong = [f"{k} is {limits.get(k)}, expected {v}" for k, v in EXPECTED_LIMITS.items()
             if limits.get(k) != v]
    if wrong:
        found.append(Finding("node-limits", "node worker limits changed", sentences(
            [f"{NODE_NAME} has other worker limits than expected"] + wrong)))
    return found


def check_queue(data, state, now):
    """Files are queued, and nothing finished for a while."""
    tdarr = data["tdarr"]
    queued = int(tdarr["stats"].get("table1Count") or 0)
    last = max([ms_time(r.get("lastTranscodeDate")) for r in tdarr["done"]
                if ms_time(r.get("lastTranscodeDate"))] or [None], default=None)
    if queued and (last is None or now - last > QUEUE_STALL):
        return [Finding("queue-stalled", "queue stalled", sentences([
            f"{plural(queued, 'file')} {'waits' if queued == 1 else 'wait'} in the transcode queue",
            f"The last file finished {said(now - last)} ago" if last
            else "No finished file is recorded",
            f"The limit is {said(QUEUE_STALL)}"]))]
    return []


def check_node_log(data, state, now):
    """New plugin-install failures in the node log, or no plugin download lately."""
    kypris, found = data["kypris"], []
    clock = log_time((kypris.get("now") or [""])[0].strip())
    if clock is None:
        return [Finding("node-log-unreadable", "node log unreadable", sentences([
            "The watch cannot read the tdarr-node log on loving-kypris",
            "The tdarr-node container may be stopped"]))]
    saved = state.setdefault("node_log", {})
    bad = [line for line in kypris.get("bad") or [] if STAMP.match(line)]
    newest = STAMP.match(bad[-1]).group(1) if bad else ""
    if "last_bad" in saved:
        new = [line for line in bad if STAMP.match(line).group(1) > saved["last_bad"]]
        if new:
            found.append(Finding("node-log-errors", "node log errors", sentences(
                [f"The tdarr-node log has {plural(len(new), 'new error line')}"]
                + [clip(line, 200) for line in new[-SHOWN:]]),
                event=True, key=f"tdarr-node-log-{re.sub(r'[^0-9]', '', newest)}"))
    saved["last_bad"] = max(newest, saved.get("last_bad", ""))
    plugins = (kypris.get("plugins") or [""])[-1]
    last = log_time(STAMP.match(plugins).group(1)) if STAMP.match(plugins) else None
    if last is None or clock - last > PLUGINS_STALE:
        found.append(Finding("node-plugins", "node plugins not updated", sentences([
            f"The tdarr-node last finished downloading plugins {said(clock - last)} ago"
            if last else "The tdarr-node log has no finished plugin download",
            f"The limit is {said(PLUGINS_STALE)}"])))
    return found


def check_space(data, state, now):
    """Jellyfin's transcode space and the NAS's free space."""
    mother, found = data["mother"], []
    transcode, nas = df(mother.get("transcode")), df(mother.get("nas"))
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


def check_conform(data, state, now):
    """media-conform-v2 must stay stopped while Tdarr does the conforming."""
    status = ((data["kypris"].get("conform") or ["unknown"])[0] or "unknown").strip()
    if status == "active":
        return [Finding("media-conform", "media-conform-v2 running", sentences([
            f"{CONFORM_UNIT} is active on loving-kypris",
            "It and Tdarr must not both rewrite the library",
            f"Stop it with: systemctl --user stop {CONFORM_UNIT}"]))]
    return []


# (name, sources it needs, function). The state records which check owns each
# episode, so an episode ends only when its own check ran and no longer finds it.
CHECKS = [
    ("errors", ("tdarr",), check_errors),
    ("workers", ("tdarr",), check_workers),
    ("node", ("tdarr",), check_node),
    ("queue", ("tdarr",), check_queue),
    ("node-log", ("kypris",), check_node_log),
    ("space", ("mother",), check_space),
    ("conform", ("kypris",), check_conform),
]


# ---------------------------------------------------------------- state and mail

def load_state():
    try:
        data = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(STATE.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE)


def key(fid, since):
    return f"tdarr-{fid}-{int(datetime.fromisoformat(since).timestamp())}"


def mail(subject, text, dedup, dry_run):
    """Send one mail to human. True when sent (or printed), False when --dedup
    found a live copy."""
    if dry_run:
        print(f"would mail: {subject}\n  key: {dedup}\n  {text}")
        return True
    out = run("gc", "mail", "send", "human", "-s", subject, "-m", text,
              "--dedup", dedup, "--json", timeout=MAIL_TIMEOUT)
    line = (out.strip().splitlines() or ["{}"])[-1]
    return not json.loads(line).get("already_done")


def said_mail(sent, dry_run):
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
    data, down = {}, {}
    for name, fetch in SOURCES.items():
        try:
            data[name] = fetch()
        except Unreachable as e:
            down[name] = str(e)
    return data, down


def main(argv=None, now=None):
    dry_run = "--dry-run" in (argv if argv is not None else sys.argv[1:])
    now = now or datetime.now(timezone.utc)
    state = load_state()
    episodes = state.setdefault("episodes", {})
    data, down = gather()
    current, events, ran, failed = {}, [], set(), 0
    for source, reason in down.items():
        current[f"unreachable-{source}"] = ("unreachable", Finding(
            f"unreachable-{source}", f"cannot reach {source}", sentences([
                f"The watch cannot reach {SOURCE_NAMES[source]}",
                "The checks that need it wait until it answers",
                f"Error: {clip(reason, 200)}"])))
    ran.add("unreachable")
    for name, needs, check in CHECKS:
        if any(s in down for s in needs):
            continue
        try:
            found = check(data, state, now)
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
            sent = mail(f"Marble: Tdarr — {f.title}", f.text, f.key, dry_run)
            lines.append(f"{f.id}: {said_mail(sent, dry_run)}")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
            print(f"tdarr-watch: {f.id}: cannot mail: {why(e)}", file=sys.stderr)
            failed += 1
    for fid, (name, f) in current.items():
        episode = episodes.setdefault(fid, {"since": now.isoformat(), "check": name,
                                            "alerted": False, "title": f.title})
        if episode.get("alerted"):
            continue
        try:
            sent = mail(f"Marble: Tdarr — {f.title}", f.text, key(fid, episode["since"]), dry_run)
            episode["alerted"] = True
            lines.append(f"{fid}: {said_mail(sent, dry_run)}")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
            print(f"tdarr-watch: {fid}: cannot mail: {why(e)}", file=sys.stderr)
            failed += 1
    for fid, episode in list(episodes.items()):
        if fid in current or episode.get("check") not in ran:
            continue  # still on, or its check could not run this time
        if episode.get("alerted"):
            try:
                mail(f"[silent] Marble: Tdarr — {episode.get('title', fid)} is fine again",
                     sentences([f"The problem \"{episode.get('title', fid)}\" ended",
                                f"It lasted {said(now - datetime.fromisoformat(episode['since']))}"]),
                     key(fid, episode["since"]) + "-clear", dry_run)
                lines.append(f"{fid}: cleared")
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as e:
                print(f"tdarr-watch: {fid}: cannot mail the all-clear: {why(e)}", file=sys.stderr)
                failed += 1
                continue
        del episodes[fid]
    if dry_run:
        print(f"checks run: {', '.join(sorted(ran))}; sources down: "
              f"{', '.join(sorted(down)) or 'none'}; open problems: "
              f"{', '.join(sorted(current)) or 'none'}")
    else:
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
