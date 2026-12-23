"""mother's part of the survey step (beads home-manager-832c.12.3, .12.26; ADR-0007).

mother is the Synology DSM NAS. Marble reaches it via `ssh mother`
(marble/ssh_config) as `taohansen` (passwordless sudo, group `docker`) through
the logging shim `marble/city/assets/host-shell.sh`, which records every
request and runs it unchanged with no command filter (ADR-0007).

collect() runs the survey commands and returns what it learned plus the reach
record: each command and its exit status. Containers are listed with
`docker ps -a --format json` and compose projects with
`docker compose ls --format json` (DSM has no podman; the shim adds
ContainerManager's bin directory to PATH, bead home-manager-832c.12.16); a
container that is not running or reports unhealthy is a finding. Unit journals
are read with `journalctl -u` (the shim runs bare `journalctl` via `sudo -n`,
bead home-manager-832c.12.17). If journalctl prints "No journal files were
found", it is recorded as unreadable, not as a quiet log.
After the journals, the last LOG_LINES lines of
each listed container (`docker logs --tail`) and of /var/log/messages (`tail -n`,
through `sudo -n` in the shim) are read for the survey's log patterns (bead
home-manager-832c.12.16.1), under the pattern keys mother/<container> and
mother/messages; a container whose name is also a unit name gets
mother/docker-<name> so the two never share a pattern id. Those reads come last
in the plan, so on a slow day the time budget skips them, not the health numbers.

findings() turns the health numbers into stable sentences, which the survey
handles like log patterns: one Forgejo issue each, closed when they go away.
lines() renders the Report's mother section from survey/mother.json.
"""
import json
import re
import time

from _common import PEER
from marble_core.ports.shell import TIMED_OUT, UNREACHABLE

HOST = "mother"
UNITS = ("pkg-ContainerManager-dockerd", "sshd", "nginx", "synoscgi")
JOURNAL_LINES = 200
CALL_TIMEOUT = 15
BUDGET = 45  # seconds for all of mother, inside run-step's 270 s; the rest are skipped
REFUSED = 96
NO_JOURNAL = "No journal files were found"
PROOF = ("on mother, `sudo journalctl -t marble-ro --no-pager` "
         "and ~taohansen/marble-remote.log")
CONTAINERS_GAP = "not surveyed"
CONTAINERS = "docker ps -a --format json"
COMPOSE = "docker compose ls --format json"
LOG_LINES = 200
MESSAGES = "/var/log/messages"
# The wrapper's name_ok: a container name it would refuse is not asked for.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")

# Thresholds for findings. A finding's text has no numbers, so it keeps its
# pattern id (and its issue) while the condition lasts.
LOAD_PER_CPU = 2.0
MEM_AVAILABLE_MIN = 0.10
DISK_USED_MAX = 90
MOUNTS = ("/", "/volume1")


def ssh(command, timeout=CALL_TIMEOUT, peer=None):
    """One request through mother's forced command, under timeout(1) on mother
    (_common.PEER). (exit status, stdout, stderr); the status is None when the
    request ran out of time or ssh could not start.

    The shim runs a command whose first word is journalctl or tail as
    `sudo -n <command>`. Under timeout(1) the first word is timeout, so that
    sudo is written here."""
    remote = f"sudo -n {command}" if command.split()[:1] in (["journalctl"], ["tail"]) else command
    res = (peer or PEER).run(HOST, remote, timeout=timeout, text=False)
    if res.kind == TIMED_OUT:
        return None, "", f"timed out after {timeout}s"
    if res.kind == UNREACHABLE and res.rc != 255:  # ssh did not start
        return None, "", res.stderr.decode(errors="replace")
    return res.rc, res.stdout.decode(errors="replace"), res.stderr.decode(errors="replace")


def parse_version(text):
    kv = dict(re.findall(r'^(\w+)="([^"]*)"', text, re.M))
    if not kv.get("productversion"):
        return None
    version = f"{kv.get('os_name') or 'DSM'} {kv['productversion']}-{kv.get('buildnumber', '?')}"
    fix = kv.get("smallfixnumber")
    return f"{version} Update {fix}" if fix and fix != "0" else version


def parse_meminfo(text):
    kb = {k: int(v) for k, v in re.findall(r"^(\w+):\s+(\d+) kB", text, re.M)}
    keys = ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")
    return {k: kb[k] for k in keys if k in kb} or None


def parse_df(text):
    rows = [line.split() for line in text.strip().splitlines()[1:]]
    row = next((r for r in rows if len(r) >= 6), None)
    if row is None:
        return None
    try:
        return {"mount": row[5], "size_kb": int(row[1]), "used_kb": int(row[2]),
                "avail_kb": int(row[3]), "used_pct": int(row[4].rstrip("%"))}
    except ValueError:
        return None


def parse_containers(text):
    """`docker ps -a --format json`: one JSON object per line. None if unparsable."""
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return None
        if not isinstance(row, dict) or not row.get("Names"):
            return None
        out.append({"name": row["Names"], "state": row.get("State", ""),
                    "status": row.get("Status", "")})
    return sorted(out, key=lambda c: c["name"])


def parse_compose(text):
    """`docker compose ls --format json`: JSON array of projects. None if unparsable."""
    text = text.strip()
    if not text:
        return []
    try:
        rows = json.loads(text)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("Name"):
            return None
        out.append({"name": row["Name"], "status": row.get("Status", ""),
                    "config_files": row.get("ConfigFiles", "")})
    return sorted(out, key=lambda p: p["name"])


def collect(run=ssh, clock=time.monotonic):
    """Survey mother through the logging shim. Stops at the first connection failure
    (exit 255 or no exit status): a host that refuses the key is not asked again."""
    start = clock()
    data = {"host": HOST, "reached": False, "commands": [], "units": {}, "journal": {},
            "logs": {}, "disks": {}, "containers": CONTAINERS_GAP}
    journals = {}
    plan = [("version", "cat /etc/VERSION"), ("uptime", "cat /proc/uptime"),
            ("loadavg", "cat /proc/loadavg"), ("cpuinfo", "cat /proc/cpuinfo"),
            ("meminfo", "cat /proc/meminfo")]
    plan += [("df", f"df -P -k {m}") for m in MOUNTS]
    plan += [("unit", f"systemctl is-active {u}") for u in UNITS]
    plan += [("containers", CONTAINERS), ("compose", COMPOSE)]
    plan += [("journal", f"journalctl -u {u} -n {JOURNAL_LINES} --no-pager") for u in UNITS]
    plan += [("log", f"tail -n {LOG_LINES} {MESSAGES}", "messages")]
    plan = [step if len(step) == 3 else (*step, None) for step in plan]
    index = 0
    while index < len(plan):
        kind, command, key = plan[index]
        index += 1
        if clock() - start > BUDGET:
            data["commands"].append({"command": command, "exit": None, "skipped": "budget"})
            if kind == "log":
                data["logs"][key] = "skipped"
            continue
        rc, out, err = run(command)
        record = {"command": command, "exit": rc}
        if rc == REFUSED:
            record["refused"] = err.strip()[-200:]
        data["commands"].append(record)
        if rc is None or rc == 255:
            data["error"] = f"ssh {HOST} {command}: " + (
                f"exit {rc}" if rc is not None else "no exit status") + (
                f": {err.strip()[-200:]}" if err.strip() else "")
            break
        data["reached"] = True
        arg = command.split()[-1] if kind in ("df", "unit") else None
        if kind == "version" and rc == 0:
            data["version"] = parse_version(out)
        elif kind == "uptime" and rc == 0 and out.split():
            data["uptime_s"] = float(out.split()[0])
        elif kind == "loadavg" and rc == 0 and len(out.split()) >= 3:
            data["load"] = [float(x) for x in out.split()[:3]]
        elif kind == "cpuinfo" and rc == 0:
            data["cpus"] = len(re.findall(r"^processor\s*:", out, re.M)) or None
        elif kind == "meminfo" and rc == 0:
            data["memory"] = parse_meminfo(out)
        elif kind == "df" and rc == 0:
            disk = parse_df(out)
            if disk:
                data["disks"][arg] = disk
        elif kind == "unit":
            data["units"][arg] = out.strip() or f"exit {rc}"
        elif kind == "containers":
            parsed = parse_containers(out) if rc == 0 else None
            data["containers"] = parsed if parsed is not None else \
                f"{CONTAINERS_GAP} (`{CONTAINERS}` exit {rc})"
            plan += [("log", f"docker logs --tail {LOG_LINES} {c['name']}", log_key(c["name"]))
                     for c in parsed or () if NAME.fullmatch(c["name"])]
        elif kind == "compose":
            parsed = parse_compose(out) if rc == 0 else None
            if parsed is not None:
                data["compose"] = parsed
        elif kind == "log":
            if rc != 0:
                data["logs"][key] = f"exit {rc}"
            else:  # docker logs gives a container's stderr on stderr
                data["logs"][key] = "read"
                # Two lab runs at once share a key: keep both logs.
                journals[key] = journals.get(key, "") + (out + err if key != "messages" else out)
        elif kind == "journal":
            unit = command.split()[2]
            if rc != 0:
                data["journal"][unit] = f"exit {rc}"
            elif NO_JOURNAL in out + err:  # journalctl says so on stderr
                data["journal"][unit] = "unreadable"
            else:
                data["journal"][unit] = "read"
                journals[unit] = out
    for kind, command, key in plan[max(index - 1, 0):]:  # after a connection failure
        if kind == "log":
            data["logs"].setdefault(key, "not read")
        elif kind == "journal":
            data["journal"].setdefault(command.split()[2], "not read")
    data["refused"] = sum(1 for c in data["commands"] if "refused" in c)
    return data, journals


# A download-lab run names its containers after the run id
# (download-lab-042e1257bf8948ca931437a4bb560370-nzb), so every lab run opened new
# issues for the same lines (#1190 to #1193, E11 of the log-pattern triage).
LAB_RUN = re.compile(r"^download-lab-[0-9a-f]{32}-")


def log_key(name):
    """The journals/pattern key of a container's log: its name, unless a unit has
    it, with a lab run's id as <run>."""
    if name in UNITS or name == "messages":
        return f"docker-{name}"
    return LAB_RUN.sub("download-lab-<run>-", name)


def findings(data):
    """Health conditions worth an issue, as stable sentences."""
    if not data.get("reached"):
        return []
    found = []
    for unit, state in data.get("units", {}).items():
        if state != "active":
            found.append(f"unit {unit} is not active")
    load, cpus = data.get("load"), data.get("cpus")
    if load and cpus and load[2] / cpus > LOAD_PER_CPU:
        found.append(f"15-minute load average above {LOAD_PER_CPU:g} per CPU")
    mem = data.get("memory") or {}
    if mem.get("MemTotal") and "MemAvailable" in mem \
            and mem["MemAvailable"] / mem["MemTotal"] < MEM_AVAILABLE_MIN:
        found.append(f"available memory below {MEM_AVAILABLE_MIN:.0%}")
    containers = data.get("containers")
    for c in containers if isinstance(containers, list) else ():
        if c["state"] != "running":
            found.append(f"container {c['name']} is not running")
        elif "(unhealthy)" in c["status"]:
            found.append(f"container {c['name']} is unhealthy")
    for mount, disk in data.get("disks", {}).items():
        if disk["used_pct"] >= DISK_USED_MAX:
            found.append(f"filesystem {mount} at or above {DISK_USED_MAX}% used")
    return found


def size(kb):
    for unit, scale in (("TiB", 1 << 30), ("GiB", 1 << 20), ("MiB", 1 << 10)):
        if kb >= scale:
            return f"{kb / scale:.1f} {unit}"
    return f"{kb} KiB"


def reach_line(data):
    commands = data.get("commands", [])
    ran = [c for c in commands if "skipped" not in c]
    ok = sum(1 for c in ran if c.get("exit") == 0)
    skipped = len(commands) - len(ran)
    line = (f"- Reach: {len(ran)} commands through marble-host-shell.sh, {ok} exited 0, "
            f"{data.get('refused', 0)} refused")
    if skipped:
        line += f", {skipped} skipped (time budget)"
    return line + f"; proof {PROOF}."


def containers_line(containers):
    if not isinstance(containers, list):
        return containers or CONTAINERS_GAP
    if not containers:
        return "none"
    running = [c for c in containers if c["state"] == "running"]
    line = f"{len(running)} of {len(containers)} running"
    healthy = sum(1 for c in running if "(healthy)" in c["status"])
    if healthy:
        line += f" ({healthy} healthy)"
    other = [f"{c['name']} {c['status'] or c['state']}" for c in containers
             if c["state"] != "running" or "(unhealthy)" in c["status"]]
    return line + (f"; {'; '.join(other)}" if other else "")


def lines(data, issue_url=None):
    """The Report's mother section, from survey/mother.json (None: not surveyed)."""
    if not isinstance(data, dict):
        return ["mother: not surveyed this pass."]
    if not data.get("reached"):
        return [f"mother: not reached, so nothing was surveyed there ({data.get('error') or 'no command ran'}).",
                reach_line(data)]
    head = "mother"
    if data.get("version"):
        head += f" ({data['version']})"
    out = [head + ":"]
    health = []
    if data.get("uptime_s") is not None:
        health.append(f"up {data['uptime_s'] / 86400:.1f} days")
    if data.get("load"):
        load = ", ".join(f"{x:.2f}" for x in data["load"])
        health.append(f"load {load}" + (f" on {data['cpus']} CPUs" if data.get("cpus") else ""))
    mem = data.get("memory") or {}
    if mem.get("MemTotal") and "MemAvailable" in mem:
        health.append(f"{size(mem['MemAvailable'])} of {size(mem['MemTotal'])} memory available")
    if mem.get("SwapTotal"):
        health.append(f"swap {size(mem['SwapTotal'] - mem.get('SwapFree', 0))} of "
                      f"{size(mem['SwapTotal'])} used")
    if health:
        out.append("- " + "; ".join(health) + ".")
    disks = data.get("disks") or {}
    if disks:
        out.append("- Disk: " + "; ".join(
            f"{m} {d['used_pct']}% used ({size(d['avail_kb'])} free)" for m, d in disks.items()) + ".")
    units = data.get("units") or {}
    if units:
        active = [u for u, s in units.items() if s == "active"]
        other = [f"{u} {s}" for u, s in units.items() if s != "active"]
        parts = ([", ".join(active) + " active"] if active else []) + other
        out.append("- Units: " + "; ".join(parts) + ".")
    out.append(f"- Containers: {containers_line(data.get('containers'))}.")
    compose = data.get("compose")
    if isinstance(compose, list) and compose:
        parts = [f"{p['name']} ({p['status']}, {p['config_files']})" if p.get("config_files")
                 else f"{p['name']} ({p['status']})" for p in compose]
        out.append("- Compose: " + "; ".join(parts) + ".")
    journal = data.get("journal") or {}
    if journal:
        unreadable = [u for u, s in journal.items() if s == "unreadable"]
        if len(unreadable) == len(journal):
            out.append("- Journal: not readable (journalctl reported no journal files), "
                       "so no log patterns.")
        else:
            read = [u for u, s in journal.items() if s == "read"]
            rest = [f"{u} {s}" for u, s in journal.items() if s != "read"]
            out.append(f"- Journal: read {len(read)} of {len(journal)} units"
                       + (f" ({'; '.join(rest)})" if rest else "") + ".")
    logs = data.get("logs") or {}
    if logs:
        read = [k for k, s in logs.items() if s == "read"]
        containers = sum(1 for k in logs if k != "messages")
        rest = [f"{k} {s}" for k, s in logs.items() if s != "read"]
        out.append(f"- Logs: read {len(read)} of {len(logs)} (last {LOG_LINES} lines of "
                   f"{containers} container logs and {MESSAGES})"
                   + (f"; {'; '.join(rest)}" if rest else "") + ".")
    if any(s == "read" for s in (*journal.values(), *logs.values())):
        out.append(f"- Log patterns: {data.get('problem_lines', 0)} problem lines, "
                   f"{data.get('patterns', 0)} patterns.")
    found = data.get("findings") or []
    if found:
        out.append("- Findings: " + "; ".join(
            f["text"] + (f" ({issue_url(f['issue'])})" if issue_url and isinstance(f.get("issue"), int)
                         else "") for f in found) + ".")
    else:
        out.append("- Findings: none.")
    if data.get("error"):
        out.append(f"- Stopped early: {data['error']}.")
    out.append(reach_line(data))
    return out
