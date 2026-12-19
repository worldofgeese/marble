#!/usr/bin/env python3
"""marble-migration's backup stage (#1114): check the commit, back up, read back.

The maintainer's apply committed the migration in its worktree. This stage
checks that the commit moves only the database's Image= and data Volume=
(migrate.shape), that every unit that depends on the database is in the
change's units (the deploy step restarts only those), that the old volume
exists and the new one does not. Then it runs a fresh logical backup of every
database (db-logical-backup.service) and reads this database's artifacts back
against the manifest (`db-backup.py verify`). The receipt goes into
PASS_DIR/<change>-migration.json for the stages after it."""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import done  # noqa: E402
import deploy  # noqa: E402
import migrate  # noqa: E402

BACKUP_TIMEOUT = 150
VERIFY_TIMEOUT = 60


def skip(cid, why, **fields):
    migrate.write_record(cid, stage="backup", backup={"ok": False, "error": why}, **fields)
    done("skipped", f"Migration {cid} not started: {why}",
         {"marble.migration_stage": "backup", "marble.change": cid})


def main():
    cid = migrate.change_id()
    change = deploy.load_change(cid)
    database = str(change.get("database") or "")
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    if why := migrate.cutoff():
        skip(cid, why)
    if not deploy.RECEIPT:
        skip(cid, "the apply step's worktree receipt is missing")
    deploy.verify_worktree()
    if not deploy.git("rev-list", "origin/main..HEAD").split():
        skip(cid, "the apply step made no commit")
    paths = deploy.git("diff", "--name-only", "origin/main..HEAD").split()
    before = deploy.git("show", f"origin/main:{migrate.QUADLETS}")
    after = (Path(deploy.WORKTREE) / migrate.QUADLETS).read_text()
    info, problems = migrate.shape(before, after, database, paths)
    if problems:
        skip(cid, "; ".join(problems))
    units = {u for u in change["units"].split(",") if u}
    needed = migrate.dependents(after, database)
    missing = sorted(set(needed + [database]) - units)
    if missing:
        skip(cid, f"its units must name {', '.join(missing)}: the deploy step restarts only "
                  "the units a change names", info=info)
    for volume, want in ((info["old_volume"], True), (info["volume"], False)):
        found = migrate.volume_exists(volume)
        if found is None:
            done("fail", f"Migration {cid}: the host did not answer whether {volume} exists.",
                 {"marble.migration_stage": "backup", "marble.change": cid})
        if found != want:
            skip(cid, f"volume {volume} {'is missing' if want else 'exists already'}", info=info)
    proc = migrate.host("systemctl --user start db-logical-backup.service", timeout=BACKUP_TIMEOUT)
    if proc.returncode != 0:
        why = proc.stderr.decode("utf-8", "replace").strip()[-400:] or f"exit {proc.returncode}"
        migrate.write_record(cid, stage="backup", info=info, backup={"ok": False, "error": why})
        done("fail", f"Migration {cid}: the logical backup failed: {why}",
             {"marble.migration_stage": "backup", "marble.change": cid})
    receipt, err = migrate.host_json(["verify", "--name", info["container"]], VERIFY_TIMEOUT)
    if receipt and receipt.get("ok") and str(receipt.get("created", "")) < started:
        err = f"the newest backup is from {receipt.get('created')}, before this stage began"
    if err or not receipt or not receipt.get("ok"):
        migrate.write_record(cid, stage="backup", info=info, dependents=needed,
                             backup={"ok": False, "error": err or "the readback failed"})
        done("fail", f"Migration {cid}: the backup of {database} does not read back: {err}",
             {"marble.migration_stage": "backup", "marble.change": cid})
    migrate.write_record(cid, stage="backup", info=info, dependents=needed,
                         backup={**receipt, "backup_ok": True, "readback_ok": True,
                                 "backup_path": receipt.get("path", "")})
    done("pass", f"Migration {cid}: {database} backed up at {receipt['created']} and read back "
                 f"({len(receipt.get('artifacts') or {})} artifacts); it moves from "
                 f"{info['old_volume']} to {info['volume']} on {info['image']}.",
         {"marble.migration_stage": "backup", "marble.change": cid, "marble.database": database})


if __name__ == "__main__":
    main()
