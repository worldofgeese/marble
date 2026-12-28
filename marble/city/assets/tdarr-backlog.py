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
2. Read Tdarr (the rows of the batch in flight, then nodes, queue, staged files
   and the newest error rows); any answer of an unexpected shape skips the run.
   A new error row that is not an outcome of the batch in flight pauses, unless
   it is a deliberate rejection by our plugins of a backlog file.
3. Check the batch in flight. A finished file must be within the size bounds of
   the work Tdarr's row said it needed, and a Transcode success must have a new
   mtime. A deliberate rejection by our decision or verifier plugin marks the
   file needs-attention and pauses past the limits (more than 5% of the last 50
   backlog files, or 3 in a row); on a file under 1 MB such a rejection only
   needs attention (no limits). Every other error pauses at once, on any file.
   A batch open 12 h since its submit or the last resume pauses
   (--abandon-batch closes it by hand).
4. With no batch in flight, check the gates (quiet hours 04:00-06:30 in
   Europe/Copenhagen, the tdarr-node auto-update window 23:30-01:00 UTC, Tdarr
   busy or its node paused, Jellyfin playing, NAS load,
   free space, tdarr-cache, video share snapshots and #recycle). All clear:
   re-check the next files' size, mtime and inode against the census on the
   NAS, and submit the batch. Read the rows back: a batch Tdarr did not fully
   take, or a submit that failed after it may have reached Tdarr, pauses with
   the batch kept for a re-check.
5. Mail the daily summary after 08:00; save the state, then send the mail.

Skipping is silent; only pauses mail. A mail that fails stays in the state's
outbox and goes on the next run (`--dedup` makes a resend harmless). An
unexpected exception mails too, once a day per cause; a state that cannot be
saved mails once a day.

Commands (in the city, `podman exec -w /srv/marble/city marble python3 ...`):
  assets/tdarr-backlog.py                     one run (what the order does;
                                              without an imported census it does nothing)
  assets/tdarr-backlog.py --dry-run           one run that prints and writes nothing
  assets/tdarr-backlog.py --status            progress from the state, no network
  assets/tdarr-backlog.py --resume            clear a pause
  assets/tdarr-backlog.py --pause "<why>"     stop submitting until --resume
  assets/tdarr-backlog.py --abandon-batch "<why>"
                                              close the open batch by hand: files that
                                              never ended go back once, or need attention
  assets/tdarr-backlog.py --import-census -   one-time import of census.jsonl from stdin
"""
import argparse
import fcntl
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True  # no __pycache__ in the city
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "steps"))
from workflows import budget, deadline, run, time_left  # noqa: E402
from _common import clip  # noqa: E402
from marble_core.domain import tdarr_backlog as rules  # noqa: E402
from marble_core.domain import tdarr_reconciliation as reconciliation  # noqa: E402
from marble_core.domain import tdarr_cursor as cursor  # noqa: E402
from marble_core.domain import tdarr_rollout as rollout  # noqa: E402
from marble_core.domain import tdarr_read_retry as read_retry  # noqa: E402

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
# A submit needs this much of the run left: the submit and its check of the
# queued rows. Less than that, the batch waits for the next run.
SUBMIT_NEEDS = 30
# --pause, --resume, --abandon-batch and --import-census wait this long for a run to finish.
LOCK_WAIT = ORDER_TIMEOUT + 30
RUN_START = time.monotonic()  # main() resets it; the quiet re-check adds the time since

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
echo @@recycle
if [ -e '/volume1/video/#recycle' ]; then
  sudo -n du -sxk '/volume1/video/#recycle' 2>/dev/null | tail -n 1
else echo none; fi
sudo -n true 2>/dev/null || echo @@nosudo
echo @@jellyfin
j=$(sudo -n /usr/local/bin/docker inspect -f '{{.State.Running}} {{.State.Pid}}' jellyfin 2>/dev/null) \
  || j=error
echo "$j"
set -- $j
if [ "$1" = true ]; then
  # Where the container mounts the video share; a file open under one of those
  # (or under /volume1/video itself) is a library file.
  pats=(-e '-> /volume1/video/')
  echo @@mounts
  while IFS='|' read -r src dst; do
    case "$src" in /volume1/video|/volume1/video/*) echo "$dst"; pats+=(-e "-> ${dst%/}/");; esac
  done < <(sudo -n /usr/local/bin/docker inspect \
           -f '{{range .Mounts}}{{.Source}}|{{.Destination}}{{println}}{{end}}' jellyfin 2>/dev/null)
  # Jellyfin and every process below it (ffmpeg); no list when ps fails.
  pids=$(set -o pipefail; ps -e -o pid= -o ppid= | awk -v r="$2" '{pp[$1]=$2} END {d[r]=1;
      do {c=0; for (k in pp) if (!(k in d) && (pp[k] in d)) {d[k]=1; c=1}} while (c);
      for (k in d) print k}') || pids=
  media= ok=0 rootok=0 n=0
  for p in $pids; do
    n=$((n + 1))
    if fds=$(sudo -n ls -l "/proc/$p/fd" 2>/dev/null); then
      ok=$((ok + 1)); [ "$p" = "$2" ] && rootok=1
      media="$media$(printf '%s\n' "$fds" | grep -F "${pats[@]}" | sed 's/.*-> //')
"
    fi
  done
  # How many fd lists were read, 1 when Jellyfin's own was among them, and how
  # many processes there were: one unread list blocks the batch.
  echo @@fdok; echo "$ok $rootok $n"
  echo @@media; printf '%s' "$media" | grep -v '^$' | sort -u
fi
echo @@end
"""


def stat_script(root=rules.SHARE_ROOT):
    """One "<size> <mtime> <inode>" or "missing" line per path read from stdin."""
    return (r'while IFS= read -r p; do s=$(stat -c "%s %Y %i" -- ' + sh_quote(root)
            + r'"$p" 2>/dev/null) || s=missing; echo "$s"; done')


class Unreachable(Exception):
    """A source did not answer."""


class TransientRead(Unreachable):
    """A read-only request may be retried after a persisted delay."""


class Fatal(Exception):
    """The run must stop without saving the state."""


class Busy(Exception):
    """Another run holds the state lock."""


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
    except urllib.error.HTTPError as e:
        e.close()
        if path in {"/api/v2/get-nodes", "/api/v2/client/status-tables", "/api/v2/cruddb"} \
                and e.code in {408, 429, 500, 502, 503, 504}:
            raise TransientRead(f"{path}: HTTP {e.code}") from e
        raise Unreachable(f"{path}: HTTP {e.code}") from e
    except (OSError, ValueError) as e:  # bad JSON is not a transient network failure
        cause = e.reason if isinstance(e, urllib.error.URLError) else e
        if path in {"/api/v2/get-nodes", "/api/v2/client/status-tables", "/api/v2/cruddb"} \
                and (isinstance(cause, (TimeoutError, ConnectionError, socket.gaierror))
                     or isinstance(cause, OSError) and cause.errno in {101, 110, 111, 104, 113}):
            raise TransientRead(f"{path}: network unavailable") from e
        raise Unreachable(f"{path}: {e}") from e


def table(name, size, sort=None, start=0):
    return http("/api/v2/client/status-tables", {"data": {
        "start": start, "pageSize": size, "filters": [],
        "sorts": [{"id": sort, "desc": True}] if sort else [],
        "opts": {"table": name}}})


def crud(collection, mode, doc=None):
    data = {"collection": collection, "mode": mode}
    if doc is not None:
        data["docID"] = doc
    return http("/api/v2/cruddb", {"data": data})


def file_rows(paths):
    """{census path: Tdarr FileJSONDB row or None} (read-only getById)."""
    try:
        rows = {p: rules.check_row(crud("FileJSONDB", "getById", rules.tdarr_id(p)))
                for p in paths}
    except rules.Shape as e:
        raise Unreachable(str(e)) from e
    if any(r is not None and r["_id"] != rules.tdarr_id(p) for p, r in rows.items()):
        raise Unreachable("Tdarr answered a file row for another file")
    return rows


def read_error_rows():
    """Read a stable, complete error table or refuse to advance the cursor."""
    def scan():
        rows, total = [], None
        while total is None or len(rows) < total:
            page = rules.check_table(table("table3", ERROR_ROWS, "lastTranscodeDate",
                                           start=len(rows)), "errors")
            if total is None:
                total = page["totalCount"]
                if total < 0 or total > 5000:
                    raise Unreachable("error table exceeds safe observation limit")
            elif page["totalCount"] != total:
                raise Unreachable("error table changed while paging")
            part = page["array"]
            if len(part) > ERROR_ROWS or len(rows) + len(part) > total or not part and len(rows) < total:
                raise Unreachable("incomplete error table page")
            rows.extend(part)
        keys = [(r.get("_id"), rules.ms(r.get("lastTranscodeDate"))) for r in rows]
        if (any(not isinstance(k[0], str) or not k[0] or not 0 < k[1] < float("inf")
                for k in keys) or len({k[0] for k in keys}) != len(keys)):
            raise Unreachable("ambiguous or duplicate error rows")
        return rows

    first, second = scan(), scan()
    def identity(rows):
        return [(r.get("_id"), rules.ms(r.get("lastTranscodeDate")),
                 r.get("transcodeErrorReason")) for r in rows]
    if identity(first) != identity(second):
        raise Unreachable("error table changed during verification")
    return second


def fetch_tdarr(batch_paths):
    """What a run reads from Tdarr 3.12: table1 is the queue, table3 the
    transcode errors (newest first), StagedJSONDB the files being processed.
    The batch rows come first: a batch file that errors between the two reads
    then shows in both, and its error row is the batch's, not news. A reply of
    an unexpected shape is Unreachable: the run skips."""
    rows = file_rows(batch_paths)
    try:
        return {"rows": rows,
                "nodes": rules.check_nodes(http("/api/v2/get-nodes"), NODE_NAME),
                "queue": rules.check_table(table("table1", 1), "queue"),
                "staged": rules.check_staged(crud("StagedJSONDB", "getAll")),
                "errors": read_error_rows()}
    except rules.Shape as e:  # fail closed: an answer we do not know is no answer
        raise Unreachable(str(e)) from e


def submit(paths):
    """Ask Tdarr to process these files: the only write this controller makes."""
    http("/api/v2/bulk-update-files", {"data": {
        "fileIds": [rules.tdarr_id(p) for p in paths],
        "updatedObj": {"TranscodeDecisionMaker": "Queued"}}}, raw=True)


def never_sent(error):
    """True when a failed submit cannot have reached Tdarr: the connection was
    refused or the name did not resolve. Any other failure (a timeout, an HTTP
    error) may have come after Tdarr applied the update."""
    cause = error.__cause__
    if isinstance(cause, urllib.error.URLError) and not isinstance(cause, urllib.error.HTTPError):
        cause = cause.reason
    return isinstance(cause, (ConnectionRefusedError, socket.gaierror))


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
    """{census path: (size, mtime, inode) or None} as the NAS sees the files now."""
    if not paths:
        return {}
    out = ssh_mother(f"timeout {SSH_TIMEOUT - 5} bash -c {sh_quote(stat_script())}",
                     "".join(p + "\n" for p in paths)).splitlines()
    if len(out) != len(paths):
        raise Unreachable(f"stat answered {len(out)} lines for {len(paths)} files")
    found = {}
    for path, line in zip(paths, out):
        parts = line.split()
        if line.strip() == "missing":
            found[path] = None
        elif len(parts) == 3 and all(x.isdigit() for x in parts):
            found[path] = tuple(int(x) for x in parts)
        else:
            raise Unreachable(f"stat answered {clip(line, 80)!r} for {path}")
    return found


FINGERPRINT = """
import hashlib,json,os,sys
from pathlib import Path
p=Path(json.load(sys.stdin))
root=Path('/volume1/video')
if p.resolve(strict=True)!=p or root not in p.parents or not p.is_file(): raise SystemExit(2)
def ident():
 s=p.stat()
 return dict(device=s.st_dev,inode=s.st_ino,bytes=s.st_size,mtime_ns=s.st_mtime_ns,ctime_ns=s.st_ctime_ns)
before=ident()
h=hashlib.sha256()
with p.open('rb') as f:
 for chunk in iter(lambda:f.read(1048576),b''): h.update(chunk)
if ident()!=before: raise SystemExit(2)
print(json.dumps(dict(before,sha256=h.hexdigest())))
"""


def fingerprint_file(path):
    try:
        value = json.loads(ssh_mother("python3 -B -c " + sh_quote(FINGERPRINT),
                                      json.dumps(rules.nas_path(path))))
        if not rollout.generation(value):
            raise ValueError("invalid fingerprint")
        return value
    except (ValueError, TypeError):
        raise Unreachable("source fingerprint unavailable") from None


def admitted_paths():
    command = ("python3 -B /volume1/homes/taohansen/docker/tdarr/recovery/"
               "production_gate.py --list")
    try:
        paths = json.loads(ssh_mother(command, ""))
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise ValueError("invalid admission list")
        return set(paths)
    except (ValueError, TypeError):
        raise Unreachable("production admission list unavailable") from None


def rollout_ready(state, now):
    """Advance only after native post-checks bind every submitted generation."""
    batches = [b for b in state["batches"] if b.get("admissions") and b.get("closed")
               and not (b.get("rollout_verified") or b.get("rollout_accounted"))]
    if not batches:
        return True
    batch = batches[0]
    if not batch["files"] or set(batch["admissions"]) != set(batch["files"]) \
            or set(batch["outcomes"]) != set(batch["files"]) \
            or any(v != "ok" for v in batch["outcomes"].values()) \
            or len(batch["outcomes"]) != len(batch["files"]):
        state.setdefault("rollout", {})["tier"] = 1
        stop(state, f"batch {batch['n']} needs independent review before further dispatch", now)
        return False
    request = [{"path": rules.nas_path(p), "admission": batch["admissions"][p]}
               for p in batch["files"]]
    try:
        command = ("python3 -B /volume1/homes/taohansen/docker/tdarr/recovery/"
                   "production_disposition.py --outcomes")
        evidence = json.loads(ssh_mother(command, json.dumps(request)))
    except (Unreachable, ValueError, TypeError):
        return False
    records = [evidence.get(r["path"], {}) for r in request] if isinstance(evidence, dict) else []
    if len(records) != len(request) or not all(r.get("verified") is True for r in records):
        return False
    tier = rollout.limit(state)
    if batch.get("rollout_tier", tier) != tier or len(records) > tier:
        state.setdefault("rollout", {})["tier"] = 1
        stop(state, f"batch {batch['n']} rollout tier differs from dispatch", now)
        return False
    admissions = list(batch["admissions"].values())
    if not all(isinstance(a, dict) and rollout.digest(a.get("policy")) and a.get("route") in ("cpu", "qsv")
               for a in admissions):
        return False
    bindings = {(a["policy"], a["route"]) for a in admissions}
    if len(bindings) != 1:
        return False
    policy, route = next(iter(bindings))
    if not rollout.digest(policy) or route not in ("cpu", "qsv"):
        return False
    prior = state.get("rollout") or {}
    if tier > 1 and (prior.get("policy"), prior.get("route")) != (policy, route):
        state.setdefault("rollout", {})["tier"] = 1
        stop(state, f"batch {batch['n']} policy or route differs from rollout", now)
        return False
    if not all(r.get("route_device_verified") is True for r in records):
        return False
    device = all(r.get("device_verified") is True for r in records)
    if tier == 1 and not device:
        return False
    if len(records) < tier:
        # A short tail is fully accounted for, but cannot advance a tier.
        batch["rollout_accounted"] = now.isoformat()
        return True
    if not rollout.record_clean_batch(state, ["verified"] * len(records), device):
        return False
    state["rollout"].update(policy=policy, route=route)
    batch["rollout_verified"] = now.isoformat()
    return True


def route_matrix_ready(state):
    """Recheck the signed route matrix before dispatching an expanded tier."""
    if rollout.limit(state) == 1:
        return True
    control = state.get("rollout") or {}
    policy, route = control.get("policy"), control.get("route")
    if not rollout.digest(policy) or route not in ("cpu", "qsv"):
        return False
    command = ("python3 -B /volume1/homes/taohansen/docker/tdarr/recovery/"
               "production_disposition.py --device-matrix")
    try:
        return json.loads(ssh_mother(command, json.dumps({"policy": policy, "route": route}))) is True
    except (Unreachable, ValueError, TypeError):
        return False


def batch_route_matches(state, admission):
    control = state.get("rollout") or {}
    return rollout.digest(control.get("policy")) and control.get("route") in ("cpu", "qsv") \
        and (admission.get("policy"), admission.get("route")) == (control["policy"], control["route"])


def read_admissions(paths):
    """Ask the NAS gate to revalidate signed, protected per-generation evidence."""
    if not paths:
        return {}
    command = ("python3 -B /volume1/homes/taohansen/docker/tdarr/recovery/"
               "production_gate.py --check")
    try:
        result = json.loads(ssh_mother(command, json.dumps([rules.nas_path(p) for p in paths])))
        if not isinstance(result, dict):
            raise ValueError("invalid admission response")
        return {p: result[rules.nas_path(p)] for p in paths
                if rules.nas_path(p) in result and isinstance(result[rules.nas_path(p)], dict)}
    except (ValueError, TypeError):
        raise Unreachable("production admission evidence unavailable") from None


def sh_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


# ---------------------------------------------------------------- state and mail

def backlog_path():
    return STATE_DIR / "backlog.jsonl"


def state_path():
    return STATE_DIR / "state.json"


def lock_path():
    return STATE_DIR / "lock"


@contextmanager
def locked(wait):
    """Hold the state lock: one writer at a time (an order run, or --pause,
    --resume, --import-census by hand). Busy when it is still held after wait
    seconds."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(lock_path(), "a") as handle:
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise Busy(f"{lock_path()} is held by another run") from None
                time.sleep(1)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load_backlog():
    """The imported backlog entries, None when nothing was imported. Fatal when
    backlog.jsonl cannot be read."""
    try:
        lines = backlog_path().read_text().splitlines()
    except FileNotFoundError:
        return None
    try:
        entries = [json.loads(line) for line in lines if line.strip()]
        if not all(isinstance(e, dict) and isinstance(e.get("path"), str)
                   and isinstance(e.get("size"), int) for e in entries):
            raise ValueError("a line lacks path or size")
    except ValueError as e:
        raise Fatal(f"cannot read {backlog_path()}: {clip(e, 200)}") from e
    return entries


def load_state(now, dry_run):
    """(state, problem). The import writes the first state.json. A state that
    is missing after that, or cannot be read, is replaced by a fresh, paused
    one (an unreadable one is kept as state.json.bad first): the census
    re-check stops a file that Tdarr already rewrote from going again (its
    size and mtime changed)."""
    path = state_path()
    if not path.exists():
        problem = f"{path.name} is missing"
        warn(problem)
        state = rules.fresh_state()
        state["outbox"].append(rules.pause(
            state, f"the state file is missing ({problem}); the new state starts empty", now))
        return state, problem
    try:
        raw = path.read_text()
        state = rules.check_state(json.loads(raw))
    except (OSError, ValueError) as e:
        problem = f"cannot read {path.name}: {clip(e, 200)}"
    else:
        if state["version"] == 1:
            digest = hashlib.sha256(raw.encode()).hexdigest()
            backup = path.with_name(f"state.v1.{digest}.json")
            if not dry_run:
                try:
                    if backup.exists():
                        if backup.read_text() != raw:
                            raise OSError("existing migration backup differs")
                    else:
                        old_umask = os.umask(0o077)
                        try:
                            write_atomic(backup, raw)
                        finally:
                            os.umask(old_umask)
                except OSError as error:
                    raise Fatal(f"cannot preserve pre-migration state: {error}") from error
            state["version"] = rules.STATE_VERSION
            state.setdefault("verification_history", [])
            state.setdefault("held_imports", {})
            state.setdefault("error_dispositions", {})
            if state.get("errors_seen_ms") is not None and "errors_seen_ids" not in state:
                note = rules.pause(state, "error cursor lacks tie evidence; reconciliation is required", now)
                if note:
                    state["outbox"].append(note)
            return state, None
        return state, None
    warn(problem)
    if dry_run:
        log("would keep the bad state as state.json.bad and start a paused one")
    else:
        try:
            shutil.copy2(path, path.with_name("state.json.bad"))
            warn("kept the bad state as state.json.bad")
        except OSError as e:  # never overwrite the only copy
            raise Fatal(f"cannot keep a copy of the bad state, so it stays as it is: {e}") from e
    state = rules.fresh_state()
    note = rules.pause(state, f"the state file was unreadable ({problem}); a copy is "
                              f"state.json.bad and the new state starts empty", now)
    state["outbox"].append(note)
    return state, problem


def write_atomic(path, text):
    """Write, fsync and rename, so a crash leaves the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # a full disk leaves no temp file per run
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def save_state(state):
    write_atomic(state_path(), json.dumps(state, indent=1, sort_keys=True) + "\n")


def mail(note, dry_run):
    if dry_run:
        print(f"would mail: {note['subject']}\n  key: {note['key']}\n  {note['text']}")
        return
    if note["key"].startswith("tdarr-backlog-summary-"):
        from marble_core.adapters.gc_mail import GcMailNotifier
        from marble_core.ports.notify import Notice
        GcMailNotifier().record(Notice(note["subject"], note["text"], False,
                                      note["key"], "tdarr-summary"))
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

def check_errors(state, tdarr, entries, now):
    """New error rows that are not outcomes of the batch in flight pause on
    the first one, except a deliberate rejection by our plugins of a backlog
    file: that file needs attention, and counts against the plugin error
    limits. The first run (and the first after a resume) sets the baseline."""
    rows = tdarr["errors"]
    if state["errors_seen_ms"] is None:
        state["errors_seen_ms"] = rules.newest(rows)
        state["errors_seen_ids"] = sorted(r["_id"] for r in rows
                                          if rules.ms(r.get("lastTranscodeDate"))
                                          == state["errors_seen_ms"])
        log(f"error baseline: {len(rows)} rows, newest {state['errors_seen_ms']:.0f}")
        return
    if "errors_seen_ids" not in state:
        stop(state, "error cursor lacks tie evidence; reconciliation is required", now)
        return
    new = rules.new_errors(rows, state["errors_seen_ms"], state)
    backlog = {rules.tdarr_id(e["path"]): e["path"] for e in entries}
    news = []
    for row in sorted(new, key=lambda r: rules.ms(r.get("lastTranscodeDate"))):
        path, reason = backlog.get(row.get("_id")), row.get("transcodeErrorReason")
        category, code = rules.result_category(reason)
        receipt = {"at": now.isoformat(), "row_ms": rules.ms(row.get("lastTranscodeDate")),
                   "category": category, "code": code, "reason": clip(str(reason or ""), 300)}
        receipt_key = json.dumps([receipt["row_ms"], row["_id"]], separators=(",", ":"))
        state.setdefault("error_dispositions", {})[receipt_key] = receipt
        if path is None and category in {"content", "verify"}:
            state.setdefault("held_imports", {})[str(row["_id"])] = receipt
            if category == "verify":
                note_plugin_error(state, now)
            continue
        if not rules.plugin_error(reason):
            news.append(row)
            continue
        state["files"][path] = {"batch": None, "at": now.isoformat(),
                                "row_ms": rules.ms(row.get("lastTranscodeDate")),
                                "status": "needs-attention", "reason": clip(str(reason), 300)}
        log(f"{path}: needs-attention (a plugin error outside a batch)")
        if rules.result_category(reason)[0] == "verify":
            note_plugin_error(state, now)
    new = news
    if new:
        named = "; ".join(f"{clip(r.get('transcodeErrorReason') or 'no reason', 120)} "
                          f"({Path(str(r.get('_id'))).name})" for r in new[:rules.SHOWN])
        stop(state, f"{len(new)} new Tdarr error row(s) outside the batch in flight: "
                    f"{named}", now)
    newest = max(state["errors_seen_ms"], rules.newest(rows))
    old_ids = set(state["errors_seen_ids"]) if newest == state["errors_seen_ms"] else set()
    old_ids.update(r["_id"] for r in rows if rules.ms(r.get("lastTranscodeDate")) == newest)
    state["errors_seen_ms"], state["errors_seen_ids"] = newest, sorted(old_ids)


def taken(row, batch, path):
    """True when Tdarr's row shows it took the submit: Queued now, seen Queued
    by an earlier run, or its decision or date differ from what the row showed
    just before the submit (batch["before"]). A batch from before that record
    falls back to: written since the submit."""
    if not row:
        return False
    if row.get("TranscodeDecisionMaker") == "Queued" or path in batch.get("seen_queued", []):
        return True
    before = batch.get("before", {}).get(path)
    if before is not None:
        return rules.moved(row, before)
    return rules.ms(row.get("lastTranscodeDate")) >= batch["submitted_ms"] - rules.SUBMIT_SLACK_MS


def verify_submit(state, batch, rows, now):
    """Keep ambiguous submissions intact until every file is accounted for.

    A resume cannot establish that an unseen request was never applied. The
    caller must continue observing the original batch without resubmitting it.
    """
    for path in batch["files"]:
        if (rows.get(path) or {}).get("TranscodeDecisionMaker") == "Queued" \
                and path not in batch.setdefault("seen_queued", []):
            batch["seen_queued"].append(path)
    took = [p for p in batch["files"] if taken(rows.get(p), batch, p)]
    if len(took) == len(batch["files"]):  # clear, even after a failed submit
        batch["verified"] = True
        return None
    if not batch.get("held"):
        batch["held"] = now.isoformat()
        why = (f"the submit of batch {batch['n']} failed after it may have reached Tdarr "
               f"({batch['submit_error']})" if batch.get("submit_error")
               else f"Tdarr answered the submit of batch {batch['n']}")
        stop(state, f"{why}, and Tdarr shows {len(took)} of its {len(batch['files'])} files "
                    f"as taken; the batch is kept for reconciliation", now)
        return f"batch {batch['n']} held: Tdarr took {len(took)} of {len(batch['files'])}"
    return f"batch {batch['n']} remains held: Tdarr took {len(took)} of {len(batch['files'])}"


def check_batch(state, batch, rows, entries, now):
    """Record what Tdarr did with the batch's files; close it when all ended."""
    if not batch.get("verified"):
        line = verify_submit(state, batch, rows, now)
        if line:
            log(line)
        if batch not in state["batches"] or state["paused"]:
            return
    census = {e["path"]: e for e in entries}
    for path, admission in batch.get("admissions", {}).items():
        fp = admission["fingerprint"]
        if path in census:
            census[path] = dict(census[path], size=fp["bytes"],
                                mtime=fp["mtime_ns"] / 1_000_000_000, inode=fp["inode"])
    seen = batch.setdefault("seen_queued", [])
    ended = {}
    for path in batch["files"]:
        if path not in batch["outcomes"]:
            row = rows.get(path)
            if (row or {}).get("TranscodeDecisionMaker") == "Queued" and path not in seen:
                seen.append(path)
            kind, reason = rules.classify(
                row, batch["submitted_ms"],
                path in seen or rules.moved(row, batch.get("before", {}).get(path)))
            if kind != "pending":
                ended[path] = (kind, reason)
    finished = [p for p, (k, _) in ended.items() if k in rules.FINISHED]
    sizes = stat_files(finished) if finished else {}  # Unreachable: try again next run
    for path in finished:
        stale = rules.ms((rows.get(path) or {}).get("lastTranscodeDate")) \
            < batch["submitted_ms"] - rules.SUBMIT_SLACK_MS
        if ended[path][0] == "ok" and stale and sizes.get(path) is not None \
                and not rules.replaced(census[path], sizes[path], batch["submitted_ms"]):
            # An old success row and an old file: Tdarr has not done it yet. A
            # batch that stays like this pauses as stuck below.
            del ended[path]
    # In the order Tdarr ended them, so "in a row" means in a row.
    order = sorted(ended, key=lambda p: rules.ms((rows.get(p) or {}).get("lastTranscodeDate")))
    for path in order:
        kind, reason = ended[path]
        before = state["files"].get(path) or {}
        work = before.get("work") or rules.expected_work(None, census[path]["size"])
        record = {"batch": batch["n"], "at": now.isoformat(), "work": work,
                  "row_ms": rules.ms((rows.get(path) or {}).get("lastTranscodeDate"))}
        if kind in rules.FINISHED:
            stat = sizes.get(path)
            if stat is not None and kind == "ok" \
                    and not rules.replaced(census[path], stat, batch["submitted_ms"]):
                record.update(status="error", reason="Tdarr reports Transcode success, but "
                                                     "the file was not replaced")
                stop(state, f"Tdarr reports Transcode success for {path}, but the file on "
                            f"the NAS is not newer than the census and the submit", now)
                kind = "error"
            elif stat is None or not rules.size_ok(census[path]["size"], stat[0], work):
                found = "gone" if stat is None else rules.gb(stat[0])
                record.update(status="size-mismatch",
                              reason=f"census {rules.gb(census[path]['size'])}, now {found}")
                stop(state, f"{path} finished at {found}, outside {work['min']:g}-"
                            f"{work['max']:g}x of its census size "
                            f"{rules.gb(census[path]['size'])} ({work['kind']} work)", now)
                kind = "size-mismatch"
            else:
                record.update(status=kind, size=stat[0])
        elif kind == "plugin-error" and census[path]["size"] < rules.TINY \
                and rules.result_category(reason)[0] == "content":
            # A file under 1 MB is most likely broken: our plugins' rejection of
            # it needs attention but does not count against the plugin error
            # limits. Any other error on it pauses, as on every file.
            kind = "tiny-error"
            record.update(status="needs-attention", reason=clip(reason, 300))
        elif kind == "plugin-error":
            record.update(status="needs-attention", reason=clip(reason, 300))
        else:
            record.update(status="error" if kind == "error" else "gone", reason=clip(reason, 300))
            stop(state, f"Tdarr {'error' if kind == 'error' else 'lost the row'} for backlog "
                        f"file {path}: {clip(reason, 200)}", now)
        state["files"][path] = record
        batch["outcomes"][path] = kind
        retry = state.get("retry_requests", {}).get(path)
        if retry and retry.get("status") == "submitted" and retry.get("batch") == batch["n"]:
            retry.update(status="observed", outcome=kind, ended=now.isoformat())
        log(f"batch {batch['n']}: {path}: {record['status']}")
        if kind == "plugin-error":
            if rules.result_category(reason)[0] == "verify":
                note_plugin_error(state, now)
            else:
                state["streak"] = 0
        else:
            state["history"] = (state["history"] + [kind])[-rules.VERIFY_WINDOW:]
            if kind == "ok":
                verified = state.setdefault("verification_history", [])
                state["verification_history"] = (verified + ["ok"])[-rules.VERIFY_WINDOW:]
            state["streak"] = state["streak"] + 1 if kind in rules.FINISHED else 0
    if len(batch["outcomes"]) == len(batch["files"]):
        batch["closed"] = now.isoformat()
        log(f"batch {batch['n']} done: " + ", ".join(
            f"{k} {list(batch['outcomes'].values()).count(k)}"
            for k in sorted(set(batch["outcomes"].values()))))
    elif now - rules.stuck_since(state, batch) > rules.STUCK_AFTER:
        stop(state, f"batch {batch['n']} is not done "
                    f"{rules.STUCK_AFTER.total_seconds() / 3600:.0f} hours after its submit "
                    f"or the last resume ({len(batch['outcomes'])} of {len(batch['files'])} "
                    f"files ended). To give it up: --abandon-batch \"<why>\"", now)


def note_plugin_error(state, now):
    """Count an output verification failure, excluding ordinary content holds."""
    state["history"] = (state["history"] + ["plugin-error"])[-rules.VERIFY_WINDOW:]
    verified = state.setdefault("verification_history", [])
    state["verification_history"] = (verified + ["plugin-error"])[-rules.VERIFY_WINDOW:]
    state["streak"] = 0
    breach = rules.verify_breach(state["verification_history"])
    if breach:
        stop(state, breach, now)


def elapsed():
    return timedelta(seconds=time.monotonic() - RUN_START)


def next_batch(state, entries, tdarr, now, dry_run):
    """Submit the next batch when every gate is clear. Returns what it did."""
    local = now.astimezone(ZONE)
    size = rollout.limit(state)
    if not rollout_ready(state, now):
        return "skip: previous batch needs verified acceptance or device evidence"
    if not route_matrix_ready(state):
        return "skip: current route needs signed projector matrix evidence"
    try:
        admitted = admitted_paths()
    except Unreachable as e:
        return f"skip: {e}"
    candidates = rules.pick([e for e in entries if rules.nas_path(e["path"]) in admitted],
                            state["files"], 2 * size)
    retry = None
    for path, request in sorted(state.get("retry_requests", {}).items()):
        if request.get("status") == "requested":
            retry = path
            candidates = [e for e in entries if e["path"] == path]
            break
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
    grew = rules.recycle_grew(state.get("recycle"), facts["recycle"])
    if grew:  # something deleted library files since the last batch: a person looks
        stop(state, grew, now)
        return "paused: " + grew
    staged = {str(r.get("_id")) for r in tdarr["staged"]}
    try:
        stats = stat_files([e["path"] for e in candidates])
        rows = file_rows([e["path"] for e in candidates])
        admissions = read_admissions([e["path"] for e in candidates])
    except Unreachable as e:
        return f"skip: {e}"
    chosen = []
    for entry in candidates:
        path = entry["path"]
        admission = admissions.get(path) or {}
        fingerprint = admission.get("fingerprint")
        if not rollout.generation(fingerprint) or not rollout.digest(admission.get("policy")) \
                or not rollout.digest(admission.get("receipt_sha256")) \
                or not rollout.digest(admission.get("manifest_sha256")) \
                or admission.get("route") not in ("cpu", "qsv"):
            continue
        if size > 1 and not batch_route_matches(state, admission):
            continue
        if retry:
            if not rollout.eligible(state["retry_requests"][path], fingerprint, admission["policy"]):
                continue
            why = None  # The explicitly requested generation replaces the old census identity.
        else:
            why = rules.census_check(entry, stats.get(path))
        actual = stats.get(path)
        if why is None and (not actual or (fingerprint["bytes"], fingerprint["mtime_ns"] // 1_000_000_000,
                          fingerprint["inode"]) != tuple(actual)):
            continue
        if why is None and not rows.get(path):
            why = "unknown"
        if why is None and (rows[path].get("TranscodeDecisionMaker") == "Queued"
                            or rules.tdarr_id(path) in staged):
            log(f"{path}: already queued or in work in Tdarr, not this time")
            continue  # Tdarr has it already; it is not ours to count
        if why:
            state["files"][path] = {"status": why, "at": now.isoformat(), "batch": None,
                                    "reason": {"changed": "size, mtime or inode differ from "
                                                          "the census",
                                               "missing": "not on the NAS",
                                               "unknown": "Tdarr has no row for it"}[why]}
            log(f"{'would skip' if dry_run else 'skipped'} {path}: {why}")
            continue
        if retry:
            entry = dict(entry, size=fingerprint["bytes"],
                         mtime=fingerprint["mtime_ns"] / 1_000_000_000, inode=fingerprint["inode"])
        entry = dict(entry, work=rules.expected_work(rows[path], entry["size"]))
        chosen.append(dict(entry, admission=admission))
        if len(chosen) == size:
            break
    if not chosen:
        return "no candidate matched the census this time"
    total = sum(e["size"] for e in chosen)
    # The checks took time: the clock and the actual batch, once more, now.
    at = now + elapsed()
    late = rules.early_gates([], at.astimezone(ZONE), total)
    if late:
        return "skip: " + "; ".join(late)
    left = time_left()
    if left is not None and left < SUBMIT_NEEDS:
        return f"skip: {left:.0f} s left in this run, a submit needs {SUBMIT_NEEDS}"
    if dry_run:
        for entry in chosen:
            work = entry["work"]
            log(f"would queue {rules.tdarr_id(entry['path'])} ({rules.gb(entry['size'])}; "
                f"{work['kind']} work, size {work['min']:g}-{work['max']:g}x)")
        n = rules.new_batch_number(dict(state))  # a copy: the number is not taken
        return f"would submit batch {n}: {len(chosen)} files, {rules.gb(total)}"
    n = rules.new_batch_number(state)  # n, and never again, even when the batch is dropped
    batch = {"n": n, "submitted": at.isoformat(), "submitted_ms": int(at.timestamp() * 1000),
             "files": [e["path"] for e in chosen], "bytes": total, "outcomes": {},
             "closed": None, "verified": False, "recycle": facts["recycle"],
             "rollout_tier": rollout.limit(state),
             "before": {e["path"]: rules.row_before(rows[e["path"]]) for e in chosen},
             "admissions": {e["path"]: e["admission"] for e in chosen}}
    state["batches"].append(batch)
    for entry in chosen:
        state["files"][entry["path"]] = {"status": "queued", "batch": n, "at": at.isoformat(),
                                         "work": entry["work"]}
    if retry:
        state["retry_requests"][retry].update(status="submitted", batch=n)
    try:
        save_state(state)  # recorded before the submit: never a batch Tdarr has and we lack
    except OSError as e:
        state["batches"].remove(batch)
        for entry in chosen:
            del state["files"][entry["path"]]
        if retry:
            state["files"][retry] = state["retry_requests"][retry]["previous"]
            state["retry_requests"][retry].update(status="requested")
            state["retry_requests"][retry].pop("batch", None)
        return f"skip: cannot save the state before the submit, so no batch: {clip(e, 200)}"
    try:
        submit(batch["files"])
    except Unreachable as e:
        if never_sent(e):
            state["batches"].remove(batch)
            for entry in chosen:
                del state["files"][entry["path"]]
            if retry:
                state["files"][retry] = state["retry_requests"][retry]["previous"]
                state["retry_requests"][retry].update(status="requested")
                state["retry_requests"][retry].pop("batch", None)
            return f"submit failed before it reached Tdarr, batch {n} dropped: {e}"
        batch["submit_error"] = clip(e, 200)  # Tdarr may have it: the rows tell
        warn(f"submit of batch {n} failed, checking whether Tdarr took it: {e}")
    state["last_submit"] = at.isoformat()
    state["recycle"] = facts["recycle"]
    try:
        line = verify_submit(state, batch, file_rows(batch["files"]), now)
    except Unreachable as e:
        if batch.get("submit_error"):  # neither the submit nor the read-back is clear
            batch["held"] = now.isoformat()
            stop(state, f"the submit of batch {n} failed after it may have reached Tdarr "
                        f"({batch['submit_error']}), and reading the rows back failed too "
                        f"({clip(e, 120)}); the batch is kept and checked again after the "
                        f"resume", now)
            return f"batch {n} held: submit and read-back both failed"
        return f"submitted batch {n} ({len(chosen)} files, {rules.gb(total)}); " \
               f"the next run checks Tdarr took it ({e})"
    if line:
        return line
    return f"submitted batch {n}: {len(chosen)} files, {rules.gb(total)}"


def tick(now, dry_run):
    """One run. An exception nobody expected does not die quietly: it mails
    (once a day per error), and the state stays as the last good run left it."""
    try:
        return tick_once(now, dry_run)
    except Exception as e:  # noqa: BLE001 - the last line of defence
        warn(f"unexpected error: {type(e).__name__}: {e}")
        note = rules.crash_mail(e, now.astimezone(ZONE).date().isoformat())
        try:
            mail(note, dry_run)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as m:
            warn(f"cannot mail {note['key']} either: {m}")
        return 1


def tick_once(now, dry_run):
    if dry_run:  # a dry run reads only, so it takes no lock
        return tick_locked(now, dry_run)
    if not STATE_DIR.exists() or not backlog_path().exists():
        warn(f"no backlog imported in {STATE_DIR}; nothing to do. See --import-census")
        return 0
    try:
        with locked(0):
            return tick_locked(now, dry_run)
    except Busy as e:
        log(f"skip: {e}")  # an earlier run, or a pause by hand, is still at work
        return 0


def fetch_observed(state, paths, now):
    """Observe only. A failed read can never fall through to dispatch."""
    stamp = now.timestamp()
    retry = state.get("tdarr_read_retry")
    if not read_retry.due(retry, stamp):
        raise Unreachable("Tdarr read retry is not yet due")
    try:
        result = fetch_tdarr(paths)
    except TransientRead:
        retry = read_retry.failed(retry, stamp, "tdarr-observation")
        state["tdarr_read_retry"] = retry
        if read_retry.exhausted(retry):
            stop(state, "Tdarr observations remain unavailable after three retries", now)
        raise
    except Unreachable:
        stop(state, "Tdarr observation failed with an unrecognized or permanent error", now)
        raise
    if retry:
        state.pop("tdarr_read_retry", None)
        if read_retry.exhausted(retry):
            state["outbox"].append({
                "subject": "Marble: Tdarr observations recovered",
                "text": "Tdarr observations are working again. Dispatch remains paused until reviewed.",
                "key": "tdarr-read-recovered-" + str(int(retry["first_at"]))})
    return result


def tick_locked(now, dry_run, observe_only=False):
    try:
        entries = load_backlog()
        if entries is None:
            warn(f"no backlog imported in {STATE_DIR}; nothing to do. See --import-census")
            return 0
        state, _problem = load_state(now, dry_run)
    except Fatal as e:
        warn(str(e))
        return 1
    did = "paused"
    if state["paused"]:
        batch = rules.open_batch(state)
        try:
            tdarr = fetch_observed(state, batch["files"] if batch else [], now)
            check_errors(state, tdarr, entries, now)
            if batch:
                # Observation continues during a pause. A late application can
                # resolve the ambiguity, but never clears the pause itself.
                if not batch.get("verified") and all(
                        taken(tdarr["rows"].get(p), batch, p) for p in batch["files"]):
                    verify_submit(state, batch, tdarr["rows"], now)
                stats = stat_files(batch["files"])
                number, observations = reconcile_observations(state, entries, tdarr["rows"], stats)
                counts = {}
                for _path, result in observations:
                    counts[result] = counts.get(result, 0) + 1
                state["paused_observation"] = {"at": now.isoformat(), "batch": number,
                                               "counts": counts}
                did = f"paused: observed batch {number}; outcomes unchanged"
        except Unreachable as e:
            did = f"paused: observation unavailable: {e}"
    if not state["paused"]:
        batch = rules.open_batch(state)
        try:
            tdarr = fetch_observed(state, batch["files"] if batch else [], now)
        except Unreachable as e:
            tdarr, did = None, f"skip: Tdarr: {e}"
        if tdarr is not None:
            check_errors(state, tdarr, entries, now)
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
            elif observe_only:
                did = "observed Tdarr without dispatch"
            else:
                did = next_batch(state, entries, tdarr, now, dry_run)
    local = now.astimezone(ZONE)
    if rules.summary_due(state, local):
        day = local.date().isoformat()
        state["outbox"].append({"subject": "[silent] Marble: Tdarr backlog daily summary",
                                "text": rules.summary_text(state, entries, now),
                                "key": f"tdarr-backlog-summary-{day}"})
        state["summary_date"] = day
    state["last_run"] = {"at": now.isoformat(), "did": did}
    log(did)
    if dry_run:
        flush(state, dry_run)
        log("dry run: wrote nothing")
        return 0
    # Save first, then mail: a mail whose state is not saved is not sent, so a
    # state that cannot be saved never sends the same mail every 15 minutes.
    # Instead it sends one mail with a key of the day (gc --dedup keeps it one).
    try:
        save_state(state)
    except OSError as e:
        warn(f"cannot save the state, so no other mail goes: {e}")
        note = rules.save_failed_mail(e, now.astimezone(ZONE).date().isoformat())
        try:
            mail(note, dry_run)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as m:
            warn(f"cannot mail {note['key']} either: {m}")
        return 1
    if not state["outbox"]:
        return 0
    failed = flush(state, dry_run)
    try:
        save_state(state)
    except OSError as e:  # the sent mails go again next run; --dedup drops them
        warn(f"cannot save the state after mailing: {e}")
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
        census = rules.parse_census(text.splitlines())
    except (OSError, rules.CensusError) as e:
        warn(f"cannot import {source}: {e}")
        return 2
    entries, counts = rules.backlog_from_census(census)
    if not entries:
        warn(f"cannot import {source}: only samples")
        return 2
    total = sum(e["size"] for e in entries)
    log(f"census: {counts['census']} {rules.BACKLOG_CLASS} files; "
        f"{counts['samples']} samples left out")
    log(f"backlog: {len(entries)} files, {rules.gb(total)}; {counts['extras']} extras go "
        f"after the films and episodes, {counts['tiny']} files under "
        f"{rules.gb(rules.TINY)} go last")
    if dry_run:
        log("dry run: wrote nothing")
        return 0
    if state_path().exists():
        warn(f"{state_path()} exists without a backlog: move it away before an import")
        return 2
    write_atomic(backlog_path(), "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))
    save_state(rules.fresh_state())  # from now on a missing state.json pauses
    write_atomic(STATE_DIR / "import.json", json.dumps(
        {"at": now.isoformat(), "source": source, "files": len(entries), "bytes": total,
         "counts": counts},
        indent=1) + "\n")
    log(f"imported into {backlog_path()}")
    return 0


def retry_reads(now, dry_run):
    """Lightweight scheduled retry. This entry point has no dispatch path."""
    if not state_path().exists() or not backlog_path().exists():
        return 0
    try:
        with locked(0):
            state = rules.check_state(json.loads(state_path().read_text()))
            retry = state.get("tdarr_read_retry")
            if not retry or not read_retry.due(retry, now.timestamp()):
                return 0
            return tick_locked(now, dry_run, observe_only=True)
    except Busy:
        return 0
    except (OSError, ValueError, Fatal) as error:
        warn(f"read retry refused: {error}")
        return 1


def reconcile_observations(state, entries, rows, stats):
    """Classify evidence for an open batch without changing its outcomes.

    Matching a current Tdarr row to the NAS is useful evidence, but does not
    prove that a later import did not produce that generation. Such rows stay
    uncredited until independent job and manager evidence identifies them.
    """
    batch = rules.open_batch(state)
    if not batch:
        return None, []
    census = {entry["path"]: entry for entry in entries}
    observations = []
    for path in batch["files"]:
        if path in batch["outcomes"]:
            observations.append((path, "already-recorded"))
            continue
        row, stat, source = rows.get(path), stats.get(path), census.get(path)
        if not row or not stat or not source:
            observations.append((path, "missing-evidence"))
            continue
        if row.get("TranscodeDecisionMaker") != "Transcode success":
            observations.append((path, "non-success-needs-review"))
            continue
        try:
            scan_mtime = int(row["statSync"]["mtimeMs"] / 1000)
            scan_size = float(row["file_size"]) * 1048576
            row_time = rules.ms(row.get("lastTranscodeDate"))
            same_generation = (scan_mtime == stat[1] and abs(scan_size - stat[0]) < 2
                               and stat[2] != source["inode"]
                               and stat[1] * 1000 >= batch["submitted_ms"] - 1000
                               and row_time >= batch["submitted_ms"])
        except (KeyError, TypeError, ValueError, OverflowError):
            same_generation = False
        observations.append((path, "matching-row-needs-attribution" if same_generation
                             else "generation-mismatch"))
    return batch["n"], observations


def do_reconcile_only():
    """Observe an open batch under the controller lock; never dispatch or save."""
    try:
        with locked(LOCK_WAIT):
            entries = load_backlog()
            if entries is None or not state_path().exists():
                raise Fatal("backlog or state missing; reconciliation refused")
            try:
                state = rules.check_state(json.loads(state_path().read_text()))
            except (OSError, ValueError) as error:
                raise Fatal(f"state invalid; reconciliation refused: {error}") from error
            batch = rules.open_batch(state)
            if batch is None:
                log("no open batch; nothing to reconcile")
                return 0
            rows = file_rows(batch["files"])
            stats = stat_files(batch["files"])
            number, observations = reconcile_observations(state, entries, rows, stats)
            log(f"batch {number}: {len(observations)} observations; no state changed")
            for path, outcome in observations:
                log(f"{path}: {outcome}")
            return 0
    except (Busy, Fatal, Unreachable) as error:
        warn(str(error))
        return 1


def do_reconcile_apply(proof_path, now, dry_run):
    """Apply a private, independently collected attribution without dispatch."""
    try:
        fd = os.open(proof_path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
                    or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("attribution must be an owner-only regular file")
            raw = stream.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("attribution is too large")
        proof = json.loads(raw)
        proof_ms = int(datetime.fromisoformat(proof["at"]).timestamp() * 1000)
        if datetime.fromisoformat(proof["at"]).tzinfo is None:
            raise ValueError("attribution time has no timezone")
        digest = hashlib.sha256(raw).hexdigest()
        with locked(LOCK_WAIT):
            entries = load_backlog()
            if entries is None or not state_path().exists():
                raise ValueError("backlog or state missing")
            state_raw = state_path().read_bytes()
            state = rules.check_state(json.loads(state_raw))
            for prior in state["batches"]:
                if (prior.get("reconciliation") or {}).get("sha256") == digest:
                    log("attribution already applied; no state changed")
                    return 0
            batch = rules.open_batch(state)
            if not state["paused"] or not batch:
                raise ValueError("a paused open batch is required")
            rows, stats = file_rows(batch["files"]), stat_files(batch["files"])
            census = {entry["path"]: entry for entry in entries}
            updates = reconciliation.plan(state, batch, census, rows, stats, proof,
                                          proof_ms, int(now.timestamp() * 1000))
            if dry_run:
                log(f"would record {len(updates)} historical outcomes; no state changed")
                return 0
            # Retain exact inputs before the atomic state update. Existing
            # matching evidence is reusable after an interrupted save.
            backup = state_path().with_name("state.before-reconcile." +
                                            hashlib.sha256(state_raw).hexdigest() + ".json")
            receipt = state_path().with_name("reconcile." + digest + ".json")
            for path, data in ((backup, state_raw), (receipt, raw)):
                try:
                    out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    if path.is_symlink() or path.read_bytes() != data:
                        raise ValueError("existing reconciliation evidence differs")
                else:
                    with os.fdopen(out, "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
            directory = os.open(state_path().parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            for path, result in updates.items():
                record = state["files"][path]
                record.update(status="ok", at=now.isoformat(), acceptance="unverified",
                              reconciliation_sha256=digest, **result)
                batch["outcomes"][path] = "ok"
            batch["reconciliation"] = {"sha256": digest, "at": now.isoformat(),
                                       "acceptance": "unverified"}
            batch["verified"] = True
            batch["closed"] = now.isoformat()
            state["streak"] = 0
            save_state(state)
            log(f"recorded {len(updates)} historical outcomes; dispatch remains paused")
            return 0
    except (OSError, ValueError, KeyError, TypeError, Busy, Fatal, Unreachable) as error:
        warn(f"reconciliation refused: {error}")
        return 1


def do_reconcile_cursor(now, dry_run):
    """Repair a legacy boundary using the retained closed-batch attribution.

    The lock covers observation, backup and replacement. This command has no
    dispatch path. A changed row, incomplete history or missing receipt holds
    the entire migration.
    """
    try:
        with locked(LOCK_WAIT):
            raw = state_path().read_bytes()
            state = rules.check_state(json.loads(raw))
            if state.get("cursor_reconciliation"):
                log("cursor reconciliation already recorded; no state changed")
                return 0
            errors = read_error_rows()
            ids = {e["_id"] for e in errors}
            paths = [p for p in state["files"] if rules.tdarr_id(p) in ids]
            batches = [b for b in state["batches"] if any(p in b["files"] for p in paths)
                       and b.get("reconciliation")]
            if len(batches) != 1:
                raise ValueError("one retained batch attribution is required")
            digest = batches[0]["reconciliation"]["sha256"]
            if not isinstance(digest, str) or len(digest) != 64 \
                    or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("invalid attribution digest")
            receipt_path = state_path().with_name("reconcile." + digest + ".json")
            fd = os.open(receipt_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
                        or stat.S_IMODE(info.st_mode) & 0o077:
                    raise ValueError("attribution is not owner-only")
                proof = stream.read(1_048_577)
            if len(proof) > 1_048_576 or hashlib.sha256(proof).hexdigest() != digest:
                raise ValueError("attribution digest differs")
            rows, stats = file_rows(paths), stat_files(paths)
            dispositions = cursor.plan(state, errors, json.loads(proof), digest,
                                       rows, stats, lambda s: clip(s, 300))
            # The server and NAS can change independently of the local lock.
            if errors != read_error_rows() or rows != file_rows(paths) \
                    or stats != stat_files(paths) or raw != state_path().read_bytes():
                raise ValueError("state or live evidence changed during reconciliation")
            if dry_run:
                log(f"would reconcile {len(dispositions)} cursor ties; no state changed")
                return 0
            state_hash = hashlib.sha256(raw).hexdigest()
            backup = state_path().with_name("state.before-cursor." + state_hash + ".json")
            evidence = {"state_sha256": state_hash, "attribution_sha256": digest,
                        "errors_sha256": hashlib.sha256(json.dumps(errors, sort_keys=True)
                                                         .encode()).hexdigest(),
                        "dispositions": dispositions}
            encoded = json.dumps(evidence, sort_keys=True, indent=1) + "\n"
            evidence_hash = hashlib.sha256(encoded.encode()).hexdigest()
            receipt = state_path().with_name("cursor." + evidence_hash + ".json")
            for path, data in ((backup, raw.decode()), (receipt, encoded)):
                if path.exists():
                    if path.is_symlink() or path.read_text() != data:
                        raise ValueError("existing cursor evidence differs")
                else:
                    write_atomic(path, data)
            for ident, disposition in dispositions.items():
                key = json.dumps([state["errors_seen_ms"], ident], separators=(",", ":"))
                state.setdefault("error_dispositions", {})[key] = disposition
            state["errors_seen_ids"] = sorted(dispositions)
            state["cursor_reconciliation"] = {"at": now.isoformat(), "sha256": evidence_hash}
            save_state(state)
            log(f"reconciled {len(dispositions)} cursor ties; pause and batch preserved")
            return 0
    except (OSError, ValueError, KeyError, TypeError, Busy, Fatal, Unreachable) as error:
        warn(f"cursor reconciliation refused: {error}")
        return 1


def recovery_service_status(path, kind, now):
    """Format a local aggregate observation without triggering service work."""
    data = json.loads(path.read_text())
    observed = data["observed_at"]
    if type(observed) is not int or observed <= 0 or observed > now + 60:
        raise ValueError("invalid observation time")
    if kind == "search":
        labels = {
            "waiting-for-idle": "waiting for playback or downloads to finish",
            "waiting-for-storage": "recovery space is reserved, waiting before searching for more copies",
            "active-operation": "a recovery is already in progress",
            "allowance-or-active-operation": "previous run deferred the search",
            "preflight-budget-exhausted": "checked ten files and will try more next time",
            "fingerprint-pending": "checking that the file is unchanged before searching",
            "no-eligible-item": "no film or episode is ready to search",
            "no-eligible-episode": "no episode is ready to search",
            "unknown": "search result uncertain, check before retrying",
            "blocked": "no safe match for this file",
            "no-acceptable-release": "no suitable copy found",
            "interactive-ready": "found a possible replacement, awaiting review",
            "backup-required": "found a possible replacement, waiting for a protected original before download",
        }
        if data.get("outcome") not in labels:
            raise ValueError("invalid search outcome")
        value = labels[data["outcome"]]
    elif kind == "intake evidence":
        counts = data["coverage"]
        allowed = {"stability-pending", "review-required", "duplicate-review", "awaiting-authorized-review"}
        if not isinstance(counts, dict) or not set(counts) <= allowed or any(
                type(v) is not int or v < 0 for v in counts.values()):
            raise ValueError("invalid evidence counts")
        value = json.dumps(counts, sort_keys=True)
    else:
        raise ValueError("unknown service")
    return f"{kind}: {value}; observed {max(0, now - observed)} seconds ago"


def search_accounting_status(path, now):
    """Display the last ledger observation without contacting a manager."""
    data = json.loads(path.read_text())
    counts = ("observed_at", "searches_today", "searches_total",
              "distinct_operations", "active_operations")
    if any(type(data.get(k)) is not int or data[k] < 0 for k in counts) \
            or not 0 < data["observed_at"] <= now + 60 or data["daily_limit"] is not None \
            or data["searches_today"] > data["searches_total"] or not isinstance(data.get("latest_outcomes"), dict) \
            or any(type(v) is not int or v < 0 for v in data["latest_outcomes"].values()) \
            or sum(data["latest_outcomes"].values()) != data["distinct_operations"]:
        raise ValueError("invalid search accounting")
    def timestamp(key):
        value = data.get(key)
        if value is None:
            return "none"
        if type(value) is not int or value <= 0:
            raise ValueError("invalid search accounting time")
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
    return (f"{data['searches_today']} searches today, {data['searches_total']} submissions, "
            f"{data['distinct_operations']} operations, {data['active_operations']} active; "
            f"outcomes {json.dumps(data['latest_outcomes'], sort_keys=True)}; "
            f"next cooldown end {timestamp('next_cooldown_end')}; "
            f"observed {max(0, now - data['observed_at'])} seconds ago")


def do_status(now):
    entries = load_backlog()
    if entries is None:
        print(f"no backlog imported in {STATE_DIR}")
        return 0
    path = state_path()
    if not path.exists():
        print(f"{path} is missing (the next run starts a paused state)")
        return 1
    try:
        state = rules.check_state(json.loads(path.read_text()))
    except (OSError, ValueError) as e:
        print(f"cannot read {path}: {e} (the next run keeps it as state.json.bad)")
        return 1
    print(rules.status_text(state, entries, now))
    # The scheduled census is read from its local observation, never refreshed
    # by a status request.
    try:
        import runpy
        inventory = runpy.run_path(str(Path(__file__).with_name("tdarr-recovery-inventory.py")))
        snapshot = json.loads(inventory["STATE"].read_text())
        counts = inventory["validate"](snapshot["summary"])
        age = max(0, int(now.timestamp()) - int(snapshot["observed_at"]))
        print(f"recovery inventory: {sum(counts.values())} historical rows, "
              f"observed {age} seconds ago; {json.dumps(counts, sort_keys=True)}")
        if "exclusions" in snapshot:
            exclusions = inventory["validate_exclusions"](snapshot["exclusions"])
            print(f"historical exclusion reasons: {json.dumps(exclusions, sort_keys=True)}")
    except (OSError, ValueError, KeyError, TypeError):
        print("recovery inventory: no valid scheduled observation")
    try:
        probe = json.loads(inventory["STATE"].with_suffix(".probes.json").read_text())
        coverage = probe["coverage"]
        if set(coverage) != {"below", "above", "review", "failed"} or any(
                type(v) is not int or v < 0 for v in coverage.values()) or sum(coverage.values()) > 2692:
            raise ValueError("invalid probe coverage")
        print(f"recovery probes: {json.dumps(coverage, sort_keys=True)}; "
              f"observed {max(0, int(now.timestamp()) - int(probe['observed_at']))} seconds ago")
    except (OSError, ValueError, KeyError, TypeError, UnboundLocalError):
        print("recovery probes: no valid scheduled observation")
    try:
        intake = json.loads(inventory["STATE"].with_suffix(".intake.json").read_text())
        counts = intake["statuses"]
        allowed = {"pending-resolution", "identity-review", "superseded", "unsafe-path",
                   "protection-required", "unmonitored"}
        if not isinstance(counts, dict) or not set(counts) <= allowed or any(
                type(v) is not int or v < 0 for v in counts.values()):
            raise ValueError("invalid intake counts")
        print(f"import intake: {json.dumps(counts, sort_keys=True)}; "
              f"observed {max(0, int(now.timestamp()) - int(intake['observed_at']))} seconds ago")
    except (OSError, ValueError, KeyError, TypeError, UnboundLocalError):
        print("import intake: no valid scheduled observation")
    for kind, filename in (("search", "tdarr-recovery-search.json"),
                           ("intake evidence", "tdarr-intake-evidence.json")):
        try:
            print(recovery_service_status(inventory["STATE"].parent / filename, kind, int(now.timestamp())))
        except (OSError, ValueError, KeyError, TypeError, UnboundLocalError):
            print(f"{kind}: no valid scheduled observation")
    try:
        print(search_accounting_status(inventory["STATE"].parent / "tdarr-recovery-search.accounting.json",
                                       int(now.timestamp())))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, UnboundLocalError):
        print("search ledger: no valid scheduled observation")
    return 0


def do_request_retry(path, policy, now, dry_run):
    """Record one generation-specific intent. Dispatch remains separately gated."""
    try:
        with locked(LOCK_WAIT):
            entries = load_backlog()
            state = rules.check_state(json.loads(state_path().read_bytes()))
            if not state["paused"] or rules.open_batch(state) or not entries \
                    or path not in {e["path"] for e in entries}:
                raise ValueError("a paused, closed backlog and exact census path are required")
            fingerprint = fingerprint_file(path)
            changed = rollout.request(state, path, fingerprint, policy, now.isoformat())
            if changed and not dry_run:
                save_state(state)
            log("retry intent " + ("recorded" if changed and not dry_run else
                                   "would be recorded" if changed else "already recorded"))
            return 0
    except (OSError, ValueError, Busy, Unreachable) as error:
        warn(f"retry request refused: {error}")
        return 1


def do_abandon(now, why, dry_run):
    return do_pause(now, None, False, dry_run, abandon=why)


def do_pause(now, reason, resume, dry_run, abandon=None):
    if not backlog_path().exists():
        warn(f"no backlog imported in {STATE_DIR}")
        return 2
    if dry_run:
        return pause_locked(now, reason, resume, dry_run, abandon)
    try:
        with locked(LOCK_WAIT):
            return pause_locked(now, reason, resume, dry_run, abandon)
    except Busy as e:
        warn(f"{e}; try again when the run is done")
        return 2


def pause_locked(now, reason, resume, dry_run, abandon=None):
    path = state_path()
    if not path.exists():
        warn(f"{path} is missing. The next run starts a paused state; then --resume")
        return 2
    try:
        state = rules.check_state(json.loads(path.read_text()))
    except (OSError, ValueError) as e:
        # Never resume (or pause) over a state nobody has looked at: the next
        # order run keeps it as state.json.bad and starts a paused one.
        warn(f"cannot read {path}: {clip(e, 200)}. The next run keeps it as "
             f"state.json.bad and starts a paused state; read the .bad copy, then "
             f"--resume")
        return 2
    if abandon is not None:
        batch = rules.open_batch(state)
        lines = rules.abandon(state, abandon, now)
        if lines is None:
            log("no batch is open")
            return 0
        for line in lines:
            log(f"batch {batch['n']}: {line}")
        log(f"batch {batch['n']} abandoned: {abandon}"
            + (". The pause stays; --resume when ready" if state["paused"] else ""))
    elif resume:
        if state["version"] == 1:
            warn("state migration is required before resume")
            return 2
        batch = rules.open_batch(state)
        if batch and not batch.get("verified"):
            warn(f"batch {batch['n']} has an unconfirmed submission; keep observing "
                 "and reconcile it before resuming")
            return 2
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
    group.add_argument("--retry-reads", action="store_true",
                       help="retry due read-only observations without dispatch")
    group.add_argument("--reconcile-only", action="store_true",
                       help="observe an open batch without dispatching or changing state")
    group.add_argument("--reconcile-apply", metavar="PRIVATE_PROOF",
                       help="record independently attributed historical results while paused")
    group.add_argument("--reconcile-cursor", action="store_true",
                       help="repair a legacy cursor from retained closed-batch evidence")
    group.add_argument("--request-retry", metavar="CENSUS_PATH",
                       help="record one paused, generation-specific retry intent")
    parser.add_argument("--retry-policy", metavar="SHA256",
                        help="policy hash for --request-retry")
    group.add_argument("--resume", action="store_true")
    group.add_argument("--pause", metavar="REASON")
    group.add_argument("--import-census", metavar="FILE")
    group.add_argument("--abandon-batch", metavar="WHY",
                       help="close the open batch by hand (see the runbook)")
    args = parser.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    global RUN_START
    RUN_START = time.monotonic()
    if args.import_census:
        if args.dry_run:
            return do_import(args.import_census, now, args.dry_run)
        try:
            with locked(LOCK_WAIT):
                return do_import(args.import_census, now, args.dry_run)
        except Busy as e:
            warn(f"{e}; try again when the run is done")
            return 2
    if args.status:
        return do_status(now)
    if args.retry_reads:
        return retry_reads(now, args.dry_run)
    if args.reconcile_only:
        return do_reconcile_only()
    if args.reconcile_apply:
        return do_reconcile_apply(args.reconcile_apply, now, args.dry_run)
    if args.reconcile_cursor:
        return do_reconcile_cursor(now, args.dry_run)
    if args.request_retry:
        return do_request_retry(args.request_retry, args.retry_policy, now, args.dry_run)
    if args.retry_policy:
        warn("--retry-policy requires --request-retry")
        return 2
    if args.pause is not None and not args.pause.strip():
        warn("--pause needs a reason")
        return 2
    if args.abandon_batch is not None:
        if not args.abandon_batch.strip():
            warn("--abandon-batch needs a reason")
            return 2
        return do_abandon(now, args.abandon_batch.strip(), args.dry_run)
    if args.resume or args.pause is not None:
        return do_pause(now, args.pause, args.resume, args.dry_run)
    return tick(now, args.dry_run)


if __name__ == "__main__":
    deadline(ORDER_TIMEOUT)  # in the order only, never in a test that calls main()
    sys.exit(main())
