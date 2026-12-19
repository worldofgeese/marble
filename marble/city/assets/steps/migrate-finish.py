#!/usr/bin/env python3
"""marble-migration's last stage (#1114): leave the database's apps running.

It runs after undo whatever came before. When the copy ran but its commit
never reached main (the push step recorded no push and the deploy step
installed nothing), the units the push stage stopped start again on the old
database, the half-made or unused new volume is removed, and so is a copy
server a killed step left behind. When the commit reached main and the
deploy step installed it, the deploy step started them, and settle or undo
proved them; this stage only starts any that are still down. When the commit
reached main but was not installed, it leaves them stopped and fails: they
would write to the old volume while main names the new one. When the push
step was stopped mid-push, so nobody knows whether main has the commit, it
leaves everything as it is and fails, and so it does when the push step
reports no push but origin/main holds the change's commit, or git cannot
tell."""
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import done  # noqa: E402
import deploy  # noqa: E402
import migrate  # noqa: E402
import settle  # noqa: E402


def main():
    cid = migrate.change_id()
    deploy.load_change(cid)
    meta = {"marble.migration_stage": "finish", "marble.change": cid}
    record = migrate.read_record(cid)
    info, stopped = record.get("info") or {}, record.get("stopped") or []
    if not stopped:
        done("pass", f"Migration {cid}: nothing was stopped, so nothing to start.", meta)
    pushed = (deploy.read_push_record(cid) or {}).get("result")
    deployed, _meta, _error = settle.deploy_record(cid)
    if pushed == "pushing" and deployed != "applied":
        # The push step stopped between its record and its end: the commit may
        # be on main, so the new volume may be the one main names.
        done("fail", f"Migration {cid}: the push step did not finish, so it is not known whether "
                     f"the commit reached main. {', '.join(stopped)} stay stopped and "
                     f"{info['volume']} is kept: check main, then install it or revert it, and "
                     "start them.", {**meta, "gc.failure_class": "hard"})
    reached = migrate.on_main(cid, deploy.git) if pushed != "pushed" else True
    if pushed != "pushed" and deployed != "applied" and reached is not False:
        # A push that failed may still have reached main; a volume main names
        # is never removed.
        done("fail", f"Migration {cid}: the push step did not push, but "
                     + ("origin/main holds the commit" if reached else "git cannot tell whether origin/main "
                        "holds the commit") + f". {', '.join(stopped)} stay stopped and {info['volume']} "
                     "is kept: install main or revert the commit, then start them.",
             {**meta, "gc.failure_class": "hard"})
    if pushed != "pushed" and deployed != "applied":
        # db-backup.py names its copy server marble-cutover-<database>; the
        # city's container name is <database>-db.
        scratch = shlex.quote(f"marble-cutover-{info['container'].removesuffix('-db')}")
        migrate.host(f"podman rm -f {scratch} >/dev/null 2>&1; true", timeout=60)
        gone = migrate.volume_exists(info["volume"]) is False or not migrate.host(
            f"podman volume rm {shlex.quote(info['volume'])}", timeout=60).returncode
        why = migrate.systemctl("start", stopped)
        migrate.write_record(cid, stage="finish", finish={"started": stopped, "error": why,
                                                          "volume_removed": gone})
        if why or not gone:
            done("fail", f"Migration {cid} did not reach main, and the clean-up is incomplete: "
                         + "; ".join(x for x in (
                             why and f"{', '.join(stopped)} did not start: {why}",
                             not gone and f"{info['volume']} was not removed") if x), meta)
        done("pass", f"Migration {cid} did not reach main: {', '.join(stopped)} run on "
                     f"{info['old_volume']} again and {info['volume']} is removed.", meta)
    if deployed != "applied":
        done("fail", f"Migration {cid} reached main but was not installed: {', '.join(stopped)} "
                     f"stay stopped, since main names {info['volume']}. Install main, or revert "
                     "the commit, then start them.", {**meta, "gc.failure_class": "hard"})
    why = migrate.systemctl("start", stopped)
    migrate.write_record(cid, stage="finish", finish={"started": stopped, "error": why})
    if why:
        done("fail", f"Migration {cid}: {', '.join(stopped)} did not start: {why}", meta)
    done("pass", f"Migration {cid}: {', '.join(stopped)} are running.", meta)


if __name__ == "__main__":
    main()
