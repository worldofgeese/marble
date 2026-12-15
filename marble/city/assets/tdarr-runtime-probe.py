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

NAS = r"""
import hashlib, json, os, re, sqlite3, time, zipfile
from datetime import datetime
from pathlib import Path
root = Path('/volume1/homes/taohansen/docker/tdarr')
server = root / 'server/Tdarr'
names = ('Local/Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay.js',
         'Local/Tdarr_Plugin_local_Verify_Output.js', 'package.json')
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
# Report files are indexed by generated names. Compare the latest job's file
# with recent reports, and keep an unconfirmed result when the bounded scan
# cannot establish a match.
report = False
if job:
    dirs = sorted((p for p in (server / 'DB2/JobReports').iterdir() if p.is_dir()),
                  key=lambda p:p.stat().st_mtime, reverse=True)[:100]
    for directory in dirs:
        for file in directory.iterdir():
            if not file.is_file() or file.stat().st_size > 16000000: continue
            source_match, time_match = False, False
            with file.open('rb') as stream:
                for line in stream:
                    if b'Item processing end' in line:
                        stamp = re.search(rb'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z', line)
                        if stamp:
                            t = datetime.fromisoformat(stamp.group().decode().replace('Z', '+00:00'))
                            time_match = abs(t.timestamp() * 1000 - job['end']) <= 120000
                    if b'fileVersionLogJSONString:' not in line and b'fileVersionOriginalLogJSONString:' not in line: continue
                    try:
                        source = json.loads(line.split(b'LogJSONString:', 1)[1])['sourceFile']
                        if source.get('file') == job.get('file'): source_match = True
                    except (ValueError, KeyError, TypeError): pass
            if source_match and time_match and file.stat().st_mtime * 1000 >= job['end']: report = True
            if report: break
        if report: break
print(json.dumps({'hashes': hashes, 'uid_access': uid,
    'archive_age': int(time.time() - (server / 'nodePlugins.Zip').stat().st_mtime),
    'free': os.statvfs('/volume1/video').f_bavail * os.statvfs('/volume1/video').f_frsize,
    'job_end': job.get('end') if job else None, 'report_match': report}))
"""


def command(args, data=None, timeout=25):
    return subprocess.run(args, input=data, capture_output=True, check=True, timeout=timeout).stdout


def host_probe():
    data = json.loads(command(['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                               'mother', 'python3 -B -'], NAS.encode(), 25))
    names = ('Local/Tdarr_Plugin_local_H264_QSV_AAC_DirectPlay.js',
             'Local/Tdarr_Plugin_local_Verify_Output.js', 'package.json')
    root = '/app/Tdarr_Node/assets/app/plugins/'
    for name, hashes in zip(names, data['hashes']):
        hashes.append(hashlib.sha256(command(['podman', 'exec', 'tdarr-node', 'cat', root + name])).hexdigest())
    dep = json.loads(command(['podman', 'exec', 'tdarr-node', 'cat',
                              root + 'node_modules/import-fresh/package.json']))['version']
    data['hashes_match'] = len(data['hashes']) == 3 and all(len(h) == 4 and len(set(h)) == 1 for h in data.pop('hashes'))
    data['dependency_ok'] = dep == '3.3.1'
    return data


if __name__ == '__main__':
    if sys.argv[1:] != ['--host']:
        raise SystemExit('host mode required')
    try:
        print(json.dumps(host_probe(), sort_keys=True))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise SystemExit('runtime probe incomplete') from None
