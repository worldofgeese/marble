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
The database dump inside "Database Logical Backups - Daily" is written at 23:30
UTC and again just before podman auto-update (00:00-00:15 UTC), and copied in
Zerobyte's night slots, so the snapshot time is an upper bound on the dump's own
time, not its exact time.

The time to beat is the last commit on main that touched the bundle or the
unit's systemd file, not the section's own last change: git cannot attribute a
line inside one file to a unit without walking every revision, so a change to
another app's section also moves the baseline. That is the safe direction, and
it does cost something: a migrate-on-start change planned after any bundle
commit is refused until the next daily receipt, which is what the refusal tells
the model to wait for.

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
and skips the whole update when that dump fails; that covers the PostgreSQL and
redis data only, locally, with the offsite copy still after the update. The
pre-update decision (ticket home-manager-832c.7.2), its holds (ticket
home-manager-832c.6.3) and the per-unit fresh backup (ticket
home-manager-832c.8.3) cover the rest of that window.

Exit codes are the deploy step's; this module only raises Unavailable for
infrastructure (no key, no answer, an unreadable answer) so a broken API can
never read as "no backup".
"""
import json
import re
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import zerobyte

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
EVIDENCE_KINDS = {
    "unit-text": {"kind", "anchor"},
    "repo-note": {"kind", "path", "quote"},
    "upstream": {"kind", "source", "note"},
}
BACKUP_KEYS = {"job", "volume"}


class Unavailable(Exception):
    """Zerobyte cannot be read: infrastructure, not a missing backup."""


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
        if not isinstance(row, dict) or set(row) != {"what", "evidence", "backups"}:
            raise ValueError(f"{unit}: a row has exactly what, evidence and backups")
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
    backup finished at or after `since`. A job that does not exist, or a unit no
    job covers, cannot be satisfied inside this pass: that is a refusal naming
    the missing coverage, not a skip.
    """
    entries, lines, problems = [], [], []
    if not row["backups"]:
        problems.append(f"{unit} has no Zerobyte job that copies its data "
                        f"(assets/migrating-units.json lists none), so no backup can be shown for it; "
                        f"provision a job for its volume and add it to that file.")
        return entries, lines, problems
    for spec in row["backups"]:
        job = jobs_by_name.get(spec["job"])
        if job is None:
            problems.append(f'the Zerobyte job "{spec["job"]}" (volume "{spec["volume"]}") does not exist, '
                            f"so {unit} has no backup; restore that job and its schedule first.")
            continue
        when = job.get("lastBackupAt")
        at = seconds(when) if isinstance(when, int) and not isinstance(when, bool) and when > 0 else None
        status = job.get("lastBackupStatus")
        cron = job.get("cronExpression")
        fresh = status in SUCCESS_JOBS and at is not None and at >= since
        entry = {"job": spec["job"], "volume": spec["volume"], "status": status, "at": at,
                 "fresh": fresh}
        if isinstance(cron, str) and cron.strip():
            entry["cron"] = cron.strip()
        entries.append(entry)
        label = f'"{spec["job"]}" (volume "{spec["volume"]}")'
        last = f"the last change to {unit}'s definition on main"
        copies = job.get("volume")
        copies = copies.get("name") if isinstance(copies, dict) else None
        if isinstance(copies, str) and copies.strip() and copies != spec["volume"]:
            problems.append(f"{label} copies the volume \"{copies}\", not "
                            f"\"{spec['volume']}\", so it does not cover {unit}; point that job or "
                            f"assets/migrating-units.json at the right volume.")
            continue
        if fresh:
            lines.append(f"{label} has a successful receipt from {utc(at)}"
                         + (f", newer than {utc(since)}, {last}" if since else ""))
        elif at is None:
            problems.append(f"{label} has no completed backup at all"
                            + (f" ({last} was {utc(since)})" if since else "")
                            + f", so nothing covers {unit}")
        else:
            schedule = f'; its schedule is "{entry["cron"]}"' if entry.get("cron") else ""
            problems.append(f"the newest receipt for {label} is {utc(at)}"
                            + (f", before {utc(since)}, {last}" if since else "") + schedule)
    return entries, lines, problems


def evaluate(*, affected, determination, changed, since, text, previous, jobs, worktree):
    """The gate's verdict for one deploy, with the receipt it read for each unit."""
    units, proven, problems = [], [], []
    for unit in affected:
        row = determination[unit]
        ev_lines, ev_problems, summary = evidence(unit, row, text.get(unit, ""),
                                                  previous.get(unit, ""), worktree)
        entries, receipt_lines, receipt_problems = receipts(unit, row, jobs, since[unit]["at"])
        lead = (f"{unit} migrates on start ({'; '.join(summary)}) and this deploy creates it again "
                f"because {changed[unit]}")
        problems += ev_problems
        problems += [f"{lead}, but {problem}." for problem in receipt_problems]
        if ev_lines and receipt_lines and not ev_problems and not receipt_problems:
            proven.append(f"{lead}; {' and '.join(receipt_lines)}")
        units.append({"unit": unit, "why": changed[unit], "what": row["what"],
                      "evidence": ev_lines, "since": since[unit], "backups": entries,
                      "problems": ev_problems + receipt_problems,
                      "ok": not ev_problems and not receipt_problems})
    report = {"format": GATE_FORMAT, "state": "refused" if problems else "allowed",
              "reason": "backup_gate_refused" if problems else "",
              "checked": list(affected), "units": units}
    if problems:
        deadline = max((since[unit]["at"] for unit in affected), default=0)
        beat = (f"newer than {utc(deadline)}, the last change to its definition on main"
                if deadline else "newer than the last change to its definition on main")
        report["message"] = ("Backup gate refused, so nothing was pushed. " + " ".join(problems) +
                             f" Run the named job (or wait for its scheduled slot) so its receipt is "
                             f"{beat}, then re-plan this change with bd.")
    else:
        report["message"] = "Backup gate: " + "; ".join(proven) + "."
    report["ok"] = report["state"] == "allowed"
    return report


def unavailable(*, affected, determination, changed, since, error):
    """The gate could not read Zerobyte: infrastructure, so it proves nothing and
    the deploy must not treat that as a missing backup."""
    units = [{"unit": unit, "why": changed[unit], "what": determination[unit]["what"],
              "evidence": [], "since": since[unit], "backups": [], "problems": [str(error)],
              "ok": False} for unit in affected]
    return {"format": GATE_FORMAT, "state": "unavailable", "reason": "backup_gate_unavailable",
            "checked": list(affected), "units": units,
            "message": (f"Backup gate could not read Zerobyte ({error}), so it cannot prove a fresh "
                        f"backup for {', '.join(affected)} before this deploy creates "
                        f"{'it' if len(affected) == 1 else 'them'} again. This is infrastructure, not a "
                        f"missing backup: repair the Zerobyte API, its key or the network, then retry "
                        f"the deploy.")}


def seconds(value):
    """A Zerobyte timestamp in seconds."""
    return value // 1000 if value >= MILLISECONDS else value


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def flat(text):
    return " ".join(str(text).split())
