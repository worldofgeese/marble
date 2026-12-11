#!/usr/bin/env python3
"""Find a health check that works in each named container (bead home-manager-832c.20).

fleet-map.py sends this file to `ssh <host> python3 - <engine> <seconds> <container>...`
for the running containers that have no health check. It runs on the host, mother's
DSM included, so it uses only the standard library of Python 3.8.

It prints one JSON object keyed by container name. Each value holds:
- programs: which of PROGRAMS the container's shell finds,
- ports: the TCP ports the container's own processes listen on, from
  /proc/<pid>/net/tcp and tcp6 and the sockets its processes hold. A port in the
  host's ephemeral range is left out: it changes when the container restarts.
- probe: a command that ran in the container and exited 0, or null,
- note: why probe is null.

A probe only connects to a listening port. That is the least a health check can
ask. A plan can make the check stricter, and must then run the stricter command.
The probe ran as an argument list, the form a Quadlet HealthCmd= takes, so it
needs no shell in the image.
"""
import json
import re
import shlex
import subprocess
import sys
import time

PROGRAMS = ("python3", "python", "bash", "nc", "curl", "wget", "node")
EXEC_SECONDS = 5  # one podman or docker exec
TRIES = 3  # probe commands tried in one container
DOCKER_DNS = "0B00007F"  # 127.0.0.11: the resolver Docker runs in each container
FIND = ("for p in %s; do command -v \"$p\"; done; echo '--- sockets'; "
        "ls -l /proc/[0-9]*/fd/ 2>/dev/null; true") % " ".join(PROGRAMS)
SOCKET = re.compile(r"socket:\[(\d+)\]")


def ephemeral_range(path="/proc/sys/net/ipv4/ip_local_port_range"):
    """The host's ephemeral port range; the kernel default when it can't be read."""
    try:
        with open(path) as table:
            low, high = table.read().split()[:2]
        return int(low), int(high)
    except (OSError, ValueError):
        return 32768, 60999


def run(argv, seconds):
    """(exit status, stdout) of argv; 124 when it ran out of time or could not start."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=seconds)
        return done.returncode, done.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 124, ""


def read_tables(pid):
    """The text of /proc/<pid>/net/tcp and tcp6, each that the host lets us read."""
    texts = []
    for name in ("tcp", "tcp6"):
        try:
            with open("/proc/%s/net/%s" % (pid, name)) as table:
                texts.append(table.read())
        except OSError:
            pass
    return texts


def listening(tables, inodes=None):
    """(address, port) for each TCP socket in LISTEN state in the tables' text,
    only those whose inode is in inodes when inodes is given.

    A wildcard socket answers on 127.0.0.1, and so does a loopback one. A socket
    bound to the container's own address is left out, because that address can
    change on a restart; so is one bound to one IPv6 address, and Docker's resolver.
    Wildcard sockets come first: they are the ones the service offers others."""
    found = set()
    for text in tables:
        for line in text.splitlines()[1:]:
            fields = line.split()
            if len(fields) < 4 or fields[3] != "0A":
                continue
            address, _, port = fields[1].rpartition(":")
            if address == DOCKER_DNS or (inodes is not None and (len(fields) < 10 or fields[9] not in inodes)):
                continue
            if len(address) == 8:  # IPv4, stored little-endian
                octets = [int(address[i:i + 2], 16) for i in (6, 4, 2, 0)]
                if octets == [0, 0, 0, 0]:
                    host, wildcard = "127.0.0.1", True
                elif octets[0] == 127:
                    host, wildcard = ".".join(map(str, octets)), False
                else:
                    continue
            elif address == "0" * 32:
                host, wildcard = "127.0.0.1", True
            else:
                continue
            found.add((not wildcard, int(port, 16), host))
    return [(host, port) for _, port, host in sorted(found)]


def commands(programs, host, port):
    """Commands that pass when something accepts a TCP connection, most dependable first."""
    target = '("%s", %d)' % (host, port)
    url = "http://%s:%d/" % (host, port)
    table = {
        "python3": "python3 -c 'import socket; socket.create_connection(%s, 3).close()'" % target,
        "python": "python -c 'import socket; socket.create_connection(%s, 3).close()'" % target,
        "bash": "bash -c '</dev/tcp/%s/%d'" % (host, port),
        "nc": "nc -z -w 3 %s %d" % (host, port),
        "curl": "curl -so /dev/null --max-time 3 %s" % url,
        "wget": "wget -q -O /dev/null -T 3 %s" % url,
        "node": ("node -e 'require(\"net\").connect(%d, \"%s\")"
                 ".on(\"connect\", () => process.exit(0)).on(\"error\", () => process.exit(1))'"
                 % (port, host)),
    }
    return [table[name] for name in PROGRAMS if name in programs]


def probe(engine, name, pid, shared=False, run=run, read=read_tables, ephemeral=(32768, 60999)):
    """What one container offers a health check. shared: the container shares its
    network namespace (a pod, another container's network, the host's)."""
    result = {"programs": [], "ports": [], "probe": None, "note": ""}
    status, out = run([engine, "exec", name, "sh", "-c", FIND], EXEC_SECONDS)
    if status != 0:
        result["note"] = "no shell in the container" if status in (126, 127) else \
            "%s exec failed with status %d" % (engine, status)
        return result
    paths, _, fds = out.partition("--- sockets")
    found = {line.strip().rsplit("/", 1)[-1] for line in paths.splitlines()}
    result["programs"] = [program for program in PROGRAMS if program in found]
    # A shared network namespace lists every member's sockets, so keep the ones
    # this container's processes hold. Its own namespace holds only its sockets,
    # and the inodes are not needed: a root shell in the container may not see the
    # fds of an app that runs as another user.
    inodes = set(SOCKET.findall(fds)) if shared else None
    low, high = ephemeral
    tables = read(pid)
    sockets = [(host, port) for host, port in listening(tables, inodes) if not low <= port <= high]
    result["ports"] = sorted({port for _, port in sockets})
    if not sockets:
        result["note"] = "no listening TCP port that stays the same across restarts"
        return result
    if not result["programs"]:
        result["note"] = "none of %s in the image" % ", ".join(PROGRAMS)
        return result
    tried = [command for host, port in sockets[:2] for command in commands(result["programs"], host, port)]
    for command in tried[:TRIES]:
        status, _ = run([engine, "exec", name] + shlex.split(command), EXEC_SECONDS)
        if status == 0:
            result["probe"] = command
            return result
    result["note"] = "%d probe commands failed" % len(tried[:TRIES])
    return result


def probe_all(engine, names, seconds, run=run, read=read_tables, ephemeral=None):
    """probe() for each container until the time runs out."""
    stop = time.monotonic() + seconds
    ephemeral = ephemeral or ephemeral_range()
    fmt = "{{.Name}} {{.State.Pid}} {{.HostConfig.NetworkMode}}" + (" {{.Pod}}" if engine == "podman" else "")
    status, out = run([engine, "inspect", "--format", fmt] + list(names), EXEC_SECONDS * 2)
    pids, shared = {}, set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            name = parts[0].lstrip("/")
            pids[name] = parts[1]
            if parts[2] == "host" or parts[2].startswith("container:") or len(parts) > 3:
                shared.add(name)
    results = {}
    for name in names:
        if time.monotonic() > stop:
            results[name] = {"programs": [], "ports": [], "probe": None, "note": "not probed: out of time"}
        elif pids.get(name, "0") == "0":
            results[name] = {"programs": [], "ports": [], "probe": None, "note": "not running"}
        else:
            results[name] = probe(engine, name, pids[name], name in shared, run=run, read=read,
                                  ephemeral=ephemeral)
    return results


def main(argv):
    engine, seconds, names = argv[1], float(argv[2]), argv[3:]
    print(json.dumps(probe_all(engine, names, seconds), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
