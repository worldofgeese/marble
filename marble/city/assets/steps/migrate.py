"""What marble-migration's stages share (formulas/marble-migration.toml, #1114).

A migration moves a PostgreSQL database to a new major. The maintainer's apply
commits it in `openclaw.quadlets`: the database unit's `Image=` names the new
major and its data `Volume=` names a new volume, with nothing else changed.
The stages then work on the host through `marble/db-backup.py`:

    migrate-backup    a fresh logical backup of every database, and a
                      readback of this database's artifacts (`verify`)
    migrate-rehearse  that dump restored with the new image into a scratch
                      volume under `--network none` (`rehearse`)
    migrate-push      deploy.push_main()'s gates (owner-keep, guard files,
                      live claims, claim beads, the backup gate); then, just
                      before the push, the apps that need the database stop
                      and a fresh dump is copied into the new volume (`cutover`)
    deploy, settle    unchanged: the new image starts on the new volume
    undo              unchanged: the revert puts the old image back on the old
                      volume, which the migration never writes
    migrate-finish    starts the apps again when the commit never reached main

Each stage reads the one before it from PASS_DIR/<change>-migration.json: a
`needs` waits for a step to close, not to pass, so a stage whose predecessor
did not pass closes `skipped` and does nothing.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import PASS, PASS_DIR, host  # noqa: E402
import backup_gate  # noqa: E402
import time_budget  # noqa: E402

QUADLETS = "openclaw.quadlets"
DB_BACKUP = "python3 ~/.local/share/openclaw-host/current/marble/db-backup.py"
FLOATING_TAGS = frozenset({"", "latest", "stable", "alpine"})
DEPENDS = ("Requires", "BindsTo", "Wants", "After")
VOLUME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# The copy server runs the image's own entrypoint as the image's own user, so
# a unit that sets these would not find the copy where the copy server put it.
UNSUPPORTED = ("User", "Exec", "Entrypoint", "UserNS")


def change_id():
    return os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")


def record_path(cid):
    return PASS_DIR / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', cid)}-migration.json"


def read_record(cid):
    """This pass's record for the migration, or {}."""
    try:
        record = json.loads(record_path(cid).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("pass") != PASS or record.get("change") != cid:
        return {}
    return record


# What a stage clears when it writes: the results of the stages after it, so a
# retried stage never leaves a later stage reading an earlier attempt's result.
# `stopped` is never cleared: migrate-finish needs it while any unit is down.
LATER = {"backup": ("rehearse", "cutover"), "rehearse": ("cutover",)}


def write_record(cid, **fields):
    record = {**read_record(cid), **fields, "pass": PASS, "change": cid}
    for key in LATER.get(fields.get("stage"), ()):
        if key not in fields:
            record.pop(key, None)
    path = record_path(cid)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return record


def cutoff():
    """Why a migration may not act now (23:15 UTC), or ''."""
    res = time_budget.check_migration_cutoff()
    return "" if res["ok"] else f"{res['reason']}; it moves in a later pass"


def values(section, key):
    """The values of `key` in a unit section (`Key=v`, `Key = v`)."""
    found = []
    for line in section.splitlines():
        name, eq, value = line.partition("=")
        if eq and name.strip() == key:
            found.append(value.strip())
    return found


def _body(section):
    return [line for line in section.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
            and line.partition("=")[0].strip() not in ("Image", "Volume")]


def _tag(image):
    name = image.rsplit("/", 1)[-1]
    return name.split("@", 1)[0].partition(":")[2].lower()


def shape(before, after, database, paths):
    """(what the migration moves, problems) for its commit.

    before and after are `openclaw.quadlets` at origin/main and in the
    worktree, paths the files the commit changes. The commit may change only
    the database unit's Image= (to a fixed tag) and one data Volume= source
    (to a volume that is not the old one, at the same mount and options)."""
    problems = []
    other = sorted(p for p in paths if p != QUADLETS and not p.startswith("docs/"))
    if QUADLETS not in paths:
        problems.append(f"the commit does not change {QUADLETS}")
    if other:
        problems.append(f"the commit changes more than {QUADLETS} and docs: {', '.join(other)}")
    old, new = backup_gate.sections(before), backup_gate.sections(after)
    if database not in old or database not in new:
        return None, problems + [f"{database} is not a unit in {QUADLETS}"]
    moved = sorted(u for u in set(old) | set(new) if old.get(u) != new.get(u))
    if moved != [database]:
        problems.append(f"the commit must change only {database}, and changes "
                        f"{', '.join(moved) or 'no unit'}")
    a, b = old[database], new[database]
    if _body(a) != _body(b):
        problems.append(f"the commit changes {database} beyond its Image= and Volume=")
    images = values(a, "Image"), values(b, "Image")
    if len(images[0]) != 1 or len(images[1]) != 1 or images[0] == images[1]:
        problems.append(f"the commit does not move {database}'s one Image=")
    elif _tag(images[1][0]) in FLOATING_TAGS:
        problems.append(f"the new image {images[1][0]} floats; name the new major's tag")
    volumes = values(a, "Volume"), values(b, "Volume")
    pairs = [(x, y) for x, y in zip(*volumes) if x != y]
    info = None
    if len(volumes[0]) != len(volumes[1]) or len(pairs) != 1:
        problems.append(f"the commit must point exactly one of {database}'s Volume= lines "
                        "at a new volume")
    else:
        (src_a, _, rest_a), (src_b, _, rest_b) = (pairs[0][0].partition(":"),
                                                  pairs[0][1].partition(":"))
        if rest_a != rest_b or not rest_b:
            problems.append(f"the new volume {src_b} must keep the mount and options {rest_a}")
        if (not VOLUME_NAME.fullmatch(src_a) or not VOLUME_NAME.fullmatch(src_b)
                or src_b.endswith(".volume") or src_a == src_b):
            problems.append("the data Volume= must move from one named podman volume to a new "
                            "one (letters, digits, _ . -; not a .volume unit)")
        secrets = [v.split(",", 1)[0] for v in values(b, "Secret")
                   if "target=POSTGRES_PASSWORD" in v]
        if len(secrets) != 1:
            problems.append(f"{database} has no POSTGRES_PASSWORD secret")
        unsupported = [key for key in UNSUPPORTED if values(b, key)]
        if any(v.split("=", 1)[0].strip() == "PGDATA" for v in values(b, "Environment")):
            unsupported.append("Environment=PGDATA")
        if unsupported:
            problems.append(f"{database} sets {', '.join(unsupported)}; the migration lane copies "
                            "a database the image runs as it ships, so move this one by hand")
        containers = values(b, "ContainerName")
        info = {"database": database,
                "container": containers[0] if containers else database.rsplit(".", 1)[0],
                "old_image": images[0][0] if images[0] else "",
                "image": images[1][0] if images[1] else "",
                "old_volume": src_a, "volume": src_b,
                "mount": rest_b.split(":", 1)[0], "secret": secrets[0] if secrets else ""}
    return (None if problems else info), problems


def dependents(after, database):
    """The units in `openclaw.quadlets` that depend on the database unit."""
    name = database.rsplit(".", 1)[0]
    found = set()
    for unit, section in backup_gate.sections(after).items():
        if unit == database:
            continue
        words = " ".join(v for key in DEPENDS for v in values(section, key)).split()
        if database in words or f"{name}.service" in words:
            found.add(unit)
    return sorted(found)


def on_main(cid, git):
    """True when origin/main holds a commit of this change (its
    `Marble-Change: <pass>/<cid>` line), False when not, None when git could
    not tell. git is deploy.git."""
    try:
        git("fetch", "-q", "origin")
        found = git("log", "--format=%H", "-F", f"--grep=Marble-Change: {PASS}/{cid}", "origin/main")
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None
    return bool(found.strip())


def host_json(args, timeout):
    """Run marble/db-backup.py on the host; (receipt or None, error text)."""
    proc = host(f"{DB_BACKUP} {' '.join(shlex.quote(a) for a in args)}", timeout=timeout)
    out = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    err = proc.stderr.decode("utf-8", "replace").strip()
    receipt = None
    if out:
        try:
            receipt = json.loads(out[-1])
        except ValueError:
            receipt = None
    if proc.returncode != 0 or not isinstance(receipt, dict):
        return receipt if isinstance(receipt, dict) else None, (
            err[-600:] or f"db-backup.py {args[0]} exited {proc.returncode}")
    return receipt, ""


def systemctl(verb, units, timeout=120):
    """systemctl --user <verb> units on the host; '' or the error."""
    if not units:
        return ""
    proc = host(f"systemctl --user {verb} {' '.join(shlex.quote(u) for u in units)}",
                timeout=timeout)
    if proc.returncode == 0:
        return ""
    return (proc.stderr.decode("utf-8", "replace").strip()[-400:]
            or f"systemctl {verb} exited {proc.returncode}")


def volume_exists(volume):
    """True or False, or None when the host did not answer."""
    proc = host(f"podman volume exists {shlex.quote(volume)}", timeout=30)
    return {0: True, 1: False}.get(proc.returncode)
