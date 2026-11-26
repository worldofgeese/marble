#!/usr/bin/env python3
"""Freshness step of a maintenance pass (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #30). It reads and reports; it
changes nothing.

- Registry images: `podman auto-update --dry-run` on the host lists the
  containers whose image has a newer digest. It gets 150 s; a registry that
  rate-limits it (Docker Hub allows 100 manifest reads an hour) shows up as a
  failed lookup, and the rest of the report still runs.
- Pinned tags: for a registry image whose tag holds a version (`v2.5.0`,
  `18-alpine`), the newer tags of the same shape (skopeo list-tags on the
  host).
- Local builds: the commits on each build source since its image was built
  (the bundle's .build units and Blot's upstream), and, for the factory's own
  image, the newer releases of every tool marble/Containerfile pins.
- Release notes: every skipped release that GitHub knows, with its notes, in
  freshness/release-notes.md in the pass directory.

Everything it found is in freshness/freshness.json in the pass directory.
"""
import io
import json
import re
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, HTTPError, URLError, done, github, host  # noqa: E402
import _common  # noqa: E402

CLONE = Path("/srv/marble/openclaw-config")
BLOT = ("davidmerfield/blot", "master")  # blot/build.sh builds upstream master
GATHER = r"""
set -u
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
timeout 150 podman auto-update --dry-run --format json </dev/null > "$d/autoupdate.json" 2> "$d/autoupdate.err"
echo $? > "$d/autoupdate.exit"
podman ps -a --format json </dev/null > "$d/containers.json"
podman ps -a --format '{{.ImageID}}' </dev/null | sort -u > "$d/ids"
xargs podman image inspect < "$d/ids" > "$d/images.json" 2>/dev/null || echo '[]' > "$d/images.json"
tar -C "$d" -cf - autoupdate.json autoupdate.err autoupdate.exit containers.json images.json
"""
LIST_TAGS = r"""
set -u
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
i=0
for repo in "$@"; do
  i=$((i+1))
  printf '%s' "$repo" > "$d/$i.repo"
  (timeout 30 skopeo list-tags "docker://$repo" </dev/null > "$d/$i.json" 2> "$d/$i.err" || true) &
done
wait
tar -C "$d" -cf - .
"""
CHANNEL_TAGS = {"latest", "stable", "main", "master", "edge", "nightly", "beta", "dev"}

errors = []


def untar(data):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for m in tar.getmembers():
            if m.isfile():
                files[m.name.lstrip("./")] = tar.extractfile(m).read().decode(errors="replace")
    return files


def shape(tag):
    return re.sub(r"\d+", "N", tag)


def numbers(tag):
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def newer(current, candidates):
    """Candidates of the same shape as current with a higher version, oldest first."""
    want, base = shape(current), numbers(current)
    found = {t for t in candidates if shape(t) == want and numbers(t) > base}
    return sorted(found, key=numbers)


def iso_seconds(stamp):
    """podman's nanosecond timestamps as RFC 3339 seconds in UTC."""
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?", stamp or "")
    if not m:
        return None
    zone = m.group(3) or "Z"
    if zone != "Z" and ":" not in zone:
        zone = zone[:3] + ":" + zone[3:]
    when = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}{'+00:00' if zone == 'Z' else zone}")
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def split_ref(image):
    name, _, tag = image.rpartition(":")
    if not name or "/" in tag:
        return image, "latest"
    return name, tag


def github_repo(image, labels):
    source = (labels or {}).get("org.opencontainers.image.source", "")
    m = re.match(r"https?://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", source)
    if m:
        return m.group(1)
    m = re.match(r"ghcr\.io/([\w.-]+/[\w.-]+)$", image)
    return m.group(1) if m else None


def skipped_releases(repo, current, latest=None):
    """Releases of a GitHub repository newer than current (up to latest), oldest first."""
    try:
        releases = github(f"/repos/{repo}/releases?per_page=100") or []
    except (HTTPError, URLError, OSError) as e:
        errors.append(f"releases of {repo}: {e}")
        return []
    base = numbers(current)
    if not base:
        return []
    top = numbers(latest) if latest else None
    out = []
    for r in releases:
        tag = r.get("tag_name") or ""
        v = numbers(tag)
        if r.get("draft") or r.get("prerelease") or len(v) != len(base) or not v > base:
            continue
        if top is not None and v > top:
            continue
        out.append({"repo": repo, "tag": tag, "name": r.get("name") or tag,
                    "published": r.get("published_at"), "url": r.get("html_url"),
                    "notes": r.get("body") or ""})
    return sorted(out, key=lambda r: numbers(r["tag"]))


def build_units():
    """(image tag, build context) of each [Build] section in the bundle."""
    units, current, in_build = [], {}, False
    for line in (CLONE / "openclaw.quadlets").read_text().splitlines():
        if line.startswith("# FileName=") or line.startswith("["):
            if in_build and current.get("tag"):
                units.append(current)
            current, in_build = {}, line == "[Build]"
            continue
        if in_build and "=" in line:
            key, _, value = line.partition("=")
            if key == "ImageTag":
                current["tag"] = value.strip()
            elif key == "SetWorkingDirectory":
                current["context"] = value.strip()
    if in_build and current.get("tag"):
        units.append(current)
    return units


def commits_since(context, since):
    """Commits on a build context since a time: a Forgejo or GitHub URL, or a local path
    inside the openclaw-config checkout."""
    m = re.match(r"https://([\w.-]+)/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:#([\w./-]+))?$", context)
    if m and m.group(1) == "paphos.hound-celsius.ts.net":
        owner, repo, branch = m.group(2), m.group(3), m.group(4) or "main"
        path = (f"/repos/{owner}/{repo}/commits?sha={quote(branch)}&since={quote(since)}"
                "&limit=50&stat=false&verification=false&files=false")
        try:
            commits, headers = _common._request(_common.FORGEJO_API + path, _common.FORGEJO_TOKEN)
            return int(headers.get("X-Total-Count") or len(commits or [])), context
        except (HTTPError, URLError, OSError) as e:
            errors.append(f"commits of {context}: {e}")
            return None, context
    if context.startswith("/var/home/worldofgeese/openclaw-config"):
        sub = context[len("/var/home/worldofgeese/openclaw-config"):].lstrip("/") or "."
        out = subprocess.run(["git", "-C", str(CLONE), "rev-list", "--count", f"--since={since}",
                              "origin/main", "--", sub], capture_output=True, text=True)
        if out.returncode != 0:
            errors.append(f"commits of {context}: {out.stderr.strip()[-200:]}")
            return None, context
        return int(out.stdout.strip() or 0), f"openclaw-config/{sub}"
    return None, context


def github_commits_since(repo, branch, since):
    try:
        commits = github(f"/repos/{repo}/commits?sha={branch}&since={quote(since)}&per_page=100")
        return len(commits or [])
    except (HTTPError, URLError, OSError) as e:
        errors.append(f"commits of {repo}: {e}")
        return None


def marble_tools():
    """Newer releases of the tools that marble/Containerfile pins."""
    text = (CLONE / "marble" / "Containerfile").read_text()
    pins = dict(re.findall(r"^ARG (\w+)_VERSION=(\S+)$", text, re.M))
    out = []
    for host_, repo, var in re.findall(
            r"https://(github\.com|codeberg\.org)/([\w.-]+/[\w.-]+)/releases/download/v\$\{(\w+)_VERSION\}",
            text):
        current = pins.get(var)
        if not current:
            continue
        if host_ == "github.com":
            releases = skipped_releases(repo, current)
        else:
            releases = codeberg_releases(repo, current)
        out.append({"tool": var.lower(), "repo": f"{host_}/{repo}", "current": current,
                    "latest": releases[-1]["tag"] if releases else None, "skipped": releases})
    # The skills vendored in marble/city/.agents/skills (skills-lock.json pins each to a
    # commit). Freshness lists their newer releases; factory-build leaves them to a hand bump.
    try:
        lock = json.loads((CLONE / "marble" / "city" / "skills-lock.json").read_text())["skills"]
    except (OSError, ValueError, KeyError) as e:
        errors.append(f"marble/city/skills-lock.json: {e}")
        lock = {}
    for name, pin in sorted(lock.items()):
        skill = CLONE / "marble" / "city" / ".agents" / "skills" / name / "SKILL.md"
        try:
            current = re.search(r'^\s+version: "?([\w.-]+)"?$', skill.read_text(), re.M).group(1)
        except (OSError, AttributeError) as e:
            errors.append(f"the version of the skill {name}: {e}")
            continue
        releases = skipped_releases(pin["source"], current)
        out.append({"tool": f"skill {name}", "repo": f"github.com/{pin['source']}", "current": current,
                    "latest": releases[-1]["tag"] if releases else None, "skipped": releases})
    return out


def codeberg_releases(repo, current):
    import urllib.request
    try:
        req = urllib.request.Request(f"https://codeberg.org/api/v1/repos/{repo}/releases?limit=50",
                                     headers={"Accept": "application/json", "User-Agent": "marble"})
        with urllib.request.urlopen(req, timeout=30) as res:
            releases = json.loads(res.read())
    except (HTTPError, URLError, OSError, ValueError) as e:
        errors.append(f"releases of codeberg.org/{repo}: {e}")
        return []
    base = numbers(current)
    out = [{"repo": f"codeberg.org/{repo}", "tag": r["tag_name"], "name": r.get("name") or r["tag_name"],
            "published": r.get("published_at"), "url": r.get("html_url"), "notes": r.get("body") or ""}
           for r in releases
           if not r.get("draft") and not r.get("prerelease")
           and len(numbers(r["tag_name"])) == len(base) and numbers(r["tag_name"]) > base]
    return sorted(out, key=lambda r: numbers(r["tag"]))


def main():
    proc = host(GATHER, timeout=200)
    if proc.returncode != 0:
        done("fail", f"Freshness failed: the host query exited {proc.returncode}: "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    files = untar(proc.stdout)
    containers = json.loads(files["containers.json"])
    images = {i["Id"]: i for i in json.loads(files["images.json"] or "[]")}
    try:
        autoupdate = json.loads(files["autoupdate.json"] or "[]") or []
    except ValueError:
        autoupdate = []
    au_exit = files["autoupdate.exit"].strip()
    if au_exit != "0":
        errors.append(f"podman auto-update --dry-run failed (exit {au_exit})")
        errors.extend([line for line in files["autoupdate.err"].splitlines() if line.strip()][:10])
    if not autoupdate:
        errors.insert(0, "podman auto-update --dry-run gave no answer"
                         + (" within 150 s" if au_exit == "124" else f" (exit {au_exit})"))

    pending = [u for u in autoupdate if u.get("Updated") == "pending"]
    failed_checks = [u for u in autoupdate if u.get("Updated") == "failed"]

    # Pinned tags: registry images whose tag carries a version.
    pinned = {}
    for c in containers:
        image = c["Image"]
        if image.startswith("localhost/") or "/" not in image:
            continue
        name, tag = split_ref(image)
        if tag in CHANNEL_TAGS or not re.search(r"\d", tag):
            continue
        info = images.get(c["ImageID"]) or {}
        pinned.setdefault(image, {"image": image, "repo": name, "tag": tag, "containers": [],
                                  "labels": (info.get("Config") or {}).get("Labels") or {}})
        pinned[image]["containers"].append(c["Names"][0])
    repos = sorted({p["repo"] for p in pinned.values()})
    tags = {}
    if repos:
        listed = host(LIST_TAGS.replace('"$@"', " ".join(f"'{r}'" for r in repos)), timeout=200)
        lf = untar(listed.stdout) if listed.stdout else {}
        for key, repo in ((k, v) for k, v in lf.items() if k.endswith(".repo")):
            stem = key[:-5]
            try:
                tags[repo] = json.loads(lf.get(f"{stem}.json") or "")["Tags"]
            except (ValueError, KeyError, TypeError):
                errors.append(f"tags of {repo}: {lf.get(f'{stem}.err', '').strip()[-200:] or 'no answer'}")
    releases = []
    for p in pinned.values():
        p["newer"] = newer(p["tag"], tags.get(p["repo"], []))
        p["latest"] = p["newer"][-1] if p["newer"] else None
        repo = github_repo(p["repo"], p["labels"])
        if p["latest"] and repo:
            p["skipped"] = skipped_releases(repo, p["tag"], p["latest"])
            releases += p["skipped"]
        del p["labels"]

    # Local builds.
    local = []
    created = {}
    for c in containers:
        if c["Image"].startswith("localhost/"):
            info = images.get(c["ImageID"]) or {}
            created.setdefault(c["Image"], {"created": iso_seconds(info.get("Created")), "containers": []})
            created[c["Image"]]["containers"].append(c["Names"][0])
    known = set()
    for unit in build_units():
        tag = unit["tag"] if unit["tag"].startswith("localhost/") else f"localhost/{unit['tag']}"
        if ":" not in tag.split("/")[-1]:
            tag += ":latest"
        known.add(tag)
        when = (created.get(tag) or {}).get("created")
        count, source = commits_since(unit.get("context", ""), when) if when else (None, unit.get("context"))
        local.append({"image": tag, "source": source, "built": when, "commits_behind": count})
    blot = "localhost/blot-unit:latest"
    if blot in created:
        known.add(blot)
        when = created[blot]["created"]
        local.append({"image": blot, "source": f"github.com/{BLOT[0]}#{BLOT[1]}", "built": when,
                      "commits_behind": github_commits_since(*BLOT, when) if when else None})
    unsourced = sorted(set(created) - known)
    tools = marble_tools()
    for t in tools:
        releases += t["skipped"]

    report = {"pass": _common.PASS, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "pending_digests": pending, "failed_checks": failed_checks,
              "pinned": sorted(pinned.values(), key=lambda p: p["image"]),
              "local_builds": local, "unsourced_local_images": unsourced,
              "marble_tools": tools, "errors": errors}
    out = PASS_DIR / "freshness"
    out.mkdir(parents=True, exist_ok=True)
    (out / "freshness.json").write_text(json.dumps(report, indent=1) + "\n")
    notes = [f"## {r['repo']} {r['tag']} ({(r['published'] or '')[:10]})\n\n{r['url']}\n\n{r['notes'].strip()}\n"
             for r in releases]
    (out / "release-notes.md").write_text("\n".join(notes) or "No skipped releases.\n")

    lines = [(f"Registry images: {len(pending)} of {len(autoupdate)} have a newer digest"
              + (": " + ", ".join(u.get("ContainerName") or u["Unit"] for u in pending) if pending else "")
              + "." + (f" {len(failed_checks)} were not checked: "
                       + ", ".join(u.get("ContainerName") or u["Unit"] for u in failed_checks) + "."
                       if failed_checks else ""))
             if autoupdate else "Registry images: not checked. See the failed lookups."]
    behind = [p for p in pinned.values() if p["latest"]]
    lines.append(f"Pinned tags: {len(behind)} of {len(pinned)} have newer tags"
                 + (": " + "; ".join(f"{p['image']} → {p['latest']} ({len(p['newer'])} newer)"
                                     for p in behind) if behind else "") + ".")
    lines.append("Local builds: " + "; ".join(
        f"{b['image']} {b['commits_behind'] if b['commits_behind'] is not None else '?'} commits "
        f"since its build" for b in local) + "."
        + (f" No build source on record: {', '.join(unsourced)}." if unsourced else ""))
    lines.append("Marble's tools: " + "; ".join(
        f"{t['tool']} {t['current']}" + (f" → {t['latest']}" if t["latest"] else " (newest)")
        for t in tools) + ".")
    lines.append(f"{len(releases)} skipped releases, notes in {out}/release-notes.md.")
    if errors:
        lines.append(f"{len(errors)} lookups failed: " + "; ".join(errors)[:600])
    metadata = {"marble.pending_digests": len(pending), "marble.newer_tags": len(behind),
                "marble.skipped_releases": len(releases),
                "marble.freshness_errors": len(errors) + len(failed_checks)}
    done("pass", "\n".join(lines), metadata)


if __name__ == "__main__":
    main()
