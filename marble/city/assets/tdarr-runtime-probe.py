#!/usr/bin/env python3
"""Read-only Tdarr runtime probe. Output contains health evidence only.

The city sends this script to its host over the existing SSH connection. The
host checks the actual node and asks Mother to inspect the server as its service
identity. No credentials, paths of library items or log lines are returned.
"""
import hashlib
import json
import os
import subprocess
import sys
import time

# Qualified production pairs. Keep the prior pair for the guarded rollout
# and rollback window. A mixture of generations is never approved.
PREVIOUS = ('b16dba4099cb024fd2a51708e5afdf1e913465cbc9cfed54f28fa97b9bdf14b8',
            'dd32263413aba2b076647126686c98213b56eefaf0bdbc15c6e882b472e0afc6')
APPROVED = ('9af09e434270e15e0f48eb9545b5ac6ad5cf4455bee3cafd29b541daeae28454',
            '5f6d1d7f0b500206f49e02f145175c306f77538eb977e53191e23f7a9d7df838')


def approved_policy(rows):
    return len(rows) == 2 and all(len(row) == 4 and len(set(row)) == 1 for row in rows) \
        and tuple(row[0] for row in rows) in (APPROVED, PREVIOUS)


def plugin_hashes_match(rows):
    if len(rows) != 5 or any(len(row) != 4 for row in rows) or not approved_policy(rows[2:4]):
        return False
    for index, row in enumerate(rows):
        if index not in (2, 3) and len(set(row)) != 1:
            return False
    return True

REPORT = r"""
import json, re
from datetime import datetime
from pathlib import Path

def report_status(root, job):
    # Attribute a report to the exact footprint, file, job and source.
    if not job:
        return 'no-job'
    details = job.get('job') or {}
    footprint, file_id, job_id = (details.get('footprintId'), details.get('fileId'),
                                   details.get('jobId'))
    if not all(isinstance(s, str) and s and Path(s).name == s and s not in ('.', '..')
               for s in (footprint, file_id, job_id)) or job_id != job.get('_id'):
        return 'mismatch'
    if not isinstance(job.get('end'), (int, float)) or not job['end']:
        return 'pending'
    directory = Path(root) / footprint
    path = directory / file_id
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        return 'missing'
    try:
        before = path.stat()
        if before.st_size > 16_000_000:
            return 'malformed'
        source_match, end_ms = False, None
        failed = 'error' in str(job.get('status') or '').lower()
        with path.open('rb') as stream:
            for line in stream:
                if job_id.encode() not in line:
                    continue
                if b'fileVersionLogJSONString:' in line or b'fileVersionOriginalLogJSONString:' in line:
                    try:
                        source = json.loads(line.split(b'LogJSONString:', 1)[1])['sourceFile']
                        source_match |= source.get('file') == job.get('file')
                    except (ValueError, KeyError, TypeError):
                        pass
                # A job the server finished ends with "Item processing end". A
                # transcode error never reaches the server's staging, so its
                # report ends with the worker's "Worker processing end" (every
                # error on 2026-12-25 then read as "job report unconfirmed").
                if b'Item processing end' in line or (failed and b'Worker processing end' in line):
                    stamp = re.search(rb'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z', line)
                    if stamp:
                        end_ms = datetime.fromisoformat(
                            stamp.group().decode().replace('Z', '+00:00')).timestamp() * 1000
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            return 'changing'
        # Tdarr's report timestamps can use local time with a Z suffix.
        # The filesystem timestamp is the independent freshness check.
        if not source_match or end_ms is None or after.st_mtime * 1000 < job['end'] - 120000:
            return 'mismatch'
        return 'late' if after.st_mtime * 1000 > job['end'] + 120000 else 'matched'
    except (OSError, ValueError, OverflowError):
        return 'malformed'
"""

NAS = REPORT + r"""
import hashlib, json, os, re, sqlite3, time, zipfile
from datetime import datetime
from pathlib import Path
root = Path('/volume1/homes/taohansen/docker/tdarr')
server = root / 'server/Tdarr'
names = ('Local/Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay.js',
         'Local/Tdarr_Plugin_local_Verify_Output.js',
         'Local/Tdarr_Plugin_local_Policy_Production.js',
         'Local/Tdarr_Plugin_local_Policy_Production_Verify.js', 'package.json')
digest = lambda b: hashlib.sha256(b).hexdigest()
with zipfile.ZipFile(server / 'nodePlugins.Zip') as archive:
    hashes = []
    for name in names:
        if archive.namelist().count(name) != 1: raise RuntimeError('archive member')
        ref = root / ('plugin-root' if name == 'package.json' else 'plugins') / name
        hashes.append([digest(ref.read_bytes()), digest((server / 'Plugins' / name).read_bytes()),
                       digest(archive.read(name))])
access = '''
set -eu
[ "$(id -u)" = "$(awk '/^Uid:/{print $2}' /proc/$(pgrep -xo Tdarr_Server)/status)" ]
for p in /app/configs /app/logs /app/logs/Tdarr_Server_Log.txt /app/server /app/server/Tdarr /app/server/Tdarr/DB2/JobReports /app/server/Tdarr/DB2/SQL /app/server/Tdarr/DB2/SQL/database.db /app/server/Tdarr/nodePlugins.Zip /media/tdarr-cache; do test -w "$p"; done
for p in /app/server/Tdarr/DB2/SQL/database.db-wal /app/server/Tdarr/DB2/SQL/database.db-shm; do
  if test -e "$p"; then test -w "$p"; fi
done
'''
import subprocess
uid = subprocess.run(['sudo','-n','/usr/local/bin/docker','exec','-u','abc','tdarr','sh','-ec',access],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12).returncode == 0
db = sqlite3.connect('file:' + str(server / 'DB2/SQL/database.db') + '?mode=ro', uri=True, timeout=5)
db.execute('pragma query_only=on')
db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
deadline = time.monotonic() + 10
row = db.execute("select json_data from jobsjsondb where json_extract(json_data,'$.end') is not null and json_extract(json_data,'$.job.type')='transcode' order by cast(json_extract(json_data,'$.end') as integer) desc limit 1").fetchone()
db.close()
job = json.loads(row[0]) if row else None
report = report_status(server / 'DB2/JobReports', job)
print(json.dumps({'hashes': hashes,
    'uid_access': uid,
    'archive_age': int(time.time() - (server / 'nodePlugins.Zip').stat().st_mtime),
    'free': os.statvfs('/volume1/video').f_bavail * os.statvfs('/volume1/video').f_frsize,
    'job_end': job.get('end') if job else None, 'report_status': report,
    'report_match': report in ('matched', 'late')}))
"""


def command(args, data=None, timeout=25):
    return subprocess.run(args, input=data, capture_output=True, check=True, timeout=timeout).stdout


def host_probe():
    data = json.loads(command(['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                               'mother', 'python3 -B -'], NAS.encode(), 25))
    names = ('Local/Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay.js',
             'Local/Tdarr_Plugin_local_Verify_Output.js',
             'Local/Tdarr_Plugin_local_Policy_Production.js',
             'Local/Tdarr_Plugin_local_Policy_Production_Verify.js', 'package.json')
    root = '/app/Tdarr_Node/assets/app/plugins/'
    for name, hashes in zip(names, data['hashes']):
        hashes.append(hashlib.sha256(command(['podman', 'exec', 'tdarr-node', 'cat', root + name])).hexdigest())
    dep = json.loads(command(['podman', 'exec', 'tdarr-node', 'cat',
                              root + 'node_modules/import-fresh/package.json']))['version']
    hashes = data.pop('hashes')
    data['policy_approved'] = len(hashes) == len(names) and approved_policy(hashes[2:4])
    data['hashes_match'] = plugin_hashes_match(hashes)
    data['dependency_ok'] = dep == '3.3.1'
    return data


if __name__ == '__main__':
    if sys.argv[1:] != ['--host']:
        raise SystemExit('host mode required')
    try:
        print(json.dumps(host_probe(), sort_keys=True))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise SystemExit('runtime probe incomplete') from None
