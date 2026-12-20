#!/usr/bin/env python3
"""marble-migration's push stage (#1114): the change lane's gates, then the copy.

deploy.push_main() runs every gate the change lane runs: the worktree
receipt, live claims, the guard files, Marble's own tagged commits,
owner-keep, the claim beads and the backup gate. Once they pass, and just
before the push, cut_over() stops the units that depend on the database,
dumps it again and copies the dump into the new volume with the new image
(`db-backup.py cutover`). Only when the copy matches its dump does the commit
go to main, so main never names a volume that holds no data. When the copy
fails, the new volume is removed, the units start again and nothing is
pushed. The deploy step then starts the new image on the new volume."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import budget, done  # noqa: E402
import deploy  # noqa: E402
import migrate  # noqa: E402

STOP_TIMEOUT = 90
CUTOVER_TIMEOUT = 200
PUSH_RESERVE = 45  # left for `git push` after the copy
CUTOVER_FLOOR = 90  # the least a copy is started with


def start_again(needed):
    """Start the stopped units again; ' (and they did not start: ...)' or ''."""
    why = migrate.systemctl("start", needed)
    return f"; and {', '.join(needed)} did not start again: {why}" if why else ""


def cut_over(cid, info, needed):
    def hook(paths, units, restart):
        if why := migrate.cutoff():
            return why
        left = budget(CUTOVER_TIMEOUT + PUSH_RESERVE + STOP_TIMEOUT)
        if left < CUTOVER_FLOOR + PUSH_RESERVE + STOP_TIMEOUT:
            return (f"only {left:.0f}s are left in the step, too few to stop the apps, "
                    "copy the database and push; nothing was stopped")
        # Recorded first: a step killed mid-stop still leaves migrate-finish the
        # units to start again.
        migrate.write_record(cid, stage="cutover", stopped=needed)
        if why := migrate.systemctl("stop", needed, timeout=STOP_TIMEOUT):
            return f"could not stop {', '.join(needed)}: {why}" + start_again(needed)
        receipt, err = migrate.host_json(
            ["cutover", "--name", info["container"], "--image", info["image"],
             "--mount", info["mount"], "--secret", info["secret"], "--volume", info["volume"]],
            budget(CUTOVER_TIMEOUT + PUSH_RESERVE) - PUSH_RESERVE)
        if err or not (receipt or {}).get("ok"):
            migrate.write_record(cid, stage="cutover",
                                 cutover={**(receipt or {}), "ok": False, "error": err})
            return f"the copy into {info['volume']} failed: {err or receipt}" + start_again(needed)
        migrate.write_record(cid, stage="cutover", cutover=receipt)
        print(f"cutover: {info['volume']} holds {receipt.get('actual')}", file=sys.stderr)
        return ""
    return hook


def main():
    cid = migrate.change_id()
    deploy.load_change(cid)
    meta = {"marble.migration_stage": "push", "marble.change": cid}
    record = migrate.read_record(cid)
    info = record.get("info") or {}
    if (not (record.get("backup") or {}).get("ok") or not (record.get("rehearse") or {}).get("ok")
            or not info):
        deploy.push_closed("skipped", "skipped", deploy.load_change(cid),
                           f"Migration {cid}: not pushed without a passing rehearsal.")
    if why := migrate.cutoff():
        deploy.push_closed("skipped", "skipped", deploy.load_change(cid),
                           f"Migration {cid} not pushed: {why}")
    deploy.push_main(before_push=cut_over(cid, info, record.get("dependents") or []))
    done("fail", f"Migration {cid}: the push step returned without closing.", meta)


if __name__ == "__main__":
    main()
