#!/usr/bin/env python3
"""marble-migration's rehearsal stage (#1114).

Restores the backup stage's dump with the new image into a scratch volume,
under `--network none`, at the live unit's mount and with its password
secret, and compares rows and tables with the dump (`db-backup.py rehearse`).
The new image must run a major no older than the live one. The scratch
volume is removed; the live database is not touched."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import done  # noqa: E402
import deploy  # noqa: E402
import migrate  # noqa: E402

REHEARSE_TIMEOUT = 230


def main():
    cid = migrate.change_id()
    change = deploy.load_change(cid)
    meta = {"marble.migration_stage": "rehearse", "marble.change": cid}
    record = migrate.read_record(cid)
    info = record.get("info") or {}
    if not (record.get("backup") or {}).get("ok") or not info:
        done("skipped", f"Migration {cid}: no rehearsal without a backup that read back.", meta)
    if why := migrate.cutoff():
        migrate.write_record(cid, stage="rehearse", rehearse={"ok": False, "error": why})
        done("skipped", f"Migration {cid} not rehearsed: {why}", meta)
    receipt, err = migrate.host_json(
        ["rehearse", "--name", info["container"], "--image", info["image"],
         "--mount", info["mount"], "--secret", info["secret"]], REHEARSE_TIMEOUT)
    receipt = receipt or {}
    if not err and int(receipt.get("server_version_num") or 0) // 10000 < \
            int(receipt.get("from") or 0) // 10000:
        err = (f"{info['image']} runs PostgreSQL {receipt['server_version_num'] // 10000}, "
               f"older than the live {receipt['from'] // 10000}")
    if not err and not receipt.get("ok"):
        err = (f"the copy has {receipt.get('actual')} of {receipt.get('expected')} rows and "
               f"{receipt.get('tables')}/{receipt.get('expected_tables')} tables")
    if err:
        migrate.write_record(cid, stage="rehearse", rehearse={**receipt, "ok": False, "error": err})
        done("fail", f"Migration {cid}: the rehearsal of {change['title']} failed: {err}", meta)
    migrate.write_record(cid, stage="rehearse", rehearse=receipt)
    done("pass", f"Migration {cid}: rehearsed {info['database']} on {info['image']} with no "
                 f"network: PostgreSQL {receipt['from'] // 10000} to "
                 f"{receipt['server_version_num'] // 10000}, {receipt['actual']}, "
                 f"{receipt['tables']} tables.", meta)


if __name__ == "__main__":
    main()
