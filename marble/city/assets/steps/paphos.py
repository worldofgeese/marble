"""Paphos's part of the survey step (bead home-manager-832c.12.4.4, ADR-0005).

ADR-0005 decision 4: Paphos, phase one, is the Forgejo API only, no SSH. Every
request here is a GET. The token is the read-only survey token when its secret
is mounted (READ_TOKEN, bead home-manager-832c.12.4.3); until it is minted the
survey falls back to Marble's own token (`marble`, not an admin) and the Report
says which one it used, so the fallback is never silent.

What Marble's token can see (survey on bead home-manager-832c.12.4, 2026-12-01):
/api/healthz (no token), /version, /repos/search (13 repositories with their
sizes) and the commits of kypris/marble-jsonl-archive, the off-box copy of the
city's JSONL export. The push mirrors and Actions runners of a repository need
repository admin, and the cron and disk need a site admin: those answer 403 to
it, and the Report says they are not readable rather than guessing. The latest
Forgejo release comes from codeberg's releases API (anonymous); when codeberg
does not answer, the version is reported without a verdict.

The JSONL export (Gas City's `jsonl-export` order, cooldown 15m) commits only
when the beads changed, so a quiet city leaves the archive's last commit hours
old with nothing wrong. A stale archive is therefore judged against the city's
own export state (EXPORT_STATE): failed pushes, or a push the city recorded that
the archive does not have, are findings; age alone is one only past
ARCHIVE_STALE_HOURS.

findings() turns the numbers into stable sentences, which the survey handles
like mother's: one Forgejo issue each, closed when they go away. A check this
pass could not run is named by unsurveyed(), so its issue is not closed as stale.
lines() renders the Report's Paphos section from survey/paphos.json.
"""
import base64
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from _common import budget
from marble_core.adapters.ssh_peer import SshPeerAdapter

HOST = "paphos"
WEB = "https://paphos.hound-celsius.ts.net"
API = WEB + "/api/v1"
READ_TOKEN = "/run/secrets/marble_forgejo_read_token"
WRITE_TOKEN = "/run/secrets/marble_forgejo_token"
# Newest first; 5 covers the current major and the LTS line. codeberg took 0.2-23 s
# for this list on 2026-12-01 (more for a longer one), hence its own timeout.
RELEASES = "https://codeberg.org/api/v1/repos/forgejo/forgejo/releases?limit=5"
RELEASES_TIMEOUT = 15
# Paphos runs pkgs.forgejo from nixos-unstable and upgrades itself every day
# (den modules/paphos/system.nix: system.autoUpgrade at 05:00, nixpkgs
# overridden to nixos-unstable). A Forgejo release reaches it once nixpkgs
# packages it and the channel moves, so "behind codeberg" is not a fault and
# not Marble's to fix: on 2026-12-24 every pass reported Forgejo 17.0.3 behind
# 17.0.5 while the channel sat at 2026-12-16. The finding is the upgrade
# itself failing (UPGRADE_FAILED); the version line says where the release is.
NIXPKGS_FORGEJO = ("https://api.github.com/repos/NixOS/nixpkgs/contents/pkgs/by-name/fo/forgejo/"
                   "package.nix?ref=nixos-unstable")
NIX_VERSION = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.M)
ARCHIVE = "kypris/marble-jsonl-archive"
from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
REPO = STATE_REPO.issues
EXPORT_STATE = "/srv/marble/city/.gc/runtime/packs/core/jsonl-export-state.json"
LOCAL_ARCHIVE = "/srv/marble/city/.gc/runtime/packs/core/jsonl-archive"
CALL_TIMEOUT = 10
BUDGET = 30  # seconds for all of Paphos (no request starts after it); the rest are skipped
ARCHIVE_STALE_HOURS = 12
PUSH_LAG = 15 * 60  # the city pushed this much later than the archive's last commit
LARGEST = 3
SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

HEALTH_FAIL = "Forgejo health check does not pass"
UPGRADE_FAILED = "Paphos's daily NixOS upgrade failed"
PUSH_FAILING = "the city's JSONL export reports failed pushes to marble-jsonl-archive"
PUSH_MISSING = "marble-jsonl-archive is missing the city's last JSONL export push"
ARCHIVE_OLD = f"marble-jsonl-archive has had no backup commit for {ARCHIVE_STALE_HOURS} hours"
DISK_HIGH = "Paphos root filesystem usage is at or above 85%"


def token_file():
    """(path, label): the read-only survey token if mounted, else Marble's own."""
    if os.path.exists(READ_TOKEN):
        return READ_TOKEN, "the read-only survey token"
    return WRITE_TOKEN, ("Marble's write token (the read-only survey token, "
                         "bead home-manager-832c.12.4.3, is not minted yet)")


def http_get(url, token=None, timeout=CALL_TIMEOUT):
    """(status or None, parsed JSON or None, error text or None). GET only. The
    timeout is cut to what is left before the step's deadline (_common.budget)."""
    timeout = budget(timeout)
    headers = {"Accept": "application/json", "User-Agent": "marble"}
    if token:
        with open(token) as f:
            headers["Authorization"] = f"token {f.read().strip()}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                    timeout=timeout) as res:
            raw = res.read()
            return res.status, (json.loads(raw) if raw else None), None
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"null")
        except ValueError:
            body = None
        return e.code, body, None
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, None, f"{type(e).__name__}: {getattr(e, 'reason', e)}"


def semver(text):
    m = SEMVER.match(str(text or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def latest_releases(releases):
    """(newest stable release, newest per major) from codeberg's release list."""
    stable = [semver(r.get("tag_name")) for r in releases or ()
              if isinstance(r, dict) and not r.get("draft") and not r.get("prerelease")]
    stable = [v for v in stable if v]
    by_major = {}
    for v in stable:
        by_major[v[0]] = max(by_major.get(v[0], v), v)
    return (max(stable) if stable else None), by_major


def nixpkgs_version(body):
    """The version in nixpkgs' forgejo package.nix, from GitHub's contents API."""
    if not isinstance(body, dict) or not isinstance(body.get("content"), str):
        return None
    try:
        text = base64.b64decode(body["content"]).decode("utf-8", "replace")
    except ValueError:
        return None
    m = NIX_VERSION.search(text)
    return m.group(1) if m and semver(m.group(1)) else None
def parse_time(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_local_archive_head(repo=LOCAL_ARCHIVE):
    """Return the local jsonl-archive HEAD commit SHA, or None if unreadable."""
    git_dir = os.path.join(repo, ".git")
    try:
        head = Path(git_dir, "HEAD").read_text().strip()
        if head.startswith("ref: "):
            ref = head[5:].strip()
            ref_path = os.path.join(git_dir, ref)
            if os.path.exists(ref_path):
                return Path(ref_path).read_text().strip() or None
            packed = os.path.join(git_dir, "packed-refs")
            if os.path.exists(packed):
                for line in Path(packed).read_text().splitlines():
                    if not line.startswith("#") and line.strip().endswith(" " + ref):
                        return line.split()[0]
            return None
        return head or None
    except OSError:
        return None


def read_export_state(path=EXPORT_STATE):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def collect(get=http_get, now=None, clock=time.monotonic, export_state=read_export_state,
            token=None, local_head=read_local_archive_head):
    """Survey Paphos through its API. Not reaching /api/healthz stops the survey:
    a Forgejo that does not answer is not asked again."""
    now = time.time() if now is None else now
    start = clock()
    path, label = token or token_file()
    data = {"host": HOST, "reached": False, "token": label, "commands": [], "checks": {}}

    def call(name, url, auth=True, timeout=CALL_TIMEOUT):
        if clock() - start > BUDGET:
            data["commands"].append({"command": f"GET {short(url)}", "exit": None,
                                     "skipped": "budget"})
            data["checks"][name] = "skipped"
            return None, None
        status, body, error = get(url, path if auth else None, timeout)
        record = {"command": f"GET {short(url)}", "exit": status}
        if error:
            record["error"] = error[-200:]
        data["commands"].append(record)
        data["checks"][name] = "read" if status == 200 else (
            f"HTTP {status}" if status else "no answer")
        return status, body

    status, body = call("health", WEB + "/api/healthz", auth=False)
    if status is None:
        data["error"] = (data["commands"][-1].get("error") or "skipped") if data["commands"] else "no request"
        return data
    data["reached"] = True
    data["health"] = {"status": (body or {}).get("status") if isinstance(body, dict) else None,
                      "http": status,
                      "checks": {k: (v[0] or {}).get("status") for k, v in
                                 ((body or {}).get("checks") or {}).items()
                                 if isinstance(v, list) and v}
                      if isinstance(body, dict) else {}}
    data["checks"]["health"] = "read"  # a failing health check is an answer, not a gap
    status, body = call("version", API + "/version")
    if status == 200 and isinstance(body, dict):
        data["version"] = body.get("version")
    status, body = call("releases", RELEASES, auth=False, timeout=RELEASES_TIMEOUT)
    if status == 200 and isinstance(body, list):
        newest, by_major = latest_releases(body)
        if newest:
            data["latest"] = ".".join(map(str, newest))
            running = semver(data.get("version"))
            if running and running[0] in by_major:
                data["latest_same_major"] = ".".join(map(str, by_major[running[0]]))
        else:
            data["checks"]["releases"] = "no stable release listed"
    running, same = semver(data.get("version")), semver(data.get("latest_same_major"))
    if running and same and running < same:
        status, body = call("channel", NIXPKGS_FORGEJO, auth=False, timeout=RELEASES_TIMEOUT)
        if status == 200:
            data["channel"] = nixpkgs_version(body)
            if not data["channel"]:
                data["checks"]["channel"] = "no version in package.nix"
    status, body = call("repos", API + "/repos/search?limit=50")
    if status == 200 and isinstance(body, dict) and isinstance(body.get("data"), list):
        repos = [r for r in body["data"] if isinstance(r, dict)]
        data["repos"] = {"count": len(repos), "size_kb": sum(r.get("size") or 0 for r in repos),
                         "largest": [[r.get("full_name"), r.get("size") or 0] for r in
                                     sorted(repos, key=lambda r: -(r.get("size") or 0))[:LARGEST]],
                         "complete": len(repos) < 50}
    status, body = call("archive", API + f"/repos/{ARCHIVE}/commits?limit=1&stat=false"
                        "&verification=false&files=false")
    if status == 200 and isinstance(body, list) and body:
        at = parse_time(((body[0].get("commit") or {}).get("committer") or {}).get("date"))
        if at is not None:
            lhead = local_head() if callable(local_head) else local_head
            data["archive"] = {"last_commit": datetime.fromtimestamp(at, timezone.utc)
                               .strftime("%Y-%m-%dT%H:%M:%SZ"),
                               "age_s": max(now - at, 0),
                               "sha": body[0].get("sha"),
                               "local_head": lhead}
        else:
            data["checks"]["archive"] = "no commit date"
    state = export_state()
    if state is None:
        data["export"] = None
    else:
        data["export"] = {"last_push_at": state.get("last_push_at"),
                          "push_failures": state.get("consecutive_push_failures") or 0}
    status, body = call("push_mirrors", API + f"/repos/{REPO}/push_mirrors")
    if status == 200 and isinstance(body, list):
        data["push_mirrors"] = len(body)
    status, body = call("runners", API + f"/repos/{REPO}/actions/runners")
    if status == 200:
        runners = body.get("runners") if isinstance(body, dict) else body
        if isinstance(runners, list):
            data["runners"] = [{"name": r.get("name"), "status": r.get("status")}
                               for r in runners if isinstance(r, dict)]
    if data.get("reached"):
        data["host_ssh"] = collect_ssh()
    return data


def short(url):
    return url.replace(API, "/api/v1").replace(WEB, "")


def findings(data):
    """Conditions worth an issue, as stable sentences (no numbers)."""
    if not data.get("reached"):
        return []
    found = []
    health = data.get("health") or {}
    if health.get("http") != 200 or health.get("status") != "pass":
        found.append(HEALTH_FAIL)
    result = ((data.get("host_ssh") or {}).get("upgrade") or {}).get("Result")
    if result and result != "success":
        found.append(UPGRADE_FAILED)
    export = data.get("export") or {}
    archive = data.get("archive")
    if export.get("push_failures"):
        found.append(PUSH_FAILING)
    synced = bool(
        archive
        and archive.get("sha")
        and archive.get("local_head")
        and archive["sha"] == archive["local_head"]
        and not export.get("push_failures")
    )
    pushed = parse_time(export.get("last_push_at")) if export.get("last_push_at") else None
    committed = parse_time(archive["last_commit"]) if archive else None
    if not synced:
        if pushed and committed and pushed - committed > PUSH_LAG:
            found.append(PUSH_MISSING)
        if archive and archive["age_s"] > ARCHIVE_STALE_HOURS * 3600:
            found.append(ARCHIVE_OLD)
    disk = (data.get("host_ssh") or {}).get("disk_root") or {}
    if isinstance(disk.get("used_pct"), int) and disk["used_pct"] >= 85:
        found.append(DISK_HIGH)
    return found


def unsurveyed(data, title):
    """Title prefixes of Paphos's finding issues this pass could not judge."""
    if not data.get("reached"):
        return (title,)
    checks = data.get("checks") or {}
    gaps = []
    if not ((data.get("host_ssh") or {}).get("upgrade") or {}).get("Result"):
        gaps.append(title + UPGRADE_FAILED)
    if checks.get("archive") != "read":
        gaps += [title + PUSH_MISSING, title + ARCHIVE_OLD]
    if data.get("export") is None:
        gaps += [title + PUSH_FAILING, title + PUSH_MISSING]
    return tuple(dict.fromkeys(gaps))


def size(kb):
    for unit, scale in (("GiB", 1 << 20), ("MiB", 1 << 10)):
        if kb >= scale:
            return f"{kb / scale:.1f} {unit}"
    return f"{kb} KiB"


def hours(seconds):
    return f"{seconds / 3600:.1f} hours" if seconds >= 3600 else f"{seconds / 60:.0f} minutes"


def gap(data, name):
    state = (data.get("checks") or {}).get(name)
    if state in ("HTTP 401", "HTTP 403"):
        return f"not readable with this token ({state})"
    return state or "not read"


def reach_line(data):
    commands = data.get("commands", [])
    ran = [c for c in commands if "skipped" not in c]
    ok = sum(1 for c in ran if c.get("exit") == 200)
    skipped = len(commands) - len(ran)
    line = (f"- Reach: {len(ran)} GET requests (Forgejo API, plus codeberg and GitHub for "
            f"releases), {ok} answered 200")
    if skipped:
        line += f", {skipped} skipped (time budget)"
    ssh = "reached" if (data.get("host_ssh") or {}).get("reached") else "not reached"
    return line + f"; host SSH {ssh}; token: {data.get('token') or 'none'}."


SSH_PROBE = ("df -Pk / && echo ===BACKUPS=== && "
             "ls -1t /var/lib/forgejo/backups /var/backup/forgejo 2>/dev/null | head -n 3 || true; "
             "echo ===UPGRADE===; systemctl show nixos-upgrade.service -p Result "
             "-p ExecMainExitTimestamp 2>/dev/null || true")


def collect_ssh(timeout=10, peer=None):
    """Best-effort SSH probe of Paphos root disk and Forgejo backup directory (ADR-0007, 12.4.2).
    Through the ssh adapter: the probe also ends on Paphos when its time is up."""
    peer = peer or SshPeerAdapter(connect_timeout=min(timeout, 8), budget=budget)
    res = peer.run(HOST, SSH_PROBE, timeout=timeout)
    if not res.ok:
        return {"reached": False, "error": (res.stderr or f"exit {res.rc}").strip()}
    df_part, _, bk_part = res.stdout.partition("===BACKUPS===")
    bk_part, marked, up_part = bk_part.partition("===UPGRADE===")
    disk_root = {}
    df_lines = [l.split() for l in df_part.splitlines() if l.strip()]
    if len(df_lines) >= 2 and len(df_lines[-1]) >= 5:
        row = df_lines[-1]
        pct = row[4].rstrip("%")
        disk_root = {
            "avail_kb": int(row[3]) if row[3].isdigit() else None,
            "used_pct": int(pct) if pct.isdigit() else None,
        }
    backups = [l.strip() for l in bk_part.splitlines() if l.strip()]
    out = {"reached": True, "disk_root": disk_root, "backups": backups}
    if marked:
        out["upgrade"] = {k: v.strip() for k, _, v in (l.partition("=") for l in up_part.splitlines())
                          if k in ("Result", "ExecMainExitTimestamp") and v.strip()}
    return out


def lines(data, issue_url=None):
    """The Report's Paphos section, from survey/paphos.json (None: not surveyed)."""
    if not isinstance(data, dict):
        return ["paphos: not surveyed this pass."]
    if not data.get("reached"):
        return [f"paphos: not reached, so nothing was surveyed there "
                f"({data.get('error') or 'no request ran'}).", reach_line(data)]
    head = "paphos" + (f" (Forgejo {data['version']})" if data.get("version") else "")
    out = [head + ", read only through the Forgejo API:"]
    health = data.get("health") or {}
    checks = ", ".join(f"{k} {v}" for k, v in sorted((health.get("checks") or {}).items()))
    out.append(f"- Health: /api/healthz HTTP {health.get('http')} status "
               f"{health.get('status') or 'unknown'}" + (f" ({checks})" if checks else "") + ".")
    if data.get("version"):
        if data.get("latest"):
            same = data.get("latest_same_major")
            verdict = ("up to date" if semver(data["version"]) >= semver(data["latest"]) else
                       f"behind; latest of its major is {same}" if same else "behind")
            if same and semver(data["version"]) < semver(same):
                channel = data.get("channel")
                if not channel:
                    verdict += ("; nixos-unstable's Forgejo unknown (GitHub: "
                                f"{(data.get('checks') or {}).get('channel') or 'not read'})")
                elif semver(channel) > semver(data["version"]):
                    verdict += (f"; nixos-unstable ships {channel}, so Paphos's daily upgrade "
                                "(05:00) takes it")
                else:
                    verdict += (f"; nixos-unstable still ships {channel}, so Paphos takes {same} "
                                "once nixpkgs does")
            out.append(f"- Version: {data['version']}; latest Forgejo release {data['latest']}, "
                       f"{verdict}.")
        else:
            out.append(f"- Version: {data['version']}; latest release unknown "
                       f"(codeberg: {gap(data, 'releases')}).")
    else:
        out.append(f"- Version: {gap(data, 'version')}.")
    repos = data.get("repos")
    if repos:
        largest = ", ".join(f"{n} {size(s)}" for n, s in repos["largest"])
        out.append(f"- Repositories visible to the token: {repos['count']}"
                   f"{'' if repos.get('complete', True) else '+'}, {size(repos['size_kb'])} in "
                   f"total; largest {largest}.")
    else:
        out.append(f"- Repositories: {gap(data, 'repos')}.")
    archive, export = data.get("archive"), data.get("export")
    if archive:
        line = (f"- Backup archive {ARCHIVE}: last commit {archive['last_commit']}, "
                f"{hours(archive['age_s'])} ago")
    else:
        line = f"- Backup archive {ARCHIVE}: {gap(data, 'archive')}"
    if export:
        line += (f"; the city's JSONL export last pushed {export.get('last_push_at') or 'never'}"
                 f" with {export.get('push_failures', 0)} failed pushes in a row")
    else:
        line += "; the city's JSONL export state was not readable"
    out.append(line + ".")
    mirrors = data.get("push_mirrors")
    runners = data.get("runners")
    host_ssh = data.get("host_ssh") or {}
    disk = host_ssh.get("disk_root") or {}
    if host_ssh.get("reached") and disk.get("used_pct") is not None:
        bk = host_ssh.get("backups") or []
        ssh_note = (f" Host SSH: / {disk['used_pct']}% used "
                    f"({size(disk['avail_kb'])} free)" if disk.get("avail_kb") is not None
                    else f" Host SSH: / {disk['used_pct']}% used")
        ssh_note += f"; latest backup: {bk[0]}" if bk else "; no host backup files found"
        upgrade = host_ssh.get("upgrade") or {}
        if upgrade.get("Result"):
            ssh_note += (f"; daily NixOS upgrade: {upgrade['Result']}"
                         + (f", last run {upgrade['ExecMainExitTimestamp']}"
                            if upgrade.get("ExecMainExitTimestamp") else ""))
        ssh_note += "."
    else:
        ssh_note = (" Disk, cron and the host's own Forgejo backup are not visible through the "
                    "API (bead home-manager-832c.12.4.2).")
    out.append(f"- Push mirrors of {REPO}: "
               + (str(mirrors) if mirrors is not None else gap(data, "push_mirrors"))
               + "; runners: " + (", ".join(f"{r['name']} {r['status']}" for r in runners) or "none"
                                  if runners is not None else gap(data, "runners"))
               + "." + ssh_note)
    found = data.get("findings") or []
    if found:
        out.append("- Findings: " + "; ".join(
            f["text"] + (f" ({issue_url(f['issue'])})" if issue_url and isinstance(f.get("issue"), int)
                         else "") for f in found) + ".")
    else:
        out.append("- Findings: none.")
    out.append(reach_line(data))
    return out
