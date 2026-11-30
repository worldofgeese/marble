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
- Floating updates: every unit that Podman will update (AutoUpdate=registry and a
  pending digest) gets its running and candidate version from the OCI labels
  org.opencontainers.image.version and .source, with marble/sources.toml in the
  factory's clone when a label is missing. The notes of every release between
  the two versions come from the source's GitHub, Forgejo or Codeberg releases
  API, or from its changelog.
- Release notes: every skipped release that GitHub knows, with its notes, in
  freshness/release-notes.md in the pass directory.

Everything it found is in freshness/freshness.json in the pass directory. The
candidate image of a floating update costs one registry manifest read; the
answer is cached by digest in freshness/image-cache.json, so a retry of the
step does not spend the registry's hourly allowance again.
"""
import io
import json
import re
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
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
INSPECT = r"""
set -u
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
i=0
for ref in "$@"; do
  i=$((i+1))
  printf '%s' "$ref" > "$d/$i.ref"
  (timeout 30 skopeo inspect --no-tags "docker://$ref" </dev/null > "$d/$i.json" 2> "$d/$i.err" || true) &
done
wait
tar -C "$d" -cf - .
"""
CHANNEL_TAGS = {"latest", "stable", "main", "master", "edge", "nightly", "beta", "dev"}
VERSION_LABEL = "org.opencontainers.image.version"
SOURCE_LABEL = "org.opencontainers.image.source"
# Docker Hub allows 100 manifest reads an hour; a pass may spend about 25.
MAX_FLOATING_LOOKUPS = 20
CACHE_TTL_SECONDS = 6 * 3600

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


def repo_of(url):
    """The release feed an OCI source URL names: github.com/<repo>,
    codeberg.org/<repo> or https://<forgejo-host>/<repo>. None when the URL is
    not a repository (a blob or build URL names no release feed)."""
    url = (url or "").strip()
    m = re.match(r"(github\.com|codeberg\.org)/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    m = re.match(r"https?://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    if m:
        return f"github.com/{m.group(1)}"
    m = re.match(r"https?://codeberg\.org/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    if m:
        return f"codeberg.org/{m.group(1)}"
    m = re.match(r"https?://([\w.-]+)/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    if m and m.group(1) not in ("github.com", "codeberg.org"):
        return f"https://{m.group(1)}/{m.group(2)}"
    return None


def load_sources():
    """marble/sources.toml from the factory's clone: release feeds and version
    labels for images whose OCI labels do not name them."""
    path = CLONE / "marble" / "sources.toml"
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        errors.append(f"marble/sources.toml: {e}")
        return {}


def version_of(labels, image, entry=None):
    """The image's version: a label, then the tag when it carries a version."""
    labels = labels or {}
    for key in ((entry or {}).get("version_label"), VERSION_LABEL):
        if key and labels.get(key):
            return str(labels[key]).strip()
    _repo, tag = split_ref(image)
    if tag not in CHANNEL_TAGS and re.search(r"\d", tag):
        return tag
    return None


def source_of(image, labels, entry=None):
    """The release feed of an image: its OCI source label, then the source map."""
    labels = labels or {}
    return repo_of(labels.get(SOURCE_LABEL)) or repo_of((entry or {}).get("source"))


def anonymous_json(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "marble"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read())


def anonymous_text(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "marble"})
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.read(2000).decode(errors="replace")
    except (HTTPError, URLError, OSError) as e:
        errors.append(f"the changelog {url}: {e}")
        return None


def select_releases(releases, current, latest=None):
    """A release list from a Forgejo-family API, filtered to the same shape as
    current and between current (exclusive) and latest (inclusive)."""
    base = numbers(current)
    top = numbers(latest) if latest else None
    out = []
    for r in releases or []:
        tag = r.get("tag_name") or ""
        v = numbers(tag)
        if r.get("draft") or r.get("prerelease") or not base or len(v) != len(base) or not v > base:
            continue
        if top is not None and v > top:
            continue
        out.append({"tag": tag, "name": r.get("name") or tag,
                    "published": r.get("published_at"), "url": r.get("html_url"),
                    "notes": r.get("body") or ""})
    return sorted(out, key=lambda r: numbers(r["tag"]))


def forgejo_releases(source, current, latest=None):
    """Releases of a Forgejo repository, read anonymously (public repos only)."""
    m = re.match(r"https?://([\w.-]+)/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", source or "")
    if not m:
        errors.append(f"the release feed {source}: not a Forgejo repository URL")
        return []
    try:
        releases = anonymous_json(f"https://{m.group(1)}/api/v1/repos/{m.group(2)}/releases?limit=50")
    except (HTTPError, URLError, OSError, ValueError) as e:
        errors.append(f"releases of {source}: {e}")
        return []
    return select_releases(releases, current, latest)


def release_notes_between(source, running, candidate, entry=None):
    """(entries, state) for the releases between two versions. state is ok when
    at least one release came back, none when the feed has no release in the
    range, changelog when the source map names a changelog instead, and unknown
    when no feed or no comparable version exists."""
    entry = entry or {}
    before = len(errors)
    entries = []
    comparable = bool(numbers(running)) and bool(numbers(candidate))
    if source and comparable:
        if source.startswith("github.com/"):
            entries = skipped_releases(source[len("github.com/"):], running, candidate)
        elif source.startswith("codeberg.org/"):
            entries = codeberg_releases(source[len("codeberg.org/"):], running, candidate)
        else:
            entries = forgejo_releases(source, running, candidate)
    if len(errors) > before:
        return [], "unknown"
    if entries:
        for r in entries:
            r["repo"] = source
        return entries, "ok"
    changelog = entry.get("changelog")
    if changelog:
        text = anonymous_text(changelog)
        if text is None:
            return [], "unknown"
        return ([{"repo": source or changelog, "tag": f"{running} -> {candidate}",
                  "name": changelog, "published": None, "url": changelog,
                  "notes": text.strip()}], "changelog")
    return [], ("none" if source and comparable else "unknown")


def parse_time(stamp):
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def load_cache():
    """The digest cache: this pass's file first, then the newest other pass's."""
    cache = {"refs": {}, "images": {}}
    here = PASS_DIR / "freshness" / "image-cache.json"
    paths = [here]
    try:
        siblings = sorted(PASS_DIR.parent.glob("*/freshness/image-cache.json"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
        paths += [p for p in siblings[:1] if p != here]
    except OSError:
        pass
    for path in paths:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for key in ("refs", "images"):
            for name, value in (data.get(key) or {}).items():
                cache[key].setdefault(name, value)
    return cache


def save_cache(cache):
    try:
        out = PASS_DIR / "freshness"
        out.mkdir(parents=True, exist_ok=True)
        (out / "image-cache.json").write_text(json.dumps(cache, indent=1, sort_keys=True) + "\n")
    except OSError as e:
        errors.append(f"the image cache: {e}")


def cached_image(cache, image, now):
    ref = (cache.get("refs") or {}).get(image) or {}
    when = parse_time(ref.get("checked"))
    if not when or (now - when).total_seconds() > CACHE_TTL_SECONDS:
        return None
    data = (cache.get("images") or {}).get(ref.get("digest") or "")
    if data is None:
        return None
    return {"digest": ref.get("digest"), "labels": data.get("labels") or {}}


def inspect_candidates(refs):
    """Manifest and config labels of each candidate image, one read each."""
    if not refs:
        return {}
    proc = host(INSPECT.replace('"$@"', " ".join(f"'{r}'" for r in refs)),
                timeout=60 + 30 * len(refs))
    if proc.returncode != 0:
        errors.append(f"the registry lookups exited {proc.returncode}: "
                      f"{proc.stderr.decode(errors='replace').strip()[-200:]}")
        return {}
    files = untar(proc.stdout) if proc.stdout else {}
    out = {}
    for key, ref in ((k, v) for k, v in files.items() if k.endswith(".ref")):
        stem = key[:-4]
        try:
            data = json.loads(files.get(f"{stem}.json") or "")
        except (ValueError, TypeError):
            errors.append(f"the registry lookup of {ref}: "
                          f"{files.get(f'{stem}.err', '').strip()[-200:] or 'no answer'}")
            continue
        out[ref] = data
    return out


def running_digest(repo, local):
    for ref in local.get("RepoDigests") or []:
        name, _, digest = ref.rpartition("@")
        if name == repo and digest:
            return digest
    return None


def floating_updates(pending, containers, images, sources):
    """One freshness entry per pending AutoUpdate=registry unit, with the
    running and candidate versions, the candidate digest and release notes."""
    def norm(ref):
        return ref if ":" in ref.rsplit("/", 1)[-1] else f"{ref}:latest"

    def local_of(unit, image):
        """The image config a unit runs: its container's, by name then by image."""
        candidates = [c for c in containers if norm(c.get("Image") or "") == norm(image)]
        for c in candidates:
            names = c.get("Names") or []
            if unit in names or unit in {f"{n}.service" for n in names}:
                return images.get(c.get("ImageID")) or {}
        if len(candidates) == 1:
            return images.get(candidates[0].get("ImageID")) or {}
        return {}

    wanted = {}
    for u in pending:
        if u.get("Policy") != "registry":
            continue
        wanted.setdefault(u["Image"], []).append(u.get("Unit") or u.get("ContainerName"))
    now = datetime.now(timezone.utc)
    cache = load_cache()
    fetched, needed = {}, []
    for image in wanted:
        hit = cached_image(cache, image, now)
        if hit is None:
            needed.append(image)
        else:
            fetched[image] = hit
    over = needed[MAX_FLOATING_LOOKUPS:]
    needed = needed[:MAX_FLOATING_LOOKUPS]
    if over:
        errors.append(f"registry lookups held back by the hourly allowance: {', '.join(over)}")
    for image, data in inspect_candidates(needed).items():
        digest = data.get("Digest") or ""
        labels = data.get("Labels") or {}
        fetched[image] = {"digest": digest, "labels": labels}
        if digest:
            cache.setdefault("images", {})[digest] = {"labels": labels}
            cache.setdefault("refs", {})[image] = {"digest": digest,
                                                   "checked": now.isoformat(timespec="seconds")}
    save_cache(cache)

    floating = []
    notes_releases = []
    for image, units in wanted.items():
        repo, _tag = split_ref(image)
        entry = sources.get(repo) or {}
        info = fetched.get(image) or {}
        candidate_labels = info.get("labels") or {}
        for unit in units:
            local = local_of(unit, image)
            running_labels = (local.get("Config") or {}).get("Labels") or {}
            running = version_of(running_labels, image, entry) or "unknown"
            if image in over:
                source = source_of(image, candidate_labels or running_labels, entry)
                floating.append({"unit": unit, "image": image, "running": running,
                                 "candidate": "unknown", "digest": "unknown",
                                 "running_digest": running_digest(repo, local) or "unknown",
                                 "source": source or "unknown", "notes": "rate-limit",
                                 "notes_path": "freshness/release-notes.md", "notes_urls": []})
                continue
            candidate = version_of(candidate_labels, image, entry) or "unknown"
            source = source_of(image, candidate_labels or running_labels, entry)
            releases, state = release_notes_between(source, running, candidate, entry)
            floating.append({"unit": unit, "image": image, "running": running,
                             "candidate": candidate, "digest": info.get("digest") or "unknown",
                             "running_digest": running_digest(repo, local) or "unknown",
                             "source": source or "unknown", "notes": state,
                             "notes_path": "freshness/release-notes.md",
                             "notes_urls": [r["url"] for r in releases if r.get("url")]})
            notes_releases.extend(releases)
    return sorted(floating, key=lambda f: (f["unit"], f["image"])), notes_releases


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


def codeberg_releases(repo, current, latest=None):
    try:
        releases = anonymous_json(f"https://codeberg.org/api/v1/repos/{repo}/releases?limit=50")
    except (HTTPError, URLError, OSError, ValueError) as e:
        errors.append(f"releases of codeberg.org/{repo}: {e}")
        return []
    out = select_releases(releases, current, latest)
    for r in out:
        r["repo"] = f"codeberg.org/{repo}"
    return out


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

    floating, floating_notes = floating_updates(pending, containers, images, load_sources())
    releases += floating_notes
    seen, unique = set(), []
    for r in releases:
        key = (r.get("repo"), r.get("tag"))
        if key not in seen:
            seen.add(key)
            unique.append(r)
    releases = unique

    report = {"pass": _common.PASS, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "pending_digests": pending, "failed_checks": failed_checks,
              "floating": floating,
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
    lines.append("Floating updates: " + (
        f"{len(floating)} pending: " + "; ".join(
            f"{f['unit']} {f['image']} {f['running']} -> {f['candidate']} "
            f"(digest {(f['digest'] or 'unknown')[:19]}, notes {f['notes']})" for f in floating) + "."
        if floating else ("none pending." if autoupdate else "not checked. See the failed lookups.")))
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
                "marble.floating_updates": len(floating),
                "marble.floating_notes_unknown": sum(1 for f in floating if f["notes"] == "unknown"),
                "marble.freshness_errors": len(errors) + len(failed_checks)}
    done("pass", "\n".join(lines), metadata)


if __name__ == "__main__":
    main()
