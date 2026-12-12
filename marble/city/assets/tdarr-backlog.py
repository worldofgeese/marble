#!/usr/bin/env python3
"""Feed the census backlog to Tdarr, slowly (bead home-manager-zv28.11).

The tdarr-backlog order runs this every 15 minutes, with no model. Tdarr is the
only writer of library media (ADR-0013): this script never touches a file. It
asks the Tdarr server on mother to process census files by explicit ID
(`POST /api/v2/bulk-update-files`, TranscodeDecisionMaker=Queued), a few at a
time, and only when nothing else needs the NAS. The rules are in
marble_core/domain/tdarr_backlog.py; this file reads, writes and mails.

Each run:
1. Load the state. Paused: send the pause mail if it has not gone, nothing else.
2. Read Tdarr (nodes, queue, staged files, the newest error rows, the rows of
   the batch in flight). A new error row for a file outside the batch pauses.
3. Check the batch in flight: a finished file must be 0.9-1.1x its census size;
   a verifier error (`Verify_Output`) marks the file needs-attention and pauses
   past the thresholds; any other error pauses. A batch open 12 h pauses.
4. With no batch in flight, check the gates (quiet hours 04:00-06:30 in
   Europe/Copenhagen, Tdarr busy, Jellyfin playing, NAS load, free space,
   tdarr-cache, video share snapshots). All clear: re-check the next files'
   size and mtime against the census on the NAS, and submit the batch.
5. Mail the daily summary after 08:00, save the state.

Skipping is silent; only pauses mail. A mail that fails stays in the state's
outbox and goes on the next run (`--dedup` makes a resend harmless).

Commands (in the city, `podman exec -w /srv/marble/city marble python3 ...`):
  assets/tdarr-backlog.py                     one run (what the order does)
  assets/tdarr-backlog.py --dry-run           one run that prints and writes nothing
  assets/tdarr-backlog.py --status            progress from the state, no network
  assets/tdarr-backlog.py --resume            clear a pause
  assets/tdarr-backlog.py --pause "<why>"     stop submitting until --resume
  assets/tdarr-backlog.py --import-census -   one-time import of census.jsonl from stdin
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True  # no __pycache__ in the city
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "steps"))
from workflows import budget, deadline, run  # noqa: E402
from _common import clip  # noqa: E402
from marble_core.domain import tdarr_backlog as rules  # noqa: E402

TDARR = os.environ.get("MARBLE_TDARR_URL") or "http://192.168.99.200:8265"
NODE_NAME = "LovingKypris"
# The quiet hours are Copenhagen time, whatever the container's TZ (UTC).
ZONE = ZoneInfo("Europe/Copenhagen")
ERROR_ROWS = 50  # newest error rows read each run

# The calls: a few Tdarr reads (10 s each, at most 2 x 25 file rows), two ssh
# calls to mother (30 s each) and a few mails (20 s each), all cut to the
# order's deadline by workflows.deadline().
ORDER_TIMEOUT = 120  # orders/tdarr-backlog.toml timeout
HTTP_TIMEOUT = 10
SSH_TIMEOUT = 30
MAIL_TIMEOUT = 20

# /srv/marble is the openclaw_marble_work volume: it outlives the container and
# sits outside the city tree that city-apply rewrites.
STATE_DIR = Path(os.environ.get("MARBLE_TDARR_BACKLOG_STATE")
                 or "/srv/marble/state/tdarr-backlog")

# Read-only on mother. Each section starts with an @@name line; a section that
# is missing or empty reads as unknown and blocks the batch.
GATE_SCRIPT = r"""
echo @@load; cat /proc/loadavg
echo @@df; df -P /volume1
echo @@cache; sudo -n du -sxk /volume1/video/tdarr-cache 2>/dev/null | tail -n 1
S=/usr/syno/sbin/synosharesnapshot
echo @@snaplist; sudo -n $S list video 2>/dev/null | head -n 1
echo @@snaptask
id=$(sudo -n $S shareconf get video 2>/dev/null | sed -n 's/^schedule_task_id=//p')
if [ -z "$id" ]; then echo none
else sudo -n /usr/syno/bin/synoschedtask --get id="$id" 2>/dev/null | grep -F 'State:'; fi
sudo -n true 2>/dev/null || echo @@nosudo
echo @@jellyfin
j=$(sudo -n /usr/local/bin/docker inspect -f '{{.State.Running}} {{.State.Pid}}' jellyfin 2>/dev/null) \
  || j=error
echo "$j"
set -- $j
if [ "$1" = true ]; then
  echo @@media
  for p in $(ps -e -o pid= -o ppid= | awk -v r="$2" '{pp[$1]=$2} END {d[r]=1;
      do {c=0; for (k in pp) if (!(k in d) && (pp[k] in d)) {d[k]=1; c=1}} while (c);
      for (k in d) print k}'); do
    sudo -n ls -l "/proc/$p/fd" 2>/dev/null
  done | grep -E -- '-> /(data|volume1/video)/' | sed 's/.*-> //' | sort -u
fi
echo @@end
"""
# One "<size> <mtime>" or "missing" line per path read from stdin.
STAT_SCRIPT = (r'while IFS= read -r p; do s=$(stat -c "%s %Y" -- "' + rules.SHARE_ROOT
               + r'$p" 2>/dev/null) || s=missing; echo "$s"; done')


class Unreachable(Exception):
    """A source did not answer."""


def log(text):
    print(f"tdarr-backlog: {text}")


def warn(text):
    print(f"tdarr-backlog: {text}", file=sys.stderr)


# ---------------------------------------------------------------- Tdarr

def http(path, payload=None, raw=False):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(TDARR + path, data=data,
                                     headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=budget(HTTP_TIMEOUT)) as response:
            body = response.read()
            return body if raw else json.loads(body or b"null")
    except (OSError, ValueError) as e:  # URLError, HTTPError, timeouts and bad JSON
        raise Unreachable(f"{path}: {e}") from e


def table(name, size, sort=None):
    return http("/api/v2/client/status-tables", {"data": {
        "start": 0, "pageSize": size, "filters": [],
        "sorts": [{"id": sort, "desc": True}] if sort else [],
        "opts": {"table": name}}}) or {}


def crud(collection, mode, doc=None):
    data = {"collection": collection, "mode": mode}
    if doc is not None:
        data["docID"] = doc
    return http("/api/v2/cruddb", {"data": data})


def file_rows(paths):
    """{census path: Tdarr FileJSONDB row or None} (read-only getById)."""
    return {p: crud("FileJSONDB", "getById", rules.tdarr_id(p)) or None for p in paths}


def fetch_tdarr(batch_paths):
    """What a run reads from Tdarr 3.12: table1 is the queue, table3 the
    transcode errors (newest first), StagedJSONDB the files being processed."""
    return {"nodes": http("/api/v2/get-nodes") or {},
            "queue": table("table1", 1),
            "staged": crud("StagedJSONDB", "getAll") or [],
            "errors": table("table3", ERROR_ROWS, "lastTranscodeDate").get("array") or [],
            "rows": file_rows(batch_paths)}


def submit(paths):
    """Ask Tdarr to process these files: the only write this controller makes."""
    http("/api/v2/bulk-update-files", {"data": {
        "fileIds": [rules.tdarr_id(p) for p in paths],
        "updatedObj": {"TranscodeDecisionMaker": "Queued"}}}, raw=True)


# ---------------------------------------------------------------- mother

def ssh_mother(command, stdin):
    try:
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                              "mother", command], input=stdin, capture_output=True,
                             text=True, timeout=budget(SSH_TIMEOUT))
    except subprocess.TimeoutExpired as e:
        raise Unreachable(f"ssh mother: no answer within {e.timeout:.0f} s") from e
    if out.returncode != 0:
        raise Unreachable(f"ssh mother: exit {out.returncode}: "
                          f"{clip((out.stderr.strip().splitlines() or [''])[-1], 160)}")
    return out.stdout


def sections(text):
    found, current = {}, None
    for line in text.splitlines():
        if line.startswith("@@"):
            current = found.setdefault(line[2:].strip(), [])
        elif current is not None:
            current.append(line)
    return found


def mother_facts():
    return rules.parse_mother(sections(ssh_mother(f"timeout {SSH_TIMEOUT - 5} bash -s",
                                                  GATE_SCRIPT)))


def stat_files(paths):
    """{census path: (size, mtime) or None} as the NAS sees the files now."""
    if not paths:
        return {}
    out = ssh_mother(f"timeout {SSH_TIMEOUT - 5} bash -c {sh_quote(STAT_SCRIPT)}",
                     "".join(p + "\n" for p in paths)).splitlines()
    if len(out) != len(paths):
        raise Unreachable(f"stat answered {len(out)} lines for {len(paths)} files")
    found = {}
    for path, line in zip(paths, out):
        parts = line.split()
        found[path] = (int(parts[0]), int(parts[1])) if len(parts) == 2 \
            and all(x.isdigit() for x in parts) else None
    return found


def sh_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------- state and mail

def backlog_path():
    return STATE_DIR / "backlog.jsonl"


def state_path():
    return STATE_DIR / "state.json"


def load_backlog():
    try:
        lines = backlog_path().read_text().splitlines()
    except FileNotFoundError:
        return None
    return [json.loads(line) for line in lines if line.strip()]


def load_state(now, dry_run):
    """(state, problem). A state that cannot be read is kept as state.json.bad
    and replaced by a fresh, paused one: the census re-check stops a file that
    Tdarr already rewrote from going again (its size and mtime changed)."""
    path = state_path()
    if not path.exists():
        return rules.fresh_state(), None
    try:
        return rules.check_state(json.loads(path.read_text())), None
    except (OSError, ValueError) as e:
        problem = f"cannot read {path.name}: {clip(e, 200)}"
    warn(problem)
    if dry_run:
        log("would keep the bad state as state.json.bad and start a paused one")
    else:
        try:
            shutil.copy2(path, path.with_name("state.json.bad"))
            warn("kept the bad state as state.json.bad")
        except OSError as e:
            warn(f"cannot keep a copy of the bad state: {e}")
    state = rules.fresh_state()
    note = rules.pause(state, f"the state file was unreadable ({problem}); a copy is "
                              f"state.json.bad and the new state starts empty", now)
    state["outbox"].append(note)
    return state, problem


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def save_state(state):
    write_atomic(state_path(), json.dumps(state, indent=1, sort_keys=True) + "\n")


def mail(note, dry_run):
    if dry_run:
        print(f"would mail: {note['subject']}\n  key: {note['key']}\n  {note['text']}")
        return
    run("gc", "mail", "send", "human", "-s", note["subject"], "-m", note["text"],
        "--dedup", note["key"], "--json", timeout=MAIL_TIMEOUT)


def flush(state, dry_run):
    """Send the outbox; a mail that fails stays for the next run. Returns failures."""
    kept = []
    for note in state["outbox"]:
        try:
            mail(note, dry_run)
            if dry_run:
                kept.append(note)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            detail = (e.stderr or "").strip() if isinstance(e, subprocess.CalledProcessError) \
                else str(e)
            warn(f"cannot mail {note['key']} (kept for the next run): {clip(detail, 200)}")
            kept.append(note)
    failed = len(kept) if not dry_run else 0
    state["outbox"] = kept
    return failed


def stop(state, reason, now):
    note = rules.pause(state, reason, now)
    if note:
        state["outbox"].append(note)
        log(f"pausing: {reason}")


# ---------------------------------------------------------------- one run

def check_errors(state, tdarr, batch, now):
    """New error rows outside the batch pause; the first run sets the baseline."""
    rows = tdarr["errors"]
    if state["errors_seen_ms"] is None:
        state["errors_seen_ms"] = rules.newest(rows)
        log(f"error baseline: {len(rows)} rows, newest {state['errors_seen_ms']}")
        return
    ids = {rules.tdarr_id(p) for p in (batch["files"] if batch else [])}
    new = rules.new_errors(rows, state["errors_seen_ms"], ids)
    state["errors_seen_ms"] = max(state["errors_seen_ms"], rules.newest(rows))
    if new:
        named = "; ".join(f"{clip(r.get('transcodeErrorReason') or 'no reason', 120)} "
                          f"({Path(str(r.get('_id'))).name})" for r in new[:rules.SHOWN])
        stop(state, f"{len(new)} new Tdarr error row(s) for files outside the backlog "
                    f"batch: {named}", now)


def check_batch(state, batch, rows, entries, now):
    """Record what Tdarr did with the batch's files; close it when all ended."""
    census = {e["path"]: e for e in entries}
    ended = {}
    for path in batch["files"]:
        if path not in batch["outcomes"]:
            kind, reason = rules.classify(rows.get(path), batch["submitted_ms"])
            if kind != "pending":
                ended[path] = (kind, reason)
    finished = [p for p, (k, _) in ended.items() if k in rules.FINISHED]
    sizes = stat_files(finished) if finished else {}  # Unreachable: try again next run
    for path, (kind, reason) in ended.items():
        record = {"batch": batch["n"], "at": now.isoformat()}
        if kind in rules.FINISHED:
            stat = sizes.get(path)
            if stat is None or not rules.size_ok(census[path]["size"], stat[0]):
                found = "gone" if stat is None else rules.gb(stat[0])
                record.update(status="size-mismatch",
                              reason=f"census {rules.gb(census[path]['size'])}, now {found}")
                stop(state, f"{path} finished at {found}, outside "
                            f"{rules.SIZE_MIN}-{rules.SIZE_MAX}x of its census size "
                            f"{rules.gb(census[path]['size'])}", now)
                kind = "size-mismatch"
            else:
                record.update(status=kind, size=stat[0])
        elif kind == "verify-error":
            record.update(status="needs-attention", reason=clip(reason, 300))
        else:
            record.update(status="error" if kind == "error" else "gone", reason=clip(reason, 300))
            stop(state, f"Tdarr {'error' if kind == 'error' else 'lost the row'} for backlog "
                        f"file {path}: {clip(reason, 200)}", now)
        state["files"][path] = record
        batch["outcomes"][path] = kind
        state["history"] = (state["history"] + [kind])[-rules.VERIFY_WINDOW:]
        state["streak"] = state["streak"] + 1 if kind in rules.FINISHED else 0
        log(f"batch {batch['n']}: {path}: {record['status']}")
        if kind == "verify-error":
            breach = rules.verify_breach(state["history"])
            if breach:
                stop(state, breach, now)
    if len(batch["outcomes"]) == len(batch["files"]):
        batch["closed"] = now.isoformat()
        log(f"batch {batch['n']} done: " + ", ".join(
            f"{k} {list(batch['outcomes'].values()).count(k)}"
            for k in sorted(set(batch["outcomes"].values()))))
    elif now - datetime.fromisoformat(batch["submitted"]) > rules.STUCK_AFTER:
        stop(state, f"batch {batch['n']} is not done after "
                    f"{rules.STUCK_AFTER.total_seconds() / 3600:.0f} hours "
                    f"({len(batch['outcomes'])} of {len(batch['files'])} files ended)", now)


def next_batch(state, entries, tdarr, now, dry_run):
    """Submit the next batch when every gate is clear. Returns what it did."""
    local = now.astimezone(ZONE)
    size = rules.batch_size(state["streak"])
    candidates = rules.pick(entries, state["files"], 2 * size)
    if not candidates:
        return "nothing left to submit"
    busy = rules.tdarr_busy(tdarr, NODE_NAME)
    first = sum(e["size"] for e in candidates[:size])
    early = rules.early_gates(busy, local, first)
    if early:  # the cheap reasons: no ssh while any of them holds
        return "skip: " + "; ".join(early)
    try:
        facts = mother_facts()
    except Unreachable as e:
        return f"skip: {e}"
    reasons = rules.nas_gates(facts)
    if reasons:
        return "skip: " + "; ".join(reasons)
    try:
        stats = stat_files([e["path"] for e in candidates])
        rows = file_rows([e["path"] for e in candidates])
    except Unreachable as e:
        return f"skip: {e}"
    chosen = []
    for entry in candidates:
        path = entry["path"]
        why = rules.census_check(entry, stats.get(path))
        if why is None and not rows.get(path):
            why = "unknown"
        if why:
            state["files"][path] = {"status": why, "at": now.isoformat(), "batch": None,
                                    "reason": {"changed": "size or mtime differ from the census",
                                               "missing": "not on the NAS",
                                               "unknown": "Tdarr has no row for it"}[why]}
            log(f"{'would skip' if dry_run else 'skipped'} {path}: {why}")
            continue
        chosen.append(entry)
        if len(chosen) == size:
            break
    if not chosen:
        return "no candidate matched the census this time"
    total = sum(e["size"] for e in chosen)
    n = max([b["n"] for b in state["batches"]] or [0]) + 1
    if dry_run:
        for entry in chosen:
            log(f"would queue {rules.tdarr_id(entry['path'])} ({rules.gb(entry['size'])})")
        return f"would submit batch {n}: {len(chosen)} files, {rules.gb(total)}"
    batch = {"n": n, "submitted": now.isoformat(), "submitted_ms": int(now.timestamp() * 1000),
             "files": [e["path"] for e in chosen], "bytes": total, "outcomes": {},
             "closed": None}
    state["batches"].append(batch)
    for entry in chosen:
        state["files"][entry["path"]] = {"status": "queued", "batch": n, "at": now.isoformat()}
    save_state(state)  # recorded before the submit: never a batch Tdarr has and we lack
    try:
        submit(batch["files"])
    except Unreachable as e:
        state["batches"].remove(batch)
        for entry in chosen:
            del state["files"][entry["path"]]
        return f"submit failed, batch {n} dropped: {e}"
    return f"submitted batch {n}: {len(chosen)} files, {rules.gb(total)}"


def tick(now, dry_run):
    entries = load_backlog()
    if entries is None:
        log(f"no backlog imported in {STATE_DIR}; see --import-census")
        return 0
    state, _problem = load_state(now, dry_run)
    did = "paused"
    if not state["paused"]:
        batch = rules.open_batch(state)
        try:
            tdarr = fetch_tdarr(batch["files"] if batch else [])
        except Unreachable as e:
            tdarr, did = None, f"skip: Tdarr: {e}"
        if tdarr is not None:
            check_errors(state, tdarr, batch, now)
            if batch:
                try:
                    check_batch(state, batch, tdarr["rows"], entries, now)
                except Unreachable as e:
                    did = f"batch {batch['n']}: cannot check sizes: {e}"
            if state["paused"]:
                did = "paused: " + state["paused"]["reason"]
            elif rules.open_batch(state):
                b = rules.open_batch(state)
                did = did if did.startswith("batch") else \
                    f"batch {b['n']} in flight ({len(b['outcomes'])}/{len(b['files'])} done)"
            else:
                did = next_batch(state, entries, tdarr, now, dry_run)
        local = now.astimezone(ZONE)
        if rules.summary_due(state, local):
            day = local.date().isoformat()
            state["outbox"].append({"subject": "[silent] Marble: Tdarr backlog daily summary",
                                    "text": rules.summary_text(state, entries, now),
                                    "key": f"tdarr-backlog-summary-{day}"})
            state["summary_date"] = day
    failed = flush(state, dry_run)
    state["last_run"] = {"at": now.isoformat(), "did": did}
    log(did)
    if dry_run:
        log("dry run: wrote nothing")
        return 0
    try:
        save_state(state)
    except OSError as e:
        warn(f"cannot save the state: {e}")
        return 1
    return 1 if failed else 0


# ---------------------------------------------------------------- commands

def do_import(source, now, dry_run):
    if backlog_path().exists():
        warn(f"{backlog_path()} exists: the census is imported once. "
             f"Move it away first to import again")
        return 2
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text()
        entries = rules.parse_census(text.splitlines())
    except (OSError, rules.CensusError) as e:
        warn(f"cannot import {source}: {e}")
        return 2
    total = sum(e["size"] for e in entries)
    log(f"census: {len(entries)} {rules.BACKLOG_CLASS} files, {rules.gb(total)}")
    if dry_run:
        log("dry run: wrote nothing")
        return 0
    write_atomic(backlog_path(), "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))
    write_atomic(STATE_DIR / "import.json", json.dumps(
        {"at": now.isoformat(), "source": source, "files": len(entries), "bytes": total},
        indent=1) + "\n")
    log(f"imported into {backlog_path()}")
    return 0


def do_status(now):
    entries = load_backlog()
    if entries is None:
        print(f"no backlog imported in {STATE_DIR}")
        return 0
    path = state_path()
    try:
        state = rules.check_state(json.loads(path.read_text())) if path.exists() \
            else rules.fresh_state()
    except (OSError, ValueError) as e:
        print(f"cannot read {path}: {e} (the next run keeps it as state.json.bad)")
        return 1
    print(rules.status_text(state, entries, now))
    return 0


def do_pause(now, reason, resume, dry_run):
    if load_backlog() is None:
        warn(f"no backlog imported in {STATE_DIR}")
        return 2
    state, _ = load_state(now, dry_run)
    if resume:
        if not rules.resume(state, now):
            log("not paused")
            return 0
        log("resumed: the next run checks the gates and goes on with small batches")
    else:
        rules.pause(state, reason, now, by="hand")
        log(f"paused: {state['paused']['reason']}")
    if dry_run:
        log("dry run: wrote nothing")
        return 0
    save_state(state)
    return 0


def main(argv=None, now=None):
    parser = argparse.ArgumentParser(prog="tdarr-backlog.py",
                                     description="Feed the census backlog to Tdarr, slowly.")
    parser.add_argument("--dry-run", action="store_true", help="print, write nothing")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true")
    group.add_argument("--resume", action="store_true")
    group.add_argument("--pause", metavar="REASON")
    group.add_argument("--import-census", metavar="FILE")
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    if args.import_census:
        return do_import(args.import_census, now, args.dry_run)
    if args.status:
        return do_status(now)
    if args.resume or args.pause:
        return do_pause(now, args.pause, args.resume, args.dry_run)
    return tick(now, args.dry_run)


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
