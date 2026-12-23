#!/usr/bin/env python3
"""Prove a fresh backup before a deploy creates an app that migrates on start
(ticket home-manager-832c.8.3).

Some units change their own data when their container starts: miniflux runs its
migrations under RUN_MIGRATIONS=1, the gateway migrates its state before it is
ready, and joshu, home-assistant, readeck, tracearr and vaultwarden each own a
schema their image updates. assets/migrating-units.json lists them with the
evidence for each row and the Zerobyte job that copies the data, or the empty
list that says nothing does.

The deploy step asks this module before it pushes: for every listed unit whose
definition the change rewrites (and which the deploy would therefore create
again), read Zerobyte's jobs and require a successful receipt newer than the
last change to that unit's definition on main. Without one the change is
refused, with the job, its volume, its receipt time, the schedule and the time
it has to beat; a refused gate is a failed step with gc.failure_reason
backup_gate_refused, never a silent skip. The reasons go to
<pass>/backup-gate.json.

What it proves: a completed backup of that data after the previous install.
What it does not prove: that the backup restores, or that any artifact inside
the snapshot is readable. `assets/zerobyte.py verify` reads the artifacts back
byte for byte, which is far too slow for a step that run-step.py stops at 270 s;
that proof belongs to the migration workflow (ticket home-manager-832c.8.4).
The database dump inside "Database Logical Backups" is written at 21:40 UTC and
again just before podman auto-update (00:00-00:15 UTC), and copied in Zerobyte's
pre-update and night slots, so the snapshot time is an upper bound on the dump's
own time, not its exact time.

The time to beat is the later of two moments (baseline()):
- the last commit on main that rewrote this unit's own definition
  (definition_time(), bead home-manager-832c.8.12): the newest commit whose
  bundle changes this unit's section, read with sections() exactly as the
  deploy compares a change, or that touched the unit's systemd file, its
  drop-ins or a stack file the unit reads (deploy.py's unit map, the files
  units_reading() maps to it). A commit to another app's section no longer
  moves it: the whole-file time refused every migrating unit after any bundle
  commit, and inside one pass a first change's push refused every later one;
- the moment the running container last started (systemd's
  ActiveEnterTimestamp on the host). git alone was the wrong baseline: podman
  auto-update recreates a unit on a new image with no commit at all, and a
  commit is not the moment it was deployed, so a receipt taken between a
  commit and the restart, or before last night's update, copied data from
  before the migration that is now live (bead home-manager-832c.11.28.2.1.1).
A unit with no recorded start (never started this boot) keeps the git time.

A unit's row may list more than one job for the same volume (the daily job
and its "- Pre-update" copy, assets/zerobyte-schedules.json): the volume is
covered when any of them has a fresh successful receipt, and every listed
volume must be covered.

Boundary with 8.4: this gates the UPDATE. 8.4 builds the migration: restoring
that backup into a scratch container, rehearsing the new image against the copy
and shipping the rehearsal's verdict. This module never restores, never
rehearses and never pins a unit.

It also never runs a job: a Zerobyte run copies live volumes, and nothing may
start one except its daily schedule slot. A missing receipt is the model's
problem to solve (wait for the slot, or have a human run the job), so the
message says which job and which time.

One gap, named here so nobody reads more into a pass than it proves: a unit
with AutoUpdate=registry moves its image under podman auto-update at night,
outside any Marble step. This gate sees only what Marble deploys. On the host,
systemd/user/podman-auto-update.service.d/20-backup-first.conf (ticket
home-manager-832c.8.8) makes every auto-update write a fresh logical dump first
and skips the whole update when that dump fails (local copy), and the Zerobyte
"- Pre-update" jobs copy that evening's dump and every migrating app's volume
offsite before the update. Nothing makes the update wait for those offsite
copies: `backup_gate.py check` shows whether they landed.

    backup_gate.py check   the verdict for every unit in migrating-units.json,
                           as JSON; exit 0 allowed, 1 refused, 3 unavailable,
                           78 git could not read main's history.
                           Runs in the marble container (Zerobyte key, git
                           origin/main, `ssh host` for the start times and
                           the restore-test receipt).

Exit codes are the deploy step's; this module only raises Unavailable for
infrastructure (no key, no answer, an unreadable answer) so a broken API can
never read as "no backup". A git that fails or prints no history for the bundle
raises GitFailed: without main's history no definition can be dated, so the
gate fails closed instead of falling back to the start time alone.

The classify step's check (assets/checks/classify.py) asks check(units=...)
for the migrating units a plan names, so a change the deploy would refuse is
refused at plan time with the reason, and the model drops it from the pass;
the deploy step's gate stays the authority.

check() runs a bounded `git fetch -q origin` (FETCH_TIMEOUT) before it dates
any definition (bead home-manager-832c.8.12.1): Marble's clone's origin/main is
only as fresh as its last fetch, and a commit on Forgejo that the clone has not
fetched would date a definition too early. A fetch that fails or runs out of
time does not fail the check: the report's "origin_main" says so and the
message names the lag, because the deploy step fetches before its own gate and
stays the authority.

The restore test (bead home-manager-832c.8.8.2.1). A unit whose data the
logical dumps carry (a row listing the Zerobyte volume DUMP_VOLUME) also needs
the nightly restore-test receipt, openclaw_db_logical_backups/restore-proof.json
(db-restore-test.timer, 04:20 UTC, host/db-backup.py restore-test), to be ok
and no older than RESTORE_MAX_AGE (7 d, the restore-proof freshness SLO). A
fresh Zerobyte copy of a dump that does not restore proves nothing. The marble
container does not mount that volume; restore_receipt() reads the one file
through `ssh host`, the path this gate already uses for the start times, so no
mount (and no restart of the city's container) widens Marble's reach to every
dump. A host that cannot answer is Unavailable; a missing, unreadable, failed
or stale receipt is a refusal.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
_ASSETS_DIR = str(Path(__file__).resolve().parent)
if _ASSETS_DIR not in sys.path:
    sys.path.insert(0, _ASSETS_DIR)
from marble_core.domain import backup as _domain_backup
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
from marble_core.adapters.ssh_peer import host_command  # noqa: E402
from marble_core.domain.backup import age_text, flat, seconds, utc

import zerobyte
from exitcodes import EX_CONFIG

GATE_FORMAT = 1
BUNDLE = "openclaw.quadlets"
DETERMINATION = Path(__file__).resolve().parent / "migrating-units.json"
JOBS_PATH = "/backups"
SUCCESS_JOBS = {"success"}
# Zerobyte reports timestamps in milliseconds; a second stamp stays below this
# until the year 5138, so the unit never needs guessing.
MILLISECONDS = 10 ** 11
# Keep in step with podman quadlet install: a bundle part's unit name is its
# # FileName= line plus the suffix of the section that defines it.
QUADLET_UNITS = {"container": ".service", "volume": "-volume.service", "network": "-network.service",
                 "build": "-build.service", "image": "-image.service", "pod": "-pod.service",
                 "kube": "-kube.service", "timer": ".timer"}
UNIT = re.compile(r"^[\w@.-]+\.(service|timer|socket)$")
# The state checkout whose bundle and history `check` reads. In the monorepo it
# is the checkout this file sits in (the bundle three levels above assets/);
# MARBLE_STATE_CHECKOUT names one (a checkout of kypris/openclaw-config, as the
# state checks use it once marble/ lives in kypris/marble); the city copy at
# /srv/marble/city/assets/ has neither and reads the state clone
# (MARBLE_STATE_REPO, /srv/marble/openclaw-config), never Marble's own clone.
CLONE = Path(STATE_REPO.clone)
STATE_CHECKOUT = "MARBLE_STATE_CHECKOUT"


def repo_root(here=Path(__file__).resolve(), clone=CLONE, env=None):
    """The state checkout whose bundle and history `check` reads: the one
    MARBLE_STATE_CHECKOUT names, else the checkout this file sits in, else the
    state clone. A MARBLE_STATE_CHECKOUT without the bundle is an error."""
    env = os.environ if env is None else env
    named = (env.get(STATE_CHECKOUT) or "").strip()
    if named:
        root = Path(named).expanduser()
        if not (root / BUNDLE).is_file():
            raise ValueError(f"{STATE_CHECKOUT}={named} holds no {BUNDLE}")
        return root
    if len(here.parents) > 3 and (here.parents[3] / BUNDLE).is_file():
        return here.parents[3]
    return clone


REPO = repo_root()
# A fetch that takes longer reads as "not refreshed": the classify check
# bounds the whole of `check` at 35 s (checks/classify.py GATE_TIMEOUT).
FETCH_TIMEOUT = 10

# The nightly restore test's receipt (host/db-backup.py PROOF, format 2).
RESTORE_VOLUME = "openclaw_db_logical_backups"
RESTORE_FILE = "restore-proof.json"
RESTORE_PATH = f"{RESTORE_VOLUME}/{RESTORE_FILE}"
RESTORE_FORMAT = 2
RESTORE_MAX_AGE = 7 * 86400
# The Zerobyte volume that copies the logical dumps: a row naming it is a unit
# whose database the restore test restores.
DUMP_VOLUME = "Database Logical Backups"
# The host script's exit code for "the volume has no receipt".
NO_RECEIPT = 44
RESTORE_SCRIPT = (f"f=$(podman volume inspect {RESTORE_VOLUME} --format '{{{{.Mountpoint}}}}' "
                  f"</dev/null) || exit 3; f=\"$f/{RESTORE_FILE}\"; "
                  f"[ -e \"$f\" ] || exit {NO_RECEIPT}; exec cat -- \"$f\"")
EVIDENCE_KINDS = {
    "unit-text": {"kind", "anchor"},
    "repo-note": {"kind", "path", "quote"},
    "upstream": {"kind", "source", "note"},
}
BACKUP_KEYS = {"job", "volume"}


class Unavailable(Exception):
    """Zerobyte cannot be read: infrastructure, not a missing backup."""


class GitFailed(Unavailable):
    """git cannot read main's history, so no definition can be dated: the gate
    fails closed (exit 78), never passes on the start time alone."""


NO_BLOB = "0" * 40


def load(path=None):
    """The determination file, validated. A bad row is a bug in the asset, so it
    raises ValueError loudly instead of letting a pass deploy on a typo."""
    data = json.loads(Path(path or DETERMINATION).read_text())
    if not isinstance(data, dict) or data.get("version") != GATE_FORMAT:
        raise ValueError("migrating-units.json is not version 1")
    units = data.get("units")
    if not isinstance(units, dict) or not units:
        raise ValueError("migrating-units.json names no units")
    for unit, row in units.items():
        if not UNIT.match(unit):
            raise ValueError(f"{unit!r} is not a unit name")
        if not isinstance(row, dict) or (set(row) - {"receipt_databases"}) != {"what", "evidence", "backups"}:
            raise ValueError(f"{unit}: a row has what, evidence, backups (and optional receipt_databases)")
        if "receipt_databases" in row:
            rdbs = row["receipt_databases"]
            if not isinstance(rdbs, list) or not rdbs or not all(isinstance(d, str) and d.strip() for d in rdbs):
                raise ValueError(f"{unit}: receipt_databases must be a non-empty list of database names")
        if not isinstance(row["what"], str) or not row["what"].strip():
            raise ValueError(f"{unit}: no what")
        if not isinstance(row["evidence"], list) or not row["evidence"]:
            raise ValueError(f"{unit}: no evidence")
        for item in row["evidence"]:
            if not isinstance(item, dict) or item.get("kind") not in EVIDENCE_KINDS:
                raise ValueError(f"{unit}: an evidence kind is not one of {sorted(EVIDENCE_KINDS)}")
            keys = EVIDENCE_KINDS[item["kind"]]
            if set(item) != keys or not all(isinstance(item[k], str) and item[k].strip() for k in keys):
                raise ValueError(f"{unit}: a {item['kind']} evidence needs {sorted(keys)}")
        if not isinstance(row["backups"], list):
            raise ValueError(f"{unit}: backups is a list")
        for spec in row["backups"]:
            if not isinstance(spec, dict) or set(spec) != BACKUP_KEYS or \
                    not all(isinstance(spec[k], str) and spec[k].strip() for k in BACKUP_KEYS):
                raise ValueError(f"{unit}: a backup needs a job and a volume")
    return units


def sections(text):
    """unit -> its Quadlet section text, split as podman quadlet install does.

    A section's unit name is its # FileName= line plus the suffix of the section
    that defines it. deploy.py's _unit_texts() reads the same file the same way
    for the units it acts on; test_backup_gate.py keeps the two in step.
    """
    found = {}
    for part in re.split(r"^---[ \t]*\r?$", text, flags=re.M):
        name = re.search(r"^# FileName=(\S+?)\r?$", part, flags=re.M)
        kind = next((k for k in re.findall(r"^\[(\w+)\]", part, flags=re.M)
                     if k.lower() in QUADLET_UNITS), None)
        if name and kind:
            found[name.group(1) + QUADLET_UNITS[kind.lower()]] = part
    return found


def jobs(call_fn=None, key_path=None):
    """The live Zerobyte jobs, read-only. Raises Unavailable, never a refusal."""
    call = call_fn or zerobyte.call
    key = Path(key_path or zerobyte.KEY)
    try:
        secret = key.read_text().strip()
    except OSError as e:
        raise Unavailable(f"no Zerobyte API key at {key}: {e}") from e
    if not secret:
        raise Unavailable(f"the Zerobyte API key at {key} is empty")
    try:
        items = call("GET", JOBS_PATH, secret)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Unavailable(f"Zerobyte did not answer {JOBS_PATH}: {e}") from e
    return index(items)


def index(items):
    """The job list by name; a nameless or duplicated job is ambiguous, so it
    cannot be evidence."""
    if not isinstance(items, list):
        raise Unavailable(f"Zerobyte answered {JOBS_PATH} with {type(items).__name__}, not a list")
    found = {}
    for job in items:
        if not isinstance(job, dict):
            raise Unavailable("a Zerobyte job is not an object")
        name = job.get("name")
        if not isinstance(name, str) or not name.strip():
            raise Unavailable("a Zerobyte job has no name")
        if name in found:
            raise Unavailable(f"two Zerobyte jobs are named {name!r}")
        found[name] = job
    return found


def changed(before, after, paths, unit_of_path):
    """unit -> why this change rewrites the unit's definition.

    A Quadlet section is compared as text, so a change to another section does
    not put its unit here. A systemd user unit (or a drop-in) is the definition
    itself, so its presence in the change's paths is enough.
    """
    reasons = {}
    for unit in before.keys() | after.keys():
        if before.get(unit) != after.get(unit):
            reasons[unit] = f"its section in {BUNDLE} changes"
    for path in paths:
        if not path.startswith("systemd/user/"):
            continue
        unit = unit_of_path(path)
        if unit:
            reasons.setdefault(unit, "its systemd unit file changes")
    return reasons


def evidence(unit, row, text, previous, worktree):
    """(lines, problems, summary) for a row's evidence, checked where it can be.

    unit-text and repo-note are checked against the trees the deploy holds: the
    definition before and after this change, and this repository. The anchor may
    match either side of the change, so a change that stops an app migrating is
    not refused for removing the anchor it migrates under today. upstream is
    documentation: reported, never trusted as a check.
    """
    lines, problems, summary = [], [], []
    for item in row["evidence"]:
        if item["kind"] == "unit-text":
            anchor = flat(item["anchor"])
            if anchor in flat(text) or anchor in flat(previous):
                lines.append(f'the unit text says "{anchor}"')
                summary.append(f'the unit text says "{anchor}"')
            else:
                problems.append(f'{unit}: neither the old nor the new unit text says "{anchor}", '
                                f"so assets/migrating-units.json no longer describes this unit; "
                                f"correct that row first.")
        elif item["kind"] == "repo-note":
            quote = flat(item["quote"])
            try:
                found = quote in flat((Path(worktree) / item["path"]).read_text(errors="replace"))
            except OSError:
                found = False
                problems.append(f"{unit}: {item['path']} is not in this checkout, so its evidence "
                                f"cannot be read; correct that row in assets/migrating-units.json.")
            if found:
                lines.append(f'{item["path"]} says "{quote}"')
                summary.append(f'{item["path"]} says "{quote}"')
            elif not problems:
                problems.append(f'{unit}: {item["path"]} no longer says "{quote}"; correct that row '
                                f"in assets/migrating-units.json.")
        else:
            note = flat(item["note"])
            lines.append(f"upstream documentation ({item['source']}): {note}")
            summary.append(f"upstream documentation {item['source']}")
    return lines, problems, summary


def receipts(unit, row, jobs_by_name, since):
    """(entries, lines, problems) for the jobs that must cover this unit.

    A job counts when Zerobyte reports its last backup as successful and that
    backup finished at or after `since`. Each listed volume needs one such job
    (any of the jobs listed for it). A job that does not exist, or a unit no
    job covers, cannot be satisfied inside this pass: that is a refusal naming
    the missing coverage, not a skip.
    """
    entries, lines, problems = [], [], []
    if not row["backups"]:
        problems.append(f"{unit} has no Zerobyte job that copies its data "
                        f"(assets/migrating-units.json lists none), so no backup can be shown for it; "
                        f"provision a job for its volume and add it to that file.")
        return entries, lines, problems
    volumes = {}
    for spec in row["backups"]:
        volumes.setdefault(spec["volume"], []).append(spec)
    for volume, specs in volumes.items():
        found, missing = [], []
        for spec in specs:
            entry, line, problem, wrong = _receipt(unit, spec, jobs_by_name, since)
            if entry is not None:
                entries.append(entry)
            if wrong:
                # A row naming the wrong volume is a bug in the asset: it is
                # refused even when another job covers the volume.
                problems.append(problem)
                continue
            (found if line else missing).append(line or problem)
        if found:
            lines.append(" or ".join(found))
        elif missing:
            problems.append("; ".join(missing))
    return entries, lines, problems


def _receipt(unit, spec, jobs_by_name, since):
    """(entry, line, problem, wrong_volume) for one listed job: exactly one of
    line/problem is set."""
    job = jobs_by_name.get(spec["job"])
    if job is None:
        return None, None, (f'the Zerobyte job "{spec["job"]}" (volume "{spec["volume"]}") does not '
                            f"exist, so {unit} has no backup; restore that job and its schedule first"), False
    when = job.get("lastBackupAt")
    at = seconds(when) if isinstance(when, int) and not isinstance(when, bool) and when > 0 else None
    status = job.get("lastBackupStatus")
    cron = job.get("cronExpression")
    fresh = status in SUCCESS_JOBS and at is not None and at >= since
    entry = {"job": spec["job"], "volume": spec["volume"], "status": status, "at": at,
             "fresh": fresh}
    if isinstance(cron, str) and cron.strip():
        entry["cron"] = cron.strip()
    label = f'"{spec["job"]}" (volume "{spec["volume"]}")'
    last = f"the baseline for {unit} (its last definition change on main or its last start)"
    copies = job.get("volume")
    copies = copies.get("name") if isinstance(copies, dict) else None
    if isinstance(copies, str) and copies.strip() and copies != spec["volume"]:
        entry["fresh"] = False
        return entry, None, (f"{label} copies the volume \"{copies}\", not "
                             f"\"{spec['volume']}\", so it does not cover {unit}; point that job or "
                             f"assets/migrating-units.json at the right volume"), True
    if fresh:
        return entry, (f"{label} has a successful receipt from {utc(at)}"
                       + (f", newer than {utc(since)}, {last}" if since else "")), None, False
    if at is None:
        return entry, None, (f"{label} has no completed backup at all"
                             + (f" ({last} is {utc(since)})" if since else "")
                             + f", so nothing covers {unit}"), False
    schedule = f'; its schedule is "{entry["cron"]}"' if entry.get("cron") else ""
    return entry, None, (f"the newest receipt for {label} is {utc(at)}"
                         + (f", before {utc(since)}, {last}" if since else "") + schedule
                         + (f" (status {status!r})" if status not in SUCCESS_JOBS else "")), False


def uses_dump(row):
    """Whether this unit's data is in the logical dumps the restore test restores."""
    return any(spec["volume"] == DUMP_VOLUME for spec in row["backups"])


def restore_receipt(host_fn=None, now=None):
    """The restore-test receipt as the gate and the Report read it: a summary
    with "problem" set (str) when it does not prove a restore, None when it does.
    Raises Unavailable when the host cannot answer."""
    host_fn = host_fn or _ssh_host
    try:
        proc = host_fn(RESTORE_SCRIPT, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unavailable(f"the host did not answer for {RESTORE_PATH}: {e}") from e
    if proc.returncode == NO_RECEIPT:
        return summarize(None, now)
    if proc.returncode != 0:
        raise Unavailable(f"reading {RESTORE_PATH} failed on the host (exit {proc.returncode})")
    out = proc.stdout.decode(errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
    try:
        receipt = json.loads(out or "")
    except ValueError:
        receipt = "unreadable"
    return summarize(receipt, now)


def summarize(receipt, now=None):
    """receipt (the parsed file, None when there is none) -> the summary
    restore_receipt() returns. Only a format-2 receipt whose ok is true and that
    was created within RESTORE_MAX_AGE proves a restore."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    entry = {"path": RESTORE_PATH, "found": receipt is not None, "ok": None, "created": None,
             "age": None, "databases": [], "failed": [], "error": None, "problem": None}
    if receipt is None:
        entry["problem"] = (f"there is no restore-test receipt ({RESTORE_PATH}): "
                            f"db-restore-test.timer (04:20 UTC) has not written one, so no dump is "
                            f"proven to restore")
        return entry
    created = receipt.get("created") if isinstance(receipt, dict) else None
    try:
        at = datetime.fromisoformat(created).timestamp()
    except (TypeError, ValueError):
        at = None
    if not isinstance(receipt, dict) or receipt.get("format") != RESTORE_FORMAT or at is None:
        entry["problem"] = (f"the restore-test receipt ({RESTORE_PATH}) is not a readable format "
                            f"{RESTORE_FORMAT} receipt, so it proves no restore")
        return entry
    dbs = receipt.get("databases") if isinstance(receipt.get("databases"), dict) else {}
    entry.update(ok=receipt.get("ok") is True, created=int(at), age=int(now - at),
                 databases=sorted(dbs),
                 failed=sorted(n for n, d in dbs.items() if not (isinstance(d, dict) and d.get("ok") is True)),
                 error=flat(receipt["error"])[:300] if receipt.get("error") else None)
    if not entry["ok"]:
        why = entry["error"] or ("failed: " + ", ".join(entry["failed"]) if entry["failed"] else "ok is not true")
        entry["problem"] = (f"the restore test of {utc(at)} failed ({why}), so the dumps are not "
                            f"proven to restore; read {RESTORE_PATH} and the db-restore-test.service "
                            f"journal, fix the dump or the test, and let the next 04:20 UTC run pass")
    elif now - at > RESTORE_MAX_AGE:
        entry["problem"] = (f"the newest restore-test receipt is from {utc(at)}, "
                            f"{age_text(now - at)} old, older than the {age_text(RESTORE_MAX_AGE)} "
                            f"limit; db-restore-test.timer (04:20 UTC) has stopped proving the dumps "
                            f"restore")
    return entry


def restore_line(entry):
    return _domain_backup.restore_line(entry, max_age=RESTORE_MAX_AGE)


def restore_problem_for(unit, row, restore):
    """Per-unit restore verdict (home-manager-832c.8.8.2.1.1).

    When the row names explicit receipt_databases and the receipt is fresh and
    readable, allow this unit if all of its own databases restored cleanly even
    when another unrelated database failed.
    """
    if restore is None:
        return f"no restore-test receipt was read for {unit}"
    if not restore.get("found") or restore.get("created") is None:
        return restore.get("problem") or f"unreadable restore-test receipt for {unit}"
    if restore.get("age") is not None and restore["age"] > RESTORE_MAX_AGE:
        return restore["problem"]
    if restore.get("error"):
        return restore["problem"]
    rdbs = row.get("receipt_databases")
    if rdbs and restore.get("databases") is not None:
        failed = set(restore.get("failed") or [])
        present = set(restore.get("databases") or [])
        bad = [d for d in rdbs if d in failed]
        missing = [d for d in rdbs if d not in present]
        if not bad and not missing:
            return None
        parts = []
        if bad:
            parts.append("failed: " + ", ".join(bad))
        if missing:
            parts.append("missing from receipt: " + ", ".join(missing))
        return (f"the restore test of {utc(restore['created'])} did not prove {unit}'s "
                f"database(s) ({'; '.join(parts)})")
    return restore.get("problem")


def evaluate(*, affected, determination, changed, since, text, previous, jobs, worktree, restore):
    """The gate's verdict for one deploy, with the receipt it read for each unit.
    restore: restore_receipt()'s summary; required whenever an affected unit
    uses_dump(), and a None there refuses (no receipt was read)."""
    units, proven, problems = [], [], []
    for unit in affected:
        row = determination[unit]
        ev_lines, ev_problems, summary = evidence(unit, row, text.get(unit, ""),
                                                  previous.get(unit, ""), worktree)
        entries, receipt_lines, receipt_problems = receipts(unit, row, jobs, since[unit]["at"])
        if uses_dump(row):
            rprob = restore_problem_for(unit, row, restore)
            if rprob:
                receipt_problems.append(rprob)
            else:
                rdbs = row.get("receipt_databases")
                scope = ", ".join(rdbs) if rdbs else "every dump"
                receipt_lines.append(f"the restore test of {utc(restore['created'])} restored "
                                     f"{scope} ({age_text(restore['age'])} old)")
        lead = (f"{unit} migrates on start ({'; '.join(summary)}) and this deploy creates it again "
                f"because {changed[unit]}")
        problems += ev_problems
        problems += [f"{lead}, but {problem}." for problem in receipt_problems]
        if ev_lines and receipt_lines and not ev_problems and not receipt_problems:
            proven.append(f"{lead}; {' and '.join(receipt_lines)}")
        units.append({"unit": unit, "why": changed[unit], "what": row["what"],
                      "evidence": ev_lines, "since": since[unit], "backups": entries,
                      **({"restore": restore} if uses_dump(row) else {}),
                      "problems": ev_problems + receipt_problems,
                      "ok": not ev_problems and not receipt_problems})
    report = {"format": GATE_FORMAT, "state": "refused" if problems else "allowed",
              "reason": "backup_gate_refused" if problems else "",
              "checked": list(affected), "units": units}
    if problems:
        deadline = max((since[unit]["at"] for unit in affected), default=0)
        beat = (f"newer than {utc(deadline)}, the latest baseline (a unit's last definition "
                f"change on main or its last start)"
                if deadline else "newer than the last change to its definition on main")
        report["message"] = ("Backup gate refused, so nothing was pushed. " + " ".join(problems) +
                             f" Run the named job (or wait for its scheduled slot) so its receipt is "
                             f"{beat}, then re-plan this change with bd.")
    else:
        report["message"] = "Backup gate: " + "; ".join(proven) + "."
    report["ok"] = report["state"] == "allowed"
    return report


def unavailable(*, affected, determination, changed, since, error):
    """The gate could not read Zerobyte, the host or git: infrastructure, so it
    proves nothing and the deploy must not treat that as a missing backup."""
    git = isinstance(error, GitFailed)
    units = [{"unit": unit, "why": changed[unit], "what": determination[unit]["what"],
              "evidence": [], "since": since[unit], "backups": [], "problems": [str(error)],
              "ok": False} for unit in affected]
    what = "git could not read main's history" if git else "Backup gate could not read Zerobyte"
    return {"format": GATE_FORMAT, "state": "unavailable",
            "reason": "backup_gate_git_failed" if git else "backup_gate_unavailable",
            "checked": list(affected), "units": units,
            "message": (f"{what} ({error}), so it cannot prove a fresh "
                        f"backup for {', '.join(affected)} before this deploy creates "
                        f"{'it' if len(affected) == 1 else 'them'} again. This is infrastructure, not a "
                        f"missing backup: repair "
                        + ("the clone (its origin/main and git itself)" if git else
                           "the Zerobyte API, its key or the network")
                        + ", then retry the deploy.")}


def _call(git_fn, *args):
    """git's output, or GitFailed: a failed git never reads as "no change"."""
    try:
        out = git_fn(*args)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        raise GitFailed(f"git {' '.join(args[:2])} failed: {e}") from e
    if not isinstance(out, str):
        raise GitFailed(f"git {' '.join(args[:2])} returned no text")
    return out


class History:
    """Main's history of the bundle, read once per gate run: every commit on
    origin/main that touched it, newest first, with the bundle's blob before and
    after. A unit's section time is the newest of those commits whose sections()
    differ for that unit."""

    def __init__(self, git_fn=None):
        self.git = git_fn or _git
        self._log = None
        self._sections = {}

    def log(self):
        if self._log is None:
            out = _call(self.git, "log", "--format=commit %H %ct", "--raw", "--no-abbrev",
                        "origin/main", "--", BUNDLE)
            entries = []
            for line in out.splitlines():
                if line.startswith("commit "):
                    fields = line.split()
                    if len(fields) != 3 or not fields[2].isdigit():
                        raise GitFailed(f"git log printed an unreadable line {line[:80]!r}")
                    entries.append({"sha": fields[1], "at": int(fields[2]), "blobs": None})
                elif line.startswith(":") and entries:
                    meta, _, path = line.partition("\t")
                    fields = meta.split()
                    if path.strip() == BUNDLE and len(fields) >= 4:
                        entries[-1]["blobs"] = (fields[2], fields[3])
            if not entries:
                raise GitFailed(f"git log printed no history for {BUNDLE} on origin/main")
            self._log = entries
        return self._log

    def sections_of(self, blob):
        if blob == NO_BLOB:
            return {}
        if blob not in self._sections:
            self._sections[blob] = sections(_call(self.git, "cat-file", "-p", blob))
        return self._sections[blob]

    def section_time(self, unit):
        """When main last changed this unit's section (0: never in the bundle).
        A commit without a readable diff (a merge) counts as a change: the safe
        direction."""
        for entry in self.log():
            if entry["blobs"] is None:
                return entry["at"]
            old, new = entry["blobs"]
            if self.sections_of(old).get(unit) != self.sections_of(new).get(unit):
                return entry["at"]
        return 0


def definition_time(unit, git_fn=None, reads=(), history=None):
    """When main last rewrote this unit's definition (see the module notes):
    its own section of the bundle, its systemd file and drop-ins, and the stack
    files it reads. Raises GitFailed when git cannot answer."""
    git_fn = git_fn or _git
    history = history or History(git_fn)
    section = history.section_time(unit)
    paths = [f"systemd/user/{unit}", f"systemd/user/{unit}.d"]
    paths += sorted({p for p in reads if p and p != BUNDLE})
    out = _call(git_fn, "log", "-1", "--format=%ct", "origin/main", "--", *paths).strip()
    if out and not out.isdigit():
        raise GitFailed(f"git log printed {out[:80]!r}, not a commit time")
    return max(section, int(out) if out else 0)


def _git(*args):
    proc = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True,
                          timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"exit {proc.returncode}: {proc.stderr.strip()[-200:]}")
    return proc.stdout


# The host's share of the ssh budget: timeout(1) there ends the script a
# little before ssh gives up here.
REMOTE_MARGIN = 10


def _ssh_host(script, timeout=60):
    remote = host_command(script, max(timeout - REMOTE_MARGIN, 1))
    return subprocess.run(["ssh", "host", remote], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=timeout)


def started(units, host_fn=None):
    """unit -> when its current run began on the host (seconds), or 0 when
    systemd records no start. Raises Unavailable when the host cannot answer."""
    host_fn = host_fn or _ssh_host
    units = list(units)
    if not units:
        return {}
    if not all(UNIT.match(unit) for unit in units):
        raise Unavailable("a unit name is invalid")
    script = ("systemctl --user show -p Id -p ActiveEnterTimestamp --timestamp=unix "
              + " ".join(units))
    try:
        proc = host_fn(script, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unavailable(f"the host did not answer systemctl: {e}") from e
    out = proc.stdout.decode(errors="replace") if isinstance(proc.stdout, bytes) else proc.stdout
    if proc.returncode != 0:
        raise Unavailable(f"systemctl show failed on the host (exit {proc.returncode})")
    found, current = {}, {}
    for line in (out or "").splitlines() + [""]:
        if not line.strip():
            if "Id" in current:
                stamp = current.get("ActiveEnterTimestamp", "")
                match = re.fullmatch(r"@(\d+)", stamp)
                if stamp and not match:
                    raise Unavailable(f"{current['Id']}: unreadable start time {stamp!r}")
                found[current["Id"]] = int(match[1]) if match else 0
            current = {}
            continue
        name, _, value = line.partition("=")
        current[name] = value.strip()
    missing = [unit for unit in units if unit not in found]
    if missing:
        raise Unavailable(f"systemctl show returned nothing for {', '.join(missing)}")
    return found


def baseline(units, git_fn=None, host_fn=None, reads=None):
    """unit -> {"at", "why"}: the later of main's last change to its definition
    and its last start on the host. reads: unit -> the stack files it reads.
    Raises Unavailable (host unreadable) or GitFailed (git cannot answer)."""
    starts = started(units, host_fn)
    history = History(git_fn)
    reads = reads or {}
    since = {}
    for unit in units:
        defined = definition_time(unit, history.git, reads.get(unit, ()), history)
        start = starts[unit]
        if start > defined:
            since[unit] = {"at": start, "defined": defined, "started": start,
                           "why": f"{unit} last started at {utc(start)} (after the last change "
                                  f"to its definition on main)"}
        else:
            since[unit] = {"at": defined, "defined": defined, "started": start,
                           "why": f"the last change to {unit}'s definition on main"}
    return since


def reads_of(repo=None):
    """unit -> the stack files it reads in this checkout, from deploy.py's unit
    map: the same reading as units_reading(), so a change the deploy restarts a
    unit for also dates that unit's definition."""
    root = Path(repo or REPO)
    path = Path(__file__).resolve().parent / "steps" / "deploy.py"
    spec = importlib.util.spec_from_file_location("marble_backup_gate_deploy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    units = module.unit_map(quadlet_dir=root, unit_dir=root / "systemd" / "user", stack_root=root)
    return {unit: facts["files"] + facts["environment_files"] for unit, facts in units.items()}


def check(determination=None, jobs_fn=None, git_fn=None, host_fn=None, units=None, reads=None):
    """The verdict for every migrating unit (or those of `units` that migrate),
    as if a deploy recreated them all; None when `units` names none of them."""
    rows = determination or load()
    affected = sorted(rows if units is None else set(units) & set(rows))
    if not affected:
        return None
    why = {unit: "backup_gate.py check asks about every migrating unit" for unit in affected}
    fetched = fetch(git_fn)
    try:
        reads = reads_of() if reads is None else reads
        since = baseline(affected, git_fn, host_fn, reads)
    except Unavailable as e:
        empty = {unit: {"at": 0, "why": "unknown"} for unit in affected}
        return noted(unavailable(affected=affected, determination=rows, changed=why, since=empty,
                                 error=e), fetched)
    try:
        live = (jobs_fn or jobs)()
        restore = (restore_receipt(host_fn) if any(uses_dump(rows[u]) for u in affected)
                   else None)
    except Unavailable as e:
        return noted(unavailable(affected=affected, determination=rows, changed=why, since=since,
                                 error=e), fetched)
    text = sections((REPO / BUNDLE).read_text(errors="replace"))
    user = REPO / "systemd" / "user"
    for unit in affected:
        if unit not in text and (user / unit).is_file():
            text[unit] = (user / unit).read_text(errors="replace")
    return noted(evaluate(affected=affected, determination=rows, changed=why, since=since,
                          text=text, previous=text, jobs=live, worktree=REPO, restore=restore),
                 fetched)


def fetch(git_fn=None):
    """Refresh origin/main before dating definitions (bead home-manager-832c.8.12.1):
    {"fetched": True} or {"fetched": False, "error": ...}. Never raises: a stale
    ref is named in the report, and the deploy's gate fetches before it decides."""
    try:
        if git_fn is None:
            proc = subprocess.run(["git", "-C", str(REPO), "fetch", "-q", "origin"],
                                  capture_output=True, text=True, timeout=FETCH_TIMEOUT,
                                  stdin=subprocess.DEVNULL)
            if proc.returncode != 0:
                raise RuntimeError(f"exit {proc.returncode}: {proc.stderr.strip()[-200:]}")
        else:
            git_fn("fetch", "-q", "origin")
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        return {"fetched": False, "error": flat(e)[:200]}
    return {"fetched": True}


def noted(report, fetched):
    """The check's report with the fetch it ran; a failed fetch names the lag."""
    report["origin_main"] = fetched
    if not fetched["fetched"]:
        report["message"] += (f" origin/main was not refreshed ({fetched['error']}), so definition "
                              f"times are as of the clone's last fetch; the deploy step's gate "
                              f"fetches first and decides.")
    return report


def main(argv):
    if argv != ["check"]:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    report = check()
    print(json.dumps(report, indent=1, sort_keys=True))
    if report.get("reason") == "backup_gate_git_failed":
        return EX_CONFIG
    return {"allowed": 0, "refused": 1}.get(report["state"], 3)


def seconds(value):
    """A Zerobyte timestamp in seconds."""
    return value // 1000 if value >= MILLISECONDS else value


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def flat(text):
    return " ".join(str(text).split())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
