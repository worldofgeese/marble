#!/usr/bin/env python3
"""Logical, restore-tested backups of every live openclaw database.

Zerobyte copies a volume; it cannot see inside a running database.  This host
script therefore writes consistent logical dumps into
`openclaw_db_logical_backups/current`, and the nightly Zerobyte job "Database
Logical Backups - Daily" copies that directory to mother.  The manifest is
written last, so a failed run never leaves a verified-looking directory.

    db-backup.py backup        dump every live database
    db-backup.py restore-test  restore the current dumps into throwaway
                               containers and compare row and table counts;
                               writes the receipt restore-proof.json
    db-backup.py verify --name N
                               read N's artifacts in current/ back against
                               the manifest (a migration's backup stage)
    db-backup.py rehearse --name N --image I --mount M --secret S
                               restore N's current dump with image I into a
                               scratch volume, no network, and compare counts
    db-backup.py cutover --name N --image I --mount M --secret S --volume V
                               dump N again and restore it with image I into
                               the new volume V, which the migration keeps

The last three serve marble-migration (ticket #1114); each prints its receipt
as one JSON line.

PostgreSQL databases use `pg_dump -Fc` plus globals, a recovery catalog and a
bundle.  Redis databases use an RDB snapshot plus INFO.  SQLite databases
(vaultwarden) use SQLite's online backup API, which copies a consistent
snapshot of a live database in WAL mode under a read transaction, plus an
integrity check and row counts.  Restore tests run with `--network none`
against the same image the live container uses, so a dump is never called
proof until it has been restored; an SQLite copy is restored by opening it
and repeating the integrity check and the row counts.

db-restore-test.timer runs the restore test every night (bead 832c.8.8.2).  Its
receipt, `openclaw_db_logical_backups/restore-proof.json`, is written on every
run, also when a restore fails, so an old passing receipt never outlives a
failed night: `ok`, `error`, start and finish times, the manifest it tested,
and per database the expected and restored row counts and table counts.

Secrets are read only inside the database containers.  A redis password is
passed as an environment reference, never as an argv value on the host.
Exit codes: 0 success, 1 failure, 2 usage.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

VOLUME = "openclaw_db_logical_backups"
CURRENT = "current"
TMP = "tmp"
MANIFEST = "manifest.json"
FAILED = "BACKUP_FAILED"
LOCK = ".backup.lock"
PROOF = "restore-proof.json"
PROOF_FORMAT = 2
FORMAT = 3

# Tables a restore must bring back: ordinary and partitioned tables outside the
# system schemas and TimescaleDB's schemas. CREATE EXTENSION makes the catalog
# tables in the scratch database, and chunk names in _timescaledb_internal are
# not stable across a restore: on 2026-12-01 two chunks of tracearr's 1075 came
# back as one `_hyper_4_<n>_chunk_compressed` under a new name. The hypertables'
# data is proven by the row counts and the `hypertables` count instead.
TABLE_SCHEMA_SKIP = r"^(pg_|information_schema$|_?timescaledb)"
PG_TABLES_SQL = (
    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
    "WHERE c.relkind IN ('r','p') "
    f"AND n.nspname !~ '{TABLE_SCHEMA_SKIP}'")

# Proof tables: stable, core tables whose exact row counts are cheap to read.
PROOF_SQL = {
    "readeck": "'bookmark', (SELECT count(*) FROM bookmark), "
               "'bookmark_search', (SELECT count(*) FROM bookmark_search), "
               "'user', (SELECT count(*) FROM \"user\")",
    "miniflux": "'entries', (SELECT count(*) FROM entries), "
                "'feed_icons', (SELECT count(*) FROM feed_icons), "
                "'users', (SELECT count(*) FROM users)",
    "tracearr": "'media', (SELECT count(*) FROM media), "
                "'library_items', (SELECT count(*) FROM library_items), "
                "'library_item_versions', (SELECT count(*) FROM library_item_versions), "
                "'hypertables', (SELECT count(*) FROM timescaledb_information.hypertables)",
    "joshu": "'documents', (SELECT count(*) FROM documents), "
             "'memory_units', (SELECT count(*) FROM memory_units), "
             "'entities', (SELECT count(*) FROM entities)",
}

# `bin` is the directory holding the server's own client tools; joshu keeps
# PostgreSQL 17 outside PATH.  `socket` means the server listens on /tmp
# instead of TCP.  `owner` is the role that owns the database.
PGSQL = {
    "readeck": {"container": "readeck-db", "user": "readeck", "owner": "readeck",
                "db": "readeck", "socket": False, "bin": "/usr/bin/",
                "timescale": False, "manual": False,
                "restore_mount": "/var/lib/postgresql"},
    "miniflux": {"container": "miniflux-db", "user": "miniflux", "owner": "miniflux",
                 "db": "miniflux", "socket": False, "bin": "/usr/bin/",
                 "timescale": False, "manual": False,
                 "restore_mount": "/var/lib/postgresql"},
    "tracearr": {"container": "tracearr-db", "user": "tracearr", "owner": "tracearr",
                 "db": "tracearr", "socket": False, "bin": "/usr/bin/",
                 "timescale": True, "manual": False,
                 "restore_mount": "/home/postgres/pgdata"},
    "joshu": {"container": "joshu", "user": "postgres", "owner": "hindsight",
              "db": "hindsight", "socket": True, "bin": "/usr/lib/postgresql/17/bin/",
              "timescale": False, "manual": True, "restore_mount": "/pgdata"},
}

REDIS = {
    "blot-redis": {"container": "blot-redis", "auth": False},
    "tracearr-redis": {"container": "tracearr-redis", "auth": True},
}

# SQLite databases are files inside the app's volume.  The host user owns the
# rootless volume (container root maps to it), so the online backup API reads
# the live file directly; nothing is written into the app's volume.  Vaultwarden's
# own `vaultwarden backup` (VACUUM INTO) is the same consistency guarantee but
# can only write db_<time>.sqlite3 into /data, the live volume, which would
# then need deleting there.  `tables` are the proof row counts.
SQLITE = {
    "vaultwarden": {"volume": "openclaw_vaultwarden_data", "file": "db.sqlite3",
                    "tables": ("users", "ciphers", "folders", "organizations")},
}

CATALOG_SQL = r"""
SET timezone = 'UTC';
SELECT jsonb_build_object(
 'roles', (SELECT coalesce(jsonb_agg(to_jsonb(r)-'oid' ORDER BY rolname),'[]')
           FROM pg_authid r WHERE rolname !~ '^pg_'),
 'memberships', (SELECT coalesce(jsonb_agg(jsonb_build_object(
     'role',pg_get_userbyid(roleid),'member',pg_get_userbyid(member),
     'grantor',pg_get_userbyid(grantor),'admin',admin_option,
     'inherit',inherit_option,'set',set_option) ORDER BY roleid::regrole::text,member::regrole::text),'[]')
     FROM pg_auth_members),
 'settings', (SELECT coalesce(jsonb_agg(jsonb_build_object(
     'role',CASE WHEN setrole=0 THEN '' ELSE pg_get_userbyid(setrole) END,
     'database',CASE WHEN setdatabase=0 THEN '' ELSE (SELECT datname FROM pg_database WHERE oid=setdatabase) END,
     'config',setconfig) ORDER BY setrole::regrole::text,setdatabase),'[]')
     FROM pg_db_role_setting WHERE setdatabase=0 OR setdatabase=(SELECT oid FROM pg_database WHERE datname=current_database())),
 'database', (SELECT jsonb_build_object('name',datname,'owner',pg_get_userbyid(datdba),
     'acl',datacl,'encoding',encoding,'provider',datlocprovider,
     'collate',datcollate,'ctype',datctype,'locale',datlocale,'limit',datconnlimit)
     FROM pg_database WHERE datname=current_database()),
 'schemas', (SELECT coalesce(jsonb_agg(jsonb_build_object('name',nspname,
     'owner',pg_get_userbyid(nspowner),'acl',nspacl) ORDER BY nspname),'[]')
     FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'),
 'relations', (SELECT coalesce(jsonb_agg(jsonb_build_object('schema',n.nspname,'name',c.relname,
     'kind',c.relkind,'owner',pg_get_userbyid(c.relowner),'acl',c.relacl) ORDER BY n.nspname,c.relname),'[]')
     FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
     WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'),
 'columns', (SELECT coalesce(jsonb_agg(jsonb_build_object('schema',n.nspname,'table',c.relname,
     'column',a.attname,'acl',a.attacl) ORDER BY n.nspname,c.relname,a.attname),'[]')
     FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
     WHERE a.attnum>0 AND NOT a.attisdropped AND a.attacl IS NOT NULL
       AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'),
 'routines', (SELECT coalesce(jsonb_agg(jsonb_build_object('schema',n.nspname,'name',p.proname,
     'args',pg_get_function_identity_arguments(p.oid),'owner',pg_get_userbyid(p.proowner),
     'acl',p.proacl) ORDER BY n.nspname,p.proname,pg_get_function_identity_arguments(p.oid)),'[]')
     FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
     WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'),
 'types', (SELECT coalesce(jsonb_agg(jsonb_build_object('schema',n.nspname,'name',t.typname,
     'owner',pg_get_userbyid(t.typowner),'acl',t.typacl) ORDER BY n.nspname,t.typname),'[]')
     FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
     WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'),
 'defaults', (SELECT coalesce(jsonb_agg(jsonb_build_object('role',pg_get_userbyid(d.defaclrole),
     'schema',coalesce(n.nspname,''),'kind',d.defaclobjtype,'acl',d.defaclacl)
     ORDER BY d.defaclrole::regrole::text,coalesce(n.nspname,''),d.defaclobjtype),'[]')
     FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid=d.defaclnamespace),
 'largeobjects', (SELECT coalesce(jsonb_agg(jsonb_build_object('oid',oid,
     'owner',pg_get_userbyid(lomowner),'acl',lomacl) ORDER BY oid),'[]') FROM pg_largeobject_metadata)
);
"""


class Failure(RuntimeError):
    """A database could not be dumped or restored; the run is not proof."""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message):
    print(f"{now()} {message}", flush=True)


def run(argv, *, timeout=3600, stdout=None, stdin=None, text=False):
    """Run a host command, never echoing secrets from its stderr."""
    result = subprocess.run(
        argv, stdout=stdout if stdout is not None else subprocess.PIPE,
        stderr=subprocess.PIPE, stdin=stdin, timeout=timeout)
    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        raise Failure(f"{Path(argv[0]).name} exited {result.returncode}: {detail[-1200:]}")
    if text:
        return (result.stdout or b"").decode("utf-8", "replace")
    return result.stdout or b""


def podman(*argv, **kwargs):
    return run(["podman", *argv], **kwargs)


def exec_(container, *argv, root=False, **kwargs):
    prefix = ["podman", "exec"] + (["--user", "0"] if root else [])
    return run([*prefix, container, *argv], **kwargs)


def volume_root(override):
    if override:
        return Path(override)
    try:
        out = podman("volume", "inspect", VOLUME, "--format", "{{.Mountpoint}}", text=True)
    except Failure as exc:
        raise Failure(f"volume {VOLUME} is missing: {exc}") from None
    return Path(out.strip())


def psql_args(spec, *, db=None, sql=None):
    args = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
    if spec["socket"]:
        args += ["-h", "/tmp"]
    args += ["-U", spec["user"], "-d", db or spec["db"]]
    if sql:
        args += ["-c", sql]
    return [spec["bin"] + args[0], *args[1:]]


def proof_sql(name):
    return f"SELECT jsonb_build_object({PROOF_SQL[name]})"


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def catalog_tables(catalog):
    """The table count PG_TABLES_SQL must return for a restore of `catalog`."""
    skip = re.compile(TABLE_SCHEMA_SKIP)
    return sum(1 for rel in catalog["relations"]
               if rel["kind"] in ("r", "p") and not skip.match(rel["schema"]))


def write_atomic(path, data, mode=0o600):
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def restore_globals(raw, owner):
    """Comment out bootstrap roles that the restore image already creates."""
    bootstrap = {owner, "postgres"}
    found = set()
    lines = []
    for line in raw.decode("utf-8").splitlines():
        role = line.rstrip(";").removeprefix("CREATE ROLE ")
        if line.startswith("CREATE ROLE ") and line.endswith(";") and role in bootstrap:
            lines.append(f"-- bootstrap role already exists: {role}")
            found.add(role)
        else:
            lines.append(line)
    if owner not in found:
        raise Failure(f"globals do not create the expected role {owner}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def dump_postgres(name, spec, stage):
    started = time.monotonic()
    cid = spec["container"]
    if podman("inspect", cid, "--format", "{{.State.Running}}", text=True).strip() != "true":
        raise Failure(f"{name}: container {cid} is not running")
    identity = exec_(cid, *psql_args(spec, sql=(
        "SELECT current_database(), current_user, "
        "current_setting('server_version_num'), system_identifier "
        "FROM pg_control_system()")), text=True).strip()
    fields = identity.split("|")
    if len(fields) != 4 or fields[0] != spec["db"]:
        raise Failure(f"{name}: unexpected database identity {identity!r}")

    catalog = json.loads(exec_(cid, *psql_args(spec, sql=CATALOG_SQL), text=True))
    catalog["proof"] = json.loads(
        exec_(cid, *psql_args(spec, sql=proof_sql(name)), text=True))
    write_atomic(stage / f"{name}.catalog.json",
                 json.dumps(catalog, indent=1, sort_keys=True).encode() + b"\n")

    globals_raw = exec_(cid, f"{spec['bin']}pg_dumpall",
                        *(["-h", "/tmp"] if spec["socket"] else []),
                        "-U", spec["user"], "--globals-only")
    write_atomic(stage / f"{name}.globals.sql", globals_raw)
    write_atomic(stage / f"{name}.globals.restore.sql",
                 restore_globals(globals_raw, spec["owner"]))

    dump = stage / f"{name}.dump"
    argv = [f"{spec['bin']}pg_dump", *(["-h", "/tmp"] if spec["socket"] else []),
            "-U", spec["user"], "-d", spec["db"], "-Fc", "--no-tablespaces"]
    with open(dump, "wb") as output:
        result = subprocess.run(["podman", "exec", cid, *argv],
                                stdout=output, stderr=subprocess.PIPE, timeout=3600)
    if result.returncode != 0:
        dump.unlink(missing_ok=True)
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise Failure(f"{name}: pg_dump exited {result.returncode}: {detail[-1200:]}")

    with open(dump, "rb") as listing:
        run(["podman", "exec", "-i", cid, f"{spec['bin']}pg_restore", "--list"],
            stdin=listing)

    with tarfile.open(stage / f"{name}.bundle", "w") as bundle:
        for filename, member in ((f"{name}.globals.restore.sql", "globals.sql"),
                                 (f"{name}.dump", "database.dump"),
                                 (f"{name}.catalog.json", "expected.json"),
                                 ("catalog.sql", "catalog.sql")):
            bundle.add(stage / filename, arcname=member, recursive=False)

    log(f"{name}: postgres {fields[3]} {int(fields[2]) // 10000}, "
        f"dump {dump.stat().st_size} B in {time.monotonic() - started:.1f}s")
    return {
        "kind": "postgres",
        "server_version_num": int(fields[2]),
        "database": fields[0],
        "owner": spec["owner"],
        "proof": catalog["proof"],
        "warnings": [line for line in
                     result.stderr.decode("utf-8", "replace").splitlines() if line.strip()],
        "artifacts": {filename: sha256(stage / filename) for filename in (
            f"{name}.dump", f"{name}.globals.sql", f"{name}.globals.restore.sql",
            f"{name}.catalog.json", f"{name}.bundle")},
    }


def _int_field(line, key):
    for part in line.replace(":", ",").split(","):
        if part.startswith(key + "="):
            return int(part.split("=", 1)[1])
    return 0


def redis_info(name, spec):
    cid = spec["container"]
    if spec["auth"]:
        def cli(*args):
            return exec_(cid, "sh", "-c",
                         'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli "$@"',
                         "redis-cli", *args, text=True)
    else:
        def cli(*args):
            return exec_(cid, "redis-cli", *args, text=True)

    server = cli("INFO", "server")
    keyspace = cli("INFO", "keyspace")
    version = next((line.split(":", 1)[1].strip()
                    for line in server.splitlines() if line.startswith("redis_version:")), "")
    db0 = next((line.strip() for line in keyspace.splitlines() if line.startswith("db0:")), "")
    return {"redis_version": version, "keyspace": db0, "dbsize": int(cli("DBSIZE").strip()),
            "expires": _int_field(db0, "expires")}


def dump_redis(name, spec, stage):
    started = time.monotonic()
    cid = spec["container"]
    before = redis_info(name, spec)
    remote = f"/tmp/fleet-832c-8.1-{name}.rdb"
    if spec["auth"]:
        exec_(cid, "sh", "-c",
              f'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --rdb {remote}')
    else:
        exec_(cid, "redis-cli", "--rdb", remote)
    podman("cp", f"{cid}:{remote}", str(stage / f"{name}.rdb"))
    exec_(cid, "rm", "-f", remote)
    after = redis_info(name, spec)
    info = {**after, "dbsize_before": before["dbsize"],
            "keyspace_before": before["keyspace"],
            "rdb_bytes": (stage / f"{name}.rdb").stat().st_size}
    write_atomic(stage / f"{name}.info.json",
                 json.dumps(info, indent=1, sort_keys=True).encode() + b"\n")
    log(f"{name}: redis {info['redis_version']} dbsize {before['dbsize']}"
        f"->{after['dbsize']}, rdb {info['rdb_bytes']} B in "
        f"{time.monotonic() - started:.1f}s")
    return {"kind": "redis", "proof": {"dbsize": after["dbsize"],
                                       "expires": after["expires"]},
            "dbsize_before": before["dbsize"], "dbsize_after": after["dbsize"],
            "expires": after["expires"],
            "artifacts": {f"{name}.rdb": sha256(stage / f"{name}.rdb"),
                          f"{name}.info.json": sha256(stage / f"{name}.info.json")}}


def sqlite_proof(connection, spec):
    """(integrity, counts) read from one open SQLite connection."""
    integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    counts = {table: connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
              for table in spec["tables"]}
    return integrity, counts


def sqlite_tables(connection):
    return connection.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'").fetchone()[0]


def sqlite_source(spec):
    mount = podman("volume", "inspect", spec["volume"], "--format", "{{.Mountpoint}}",
                   text=True).strip()
    source = Path(mount) / spec["file"]
    if not source.is_file():
        raise Failure(f"{source} is missing")
    return source


def dump_sqlite(name, spec, stage, source=None):
    started = time.monotonic()
    source = Path(source) if source else sqlite_source(spec)
    target = stage / f"{name}.sqlite3"
    # mode=ro: this process never writes the live database; in WAL mode the
    # reader still maps the -shm file the app keeps, which is how SQLite
    # readers share a live database.
    live = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=60)
    copy = sqlite3.connect(target)
    try:
        live.backup(copy)
        version = live.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        raise Failure(f"{name}: sqlite backup failed: {exc}") from None
    finally:
        live.close()
    try:
        copy.execute("PRAGMA journal_mode=DELETE")
        integrity, counts = sqlite_proof(copy, spec)
        tables = sqlite_tables(copy)
    except sqlite3.Error as exc:
        raise Failure(f"{name}: the copy cannot be proven: {exc}") from None
    finally:
        copy.close()
    if integrity != ["ok"]:
        raise Failure(f"{name}: the copy fails PRAGMA integrity_check: {integrity[:5]}")
    os.chmod(target, 0o600)
    info = {"sqlite_version": sqlite3.sqlite_version, "user_version": version,
            "integrity": "ok", "counts": counts, "bytes": target.stat().st_size}
    write_atomic(stage / f"{name}.info.json",
                 json.dumps(info, indent=1, sort_keys=True).encode() + b"\n")
    log(f"{name}: sqlite {info['bytes']} B, {counts} in {time.monotonic() - started:.1f}s")
    return {"kind": "sqlite", "proof": counts, "tables": tables,
            "artifacts": {f"{name}.sqlite3": sha256(target),
                          f"{name}.info.json": sha256(stage / f"{name}.info.json")}}


def restore_sqlite(name, spec, entry, current, proof):
    """Open the published copy read-only and repeat the integrity check and the
    row counts the dump recorded."""
    copy = sqlite3.connect(f"file:{current / (name + '.sqlite3')}?mode=ro", uri=True)
    try:
        integrity, counts = sqlite_proof(copy, spec)
        tables = sqlite_tables(copy)
    finally:
        copy.close()
    # A manifest written before the table count was recorded has none to compare.
    expected_tables = entry.get("tables", tables)
    ok = integrity == ["ok"] and counts == entry["proof"] and tables == expected_tables
    proof[name] = {"ok": ok, "expected": entry["proof"], "actual": counts,
                   "integrity": integrity[:5], "tables": tables,
                   "expected_tables": expected_tables}
    log(f"{name}: reopened {counts} (expected {entry['proof']}, integrity {integrity[:1]}, "
        f"{tables}/{expected_tables} tables)")


def backup(root):
    current, stage = root / CURRENT, root / TMP
    for path in (current, stage):
        path.mkdir(mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
    lock = open(root / LOCK, "a+")
    fcntl.flock(lock, fcntl.LOCK_EX)
    for leftover in stage.iterdir():
        if leftover.is_dir():
            shutil.rmtree(leftover)
        else:
            leftover.unlink()
    (current / MANIFEST).unlink(missing_ok=True)
    (current / FAILED).unlink(missing_ok=True)
    try:
        write_atomic(stage / "catalog.sql", CATALOG_SQL.encode())
        databases = {}
        for name, spec in PGSQL.items():
            databases[name] = dump_postgres(name, spec, stage)
        for name, spec in REDIS.items():
            databases[name] = dump_redis(name, spec, stage)
        for name, spec in SQLITE.items():
            databases[name] = dump_sqlite(name, spec, stage)

        artifacts = {path.name: sha256(path) for path in sorted(stage.iterdir())
                     if path.name != MANIFEST}
        manifest = {"format": FORMAT, "created": now(), "host": socket.gethostname(),
                    "databases": databases, "artifacts": artifacts}
        write_atomic(stage / MANIFEST,
                     json.dumps(manifest, indent=1, sort_keys=True).encode() + b"\n")

        keep = set(artifacts) | {MANIFEST}
        for stale in current.iterdir():
            if stale.name not in keep:
                stale.unlink()
        for filename in artifacts:
            os.replace(stage / filename, current / filename)
        os.replace(stage / MANIFEST, current / MANIFEST)
        log(f"backup: published {len(artifacts)} artifacts for "
            f"{len(databases)} databases")
    except BaseException as exc:
        write_atomic(current / FAILED,
                     f"{now()} {type(exc).__name__}: {exc}\n".encode()[:4000])
        raise
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def wait_ready(container, argv, tries=60, gap=2):
    consecutive = 0
    for _ in range(tries):
        state = subprocess.run(
            ["podman", "inspect", "--format", "{{.State.Running}}", container],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if state.stdout.strip() != b"true":
            logs = subprocess.run(["podman", "logs", container],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT).stdout
            raise Failure(f"{container}: exited before ready: "
                          f"{logs.decode('utf-8', 'replace')[-800:]}")
        result = subprocess.run(["podman", "exec", container, *argv],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        consecutive = consecutive + 1 if result.returncode == 0 else 0
        if consecutive >= 3:
            return
        time.sleep(gap)
    raise Failure(f"{container}: server did not become ready")


def pg_query(container, spec, db, sql, root=False):
    args = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
    if spec["socket"]:
        args += ["-h", "/tmp"]
    args += ["-U", "postgres" if spec["manual"] else spec["user"], "-d", db, "-c", sql]
    return exec_(container, *args, root=root, text=True)


def pg_proof(container, spec, db, root=False):
    """(proof row counts, table count) read from a restored database."""
    counts = json.loads(pg_query(container, spec, db,
                                 f"SELECT jsonb_build_object({PROOF_SQL[spec['name']]})",
                                 root=root))
    tables = int(pg_query(container, spec, db, PG_TABLES_SQL, root=root).strip())
    return counts, tables


def restore_postgres(name, spec, entry, current, proof):
    cid = spec["container"]
    image = podman("inspect", cid, "--format", "{{.Image}}", text=True).strip()
    volume = f"fleet-832c-8.1-restore-{name}"
    scratch = f"fleet-832c-8.1-restore-{name}"
    podman("volume", "create", volume, text=True)
    try:
        if spec["manual"]:
            script = "\n".join([
                "set -eu",
                "install -d -o postgres -g postgres /pgdata",
                "install -m 0644 /dump/database.dump /tmp/database.dump",
                "install -m 0644 /dump/globals.sql /tmp/globals.sql",
                'su postgres -c "/usr/lib/postgresql/17/bin/initdb -D /pgdata/data -A trust '
                '>/tmp/init.log 2>&1"',
                "su postgres -c '/usr/lib/postgresql/17/bin/pg_ctl -D /pgdata/data "
                '-o "-k /tmp -p 5432 -c listen_addresses=" -l /tmp/pg.log start\'',
                "su postgres -c '/usr/lib/postgresql/17/bin/createuser -h /tmp -p 5432 "
                "-U postgres hindsight'",
                "su postgres -c '/usr/lib/postgresql/17/bin/psql -X -q -v ON_ERROR_STOP=1 "
                "-h /tmp -p 5432 -U postgres -d postgres -f /tmp/globals.sql'",
                "su postgres -c '/usr/lib/postgresql/17/bin/pg_restore -h /tmp -p 5432 "
                "-U postgres --create --exit-on-error -d postgres /tmp/database.dump'",
                "exec sleep infinity",
            ])
            podman("run", "-d", "--name", scratch, "--network", "none",
                   "--security-opt", "label=disable",
                   "-v", f"{volume}:{spec['restore_mount']}",
                   "-v", f"{current}/{name}.dump:/dump/database.dump:ro",
                   "-v", f"{current}/{name}.globals.restore.sql:/dump/globals.sql:ro",
                   "--entrypoint", "/bin/bash", image, "-c", script)
            wait_ready(scratch, [f"{spec['bin']}pg_isready", "-h", "/tmp",
                                 "-U", "postgres"])
            actual, tables = pg_proof(scratch, {**spec, "name": name, "user": "postgres"},
                                      "hindsight")
        else:
            start_postgres(name, spec, scratch, volume, spec["restore_mount"], current, image)
            db = load_postgres(scratch, spec, "tracearr_restore")
            actual, tables = pg_proof(scratch, {**spec, "name": name}, db, root=True)
        record_postgres(name, entry, actual, tables, image,
                        catalog_tables(json.loads(
                            (current / f"{name}.catalog.json").read_text())), proof)
    finally:
        cleanup_container(scratch)
        cleanup_volume(volume)


def start_postgres(name, spec, scratch, volume, mount, dumps, image, secret=None):
    """Start a restore server for `name` on `volume`, with no network.

    Without `secret` it trusts every connection, which is right for a
    throwaway volume.  With `secret` (the live unit's POSTGRES_PASSWORD podman
    secret) the server initialises the volume the way the live unit does, so
    a volume the migration keeps carries no trust rule (ticket #1114)."""
    auth = (["--secret", f"{secret},type=env,target=POSTGRES_PASSWORD"] if secret
            else ["-e", "POSTGRES_HOST_AUTH_METHOD=trust"])
    podman("run", "-d", "--name", scratch, "--network", "none",
           "--security-opt", "label=disable", *auth,
           "-e", f"POSTGRES_USER={spec['user']}",
           "-e", "POSTGRES_DB=postgres",
           "-v", f"{volume}:{mount}",
           "-v", f"{dumps}/{name}.dump:/dump/database.dump:ro",
           "-v", f"{dumps}/{name}.globals.restore.sql:/dump/globals.sql:ro",
           image)
    wait_ready(scratch, [f"{spec['bin']}pg_isready", "-U", spec["user"]])


def load_postgres(scratch, spec, timescale_db):
    """Restore the globals and the dump into the server; return the database.

    pg_restore --create makes the database under its own name.  TimescaleDB
    restores into `timescale_db` between timescaledb_pre_restore() and
    timescaledb_post_restore() instead."""
    exec_(scratch, *psql_args(spec, db="postgres"),
          "-f", "/dump/globals.sql", root=True)
    if not spec["timescale"]:
        exec_(scratch, "pg_restore", "-U", spec["user"], "--create",
              "--exit-on-error", "-d", "postgres", "/dump/database.dump",
              root=True)
        return spec["db"]
    exec_(scratch, "createdb", "-U", spec["user"], "-O", spec["owner"],
          timescale_db, root=True)
    for sql in ("CREATE EXTENSION IF NOT EXISTS timescaledb",
                "SELECT timescaledb_pre_restore()"):
        exec_(scratch, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
              "-U", spec["user"], "-d", timescale_db, "-c", sql, root=True)
    exec_(scratch, "pg_restore", "-U", spec["user"], "--exit-on-error",
          "-d", timescale_db, "/dump/database.dump", root=True)
    exec_(scratch, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
          "-U", spec["user"], "-d", timescale_db,
          "-c", "SELECT timescaledb_post_restore()", root=True)
    return timescale_db


def record_postgres(name, entry, actual, tables, image, expected_tables, proof):
    proof[name] = {"ok": actual == entry["proof"] and tables == expected_tables,
                   "expected": entry["proof"], "actual": actual,
                   "tables": tables, "expected_tables": expected_tables, "image": image}
    log(f"{name}: restored {actual} (expected {entry['proof']}), "
        f"{tables}/{expected_tables} tables")


def cleanup_container(container):
    result = subprocess.run(["podman", "rm", "-f", container],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 0 and subprocess.run(
            ["podman", "container", "exists", container],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        raise Failure(f"could not remove scratch container {container}")


def cleanup_volume(volume):
    result = subprocess.run(["podman", "volume", "rm", "-f", volume],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 0 and subprocess.run(
            ["podman", "volume", "exists", volume],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        raise Failure(f"could not remove scratch volume {volume}")


def restore_redis(name, spec, entry, current, proof):
    image = podman("inspect", spec["container"], "--format", "{{.Image}}", text=True).strip()
    scratch = f"fleet-832c-8.1-restore-{name}"
    podman("run", "-d", "--name", scratch, "--network", "none",
           "--security-opt", "label=disable",
           "--tmpfs", "/data:rw,size=256m",
           "-v", f"{current}/{name}.rdb:/dump.rdb:ro",
           image, "sh", "-c",
           'cp /dump.rdb /data/dump.rdb && exec redis-server --dir /data '
           '--dbfilename dump.rdb --appendonly no --save ""')
    try:
        wait_ready(scratch, ["redis-cli", "PING"])
        actual = int(exec_(scratch, "redis-cli", "DBSIZE", text=True).strip())
        low = min(entry["dbsize_before"], entry["dbsize_after"])
        high = max(entry["dbsize_before"], entry["dbsize_after"])
        expires = entry.get("expires", 0)
        missing = high - actual
        # A key with a TTL that has passed is dropped when the RDB loads; that
        # is honest recovery, not corruption.  Missing keys may not exceed the
        # number of volatile keys recorded with the snapshot.
        ok = 0 < actual <= high and missing <= expires
        proof[name] = {"ok": ok, "expected": [low, high], "expires": expires,
                       "missing": missing, "actual": actual, "image": image}
        log(f"{name}: restored dbsize {actual} (dump {low}..{high}, "
            f"{expires} volatile, {missing} missing)")
    finally:
        cleanup_container(scratch)


RESTORERS = {"postgres": lambda name, entry, current, results: restore_postgres(
                 name, {**PGSQL[name], "name": name}, entry, current, results),
             "sqlite": lambda name, entry, current, results: restore_sqlite(
                 name, SQLITE[name], entry, current, results),
             "redis": lambda name, entry, current, results: restore_redis(
                 name, REDIS[name], entry, current, results)}


def restore_test(root):
    """Restore every dump in current/ and write the receipt, pass or fail."""
    current = root / CURRENT
    lock = open(root / LOCK, "a+")
    fcntl.flock(lock, fcntl.LOCK_EX)
    started, clock = now(), time.monotonic()
    results, manifest, error = {}, {}, None
    try:
        try:
            manifest = json.loads((current / MANIFEST).read_text())
            if manifest.get("format") != FORMAT:
                raise Failure(f"unexpected manifest format {manifest.get('format')}")
            for name, entry in manifest["databases"].items():
                RESTORERS[entry["kind"]](name, entry, current, results)
        except (Failure, OSError, ValueError, KeyError,
                subprocess.TimeoutExpired) as exc:
            error = f"{type(exc).__name__}: {exc}"[:2000]
        expected = set(manifest.get("databases", {}))
        ok = (error is None and bool(results) and set(results) == expected
              and all(item["ok"] for item in results.values()))
        write_atomic(root / PROOF, json.dumps(
            {"format": PROOF_FORMAT, "started": started, "created": now(),
             "seconds": round(time.monotonic() - clock, 1),
             "manifest": manifest.get("created"),
             "source": "marble/db-backup.py restore-test", "ok": ok, "error": error,
             "databases": results}, indent=1, sort_keys=True).encode() + b"\n")
        os.chmod(root / PROOF, 0o644)
        log(f"restore-test: {'passed' if ok else 'FAILED'} for {len(results)}"
            f"/{len(expected)} databases" + (f": {error}" if error else ""))
        if error:
            print(f"db-backup: {error}", file=sys.stderr)
        return 0 if ok else 1
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


MIGRATIONS = "migrations"
REHEARSE = "marble-rehearse-{name}"
CUTOVER = "marble-cutover-{name}"
STOP_TIMEOUT = 120
LOCK_WAIT = 60
QUIET_SQL = ("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' "
             "AND pid <> pg_backend_pid()")
TERMINATE_SQL = ("SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                 "WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()")
WRITES_SQL = ("SELECT coalesce(sum(tup_inserted + tup_updated + tup_deleted), 0) "
              "FROM pg_stat_database")


def take_lock(lock, wait=LOCK_WAIT):
    """Take the backup lock within `wait` seconds.  A migration step has a
    budget; it fails rather than queue behind a long restore-test."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Failure(f"another backup or restore-test holds the lock after {wait}s") from None
            time.sleep(1)


def live_sql(spec, sql):
    return exec_(spec["container"], *psql_args(spec, db="postgres", sql=sql),
                 root=True, text=True).strip()


def quiesce(spec):
    """End every client session of the live server but ours, and return its
    write count.  The apps are stopped; a client they do not name (a pod
    member, a timer) is cut off here, and a write it makes during the copy is
    caught by still_quiet()."""
    live_sql(spec, TERMINATE_SQL)
    for _ in range(10):
        time.sleep(1)
        if int(live_sql(spec, QUIET_SQL)) == 0:
            return int(live_sql(spec, WRITES_SQL))
    raise Failure(f"{spec['name']}: a client still connects after its apps stopped; "
                  "a migration needs the database to itself")


def still_quiet(spec, writes):
    """Fail when a client connected or wrote while the copy ran: the copy
    would miss what it wrote."""
    clients, now_writes = int(live_sql(spec, QUIET_SQL)), int(live_sql(spec, WRITES_SQL))
    if clients or now_writes != writes:
        raise Failure(f"{spec['name']}: the database changed during the copy "
                      f"({clients} clients, {now_writes - writes} rows written); "
                      "the copy is not current")


def migration_spec(name):
    """The PostgreSQL spec a migration may move: not joshu, whose server is
    built into its own image and is restored by hand (ticket #1114)."""
    spec = PGSQL.get(name)
    if not spec or spec["manual"]:
        raise Failure(f"{name} is not a PostgreSQL database the migration lane moves")
    return {**spec, "name": name}


def server_version(container, spec):
    return int(exec_(container, *psql_args(spec, db="postgres",
                                           sql="SHOW server_version_num"),
                     root=True, text=True).strip())


def verify_backup(root, name):
    """Read this database's artifacts in current/ back against the manifest.

    The migration's backup stage runs `backup` first; this is its readback:
    every artifact the manifest lists for the database is hashed again."""
    migration_spec(name)
    current = root / CURRENT
    with open(root / LOCK, "a+") as lock:
        take_lock(lock)
        if (current / FAILED).exists():
            raise Failure(f"the last backup failed: {(current / FAILED).read_text()[:400]}")
        manifest = json.loads((current / MANIFEST).read_text())
        if manifest.get("format") != FORMAT:
            raise Failure(f"unexpected manifest format {manifest.get('format')}")
        entry = (manifest.get("databases") or {}).get(name)
        if not entry or entry.get("kind") != "postgres":
            raise Failure(f"the manifest has no PostgreSQL dump of {name}")
        wrong = sorted(f for f, digest in entry["artifacts"].items()
                       if manifest["artifacts"].get(f) != digest
                       or sha256(current / f) != digest)
        if wrong:
            raise Failure(f"{name}: artifacts do not read back: {', '.join(wrong)}")
    return {"ok": True, "database": name, "created": manifest["created"],
            "path": str(current), "server_version_num": entry["server_version_num"],
            "proof": entry["proof"], "artifacts": entry["artifacts"]}


def restore_check(name, spec, scratch, dumps, entry, db, mount):
    """Compare the restored rows and tables with the dump, and check that the
    server keeps its data under `mount`: a data directory elsewhere (a PGDATA
    the image sets) would leave the new volume empty."""
    actual, tables = pg_proof(scratch, spec, db, root=True)
    expected_tables = catalog_tables(json.loads((dumps / f"{name}.catalog.json").read_text()))
    data_directory = exec_(scratch, *psql_args(spec, db="postgres", sql="SHOW data_directory"),
                           root=True, text=True).strip()
    on_mount = (data_directory + "/").startswith(mount.rstrip("/") + "/")
    ok = actual == entry["proof"] and tables == expected_tables and on_mount
    return {"ok": ok, "expected": entry["proof"], "actual": actual, "tables": tables,
            "expected_tables": expected_tables, "data_directory": data_directory,
            "on_mount": on_mount, "server_version_num": server_version(scratch, spec)}


def rehearse(root, name, image, mount, secret):
    """Restore current/'s dump of `name` with the new image into a scratch
    volume, with no network and the live unit's mount and secret, and compare
    its rows and tables with the dump.  The scratch volume is removed."""
    spec = migration_spec(name)
    current = root / CURRENT
    scratch = volume = REHEARSE.format(name=name)
    podman("pull", "-q", image, text=True, timeout=900)
    cleanup_container(scratch)
    cleanup_volume(volume)
    with open(root / LOCK, "a+") as lock:
        take_lock(lock)
        entry = json.loads((current / MANIFEST).read_text())["databases"][name]
        podman("volume", "create", volume, text=True)
        try:
            start_postgres(name, spec, scratch, volume, mount, current, image, secret)
            db = load_postgres(scratch, spec, spec["db"])
            result = restore_check(name, spec, scratch, current, entry, db, mount)
        finally:
            cleanup_container(scratch)
            cleanup_volume(volume)
    log(f"rehearse {name} on {image}: {'passed' if result['ok'] else 'FAILED'}")
    return {**result, "database": name, "image": image, "network": "none",
            "from": entry["server_version_num"]}


def cutover(root, name, image, mount, secret, volume):
    """Copy `name` into the new volume the migration's commit names.

    The caller has stopped the database's apps.  This takes a fresh dump of
    the running database into migrations/, restores it with the new image into
    `volume`, compares rows and tables, and stops the server cleanly.  It
    first ends every other client session, and fails when anything connects
    or writes before the copy is done (quiesce, still_quiet).  The
    live volume is never written: it stays as the rollback.  On any failure
    the new volume is removed again."""
    spec = migration_spec(name)
    if subprocess.run(["podman", "volume", "exists", volume]).returncode == 0:
        raise Failure(f"volume {volume} exists already; a migration starts on a new volume")
    scratch = CUTOVER.format(name=name)
    cleanup_container(scratch)
    with open(root / LOCK, "a+") as lock:
        take_lock(lock)
        writes = quiesce(spec)
        stage = root / MIGRATIONS / f"{name}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
        stage.mkdir(mode=0o700, parents=True)
        write_atomic(stage / "catalog.sql", CATALOG_SQL.encode())
        entry = dump_postgres(name, spec, stage)
        podman("volume", "create", volume, text=True)
        try:
            start_postgres(name, spec, scratch, volume, mount, stage, image, secret)
            db = load_postgres(scratch, spec, spec["db"])
            result = restore_check(name, spec, scratch, stage, entry, db, mount)
            if not result["ok"]:
                raise Failure(f"{name}: the copy does not match its dump: "
                              f"{result['actual']} of {result['expected']}, "
                              f"{result['tables']}/{result['expected_tables']} tables, "
                              f"data in {result['data_directory']} (mount {mount})")
            still_quiet(spec, writes)
            podman("stop", "-t", str(STOP_TIMEOUT), scratch, text=True,
                   timeout=STOP_TIMEOUT + 30)
        except BaseException:
            cleanup_container(scratch)
            cleanup_volume(volume)
            raise
        cleanup_container(scratch)
    log(f"cutover {name}: {volume} holds {result['actual']} on {image}")
    return {**result, "database": name, "image": image, "volume": volume,
            "dump": str(stage), "from": entry["server_version_num"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("backup", "restore-test", "verify",
                                           "rehearse", "cutover"))
    parser.add_argument("--root", type=Path,
                        help=f"volume root (default: podman volume {VOLUME})")
    parser.add_argument("--name", help="verify/rehearse/cutover: the database")
    parser.add_argument("--image", help="rehearse/cutover: the new image")
    parser.add_argument("--mount", help="rehearse/cutover: the live unit's data mount")
    parser.add_argument("--secret", help="rehearse/cutover: the live POSTGRES_PASSWORD secret")
    parser.add_argument("--volume", help="cutover: the new data volume")
    args = parser.parse_args(argv)
    needs = {"verify": ("name",), "rehearse": ("name", "image", "mount", "secret"),
             "cutover": ("name", "image", "mount", "secret", "volume")}
    missing = [f"--{key}" for key in needs.get(args.action, ()) if not getattr(args, key)]
    if missing:
        parser.error(f"{args.action} needs {' '.join(missing)}")
    if args.action in ("rehearse", "cutover"):
        # The migration step's timeout ends this with SIGTERM: raise, so the
        # cleanup in cutover() and rehearse() removes the scratch server and
        # the new volume.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if args.name:
        # The city names a database by its container (readeck-db); the specs
        # are keyed by the database's own name (readeck).
        args.name = next((name for name, spec in PGSQL.items()
                          if spec["container"] == args.name), args.name)
    try:
        root = volume_root(args.root)
        if args.action == "backup":
            backup(root)
            return 0
        if args.action == "restore-test":
            return restore_test(root)
        if args.action == "verify":
            result = verify_backup(root, args.name)
        elif args.action == "rehearse":
            result = rehearse(root, args.name, args.image, args.mount, args.secret)
        else:
            result = cutover(root, args.name, args.image, args.mount, args.secret,
                             args.volume)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["ok"] else 1
    except (Failure, OSError, ValueError, KeyError) as exc:
        print(f"db-backup: {exc}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as exc:
        print(f"db-backup: timed out: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
