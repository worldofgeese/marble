#!/usr/bin/env python3
"""Freshness step of a maintenance pass (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #30). It reads and reports; it
changes nothing.

- Registry images: `podman auto-update --dry-run` on the host lists the
  containers whose image has a newer digest. It gets 150 s; a registry that
  rate-limits it (Docker Hub allows 100 pulls every 6 hours) shows up as a
  failed lookup, and the rest of the report still runs.
- Exact tags: for a registry image whose tag holds a version (`v2.5.0`,
  `18-alpine`) instead of floating, the newer tags of the same shape (skopeo
  list-tags on the host). Each one the report names is a move to a floating tag
  or a recorded hold.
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
answer is cached by digest in freshness/image-cache.json for 45 minutes, so a
retry of the step does not spend the registry's allowance again. A later pass
reads its own cache only: an older answer would be reported as the candidate
and could omit a release published since.
"""
import io
import json
import re
import shlex
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR, HTTPError, URLError, done, github, host  # noqa: E402
import _common  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "checks"))
import holds  # noqa: E402

from marble_core.adapters.state_repo import LOCATION as STATE_REPO, MARBLE_SRC  # noqa: E402
from marble_core.domain import lanes  # noqa: E402
from marble_core.domain.quadlet import ImageRef  # noqa: E402
CLONE = Path(STATE_REPO.clone)
SRC = Path(MARBLE_SRC)  # Marble's own files: Containerfile, sources.toml, skills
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
# The dry-run alone, for the one retry after exit 125. SECONDS is its limit;
# a podman that ignores TERM is killed 5 s later.
RETRY_AUTOUPDATE = r"""
set -u
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
timeout -k 5 SECONDS podman auto-update --dry-run --format json </dev/null > "$d/autoupdate.json" 2> "$d/autoupdate.err"
echo $? > "$d/autoupdate.exit"
tar -C "$d" -cf - autoupdate.json autoupdate.err autoupdate.exit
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
  (timeout 10 skopeo inspect --no-tags "docker://$ref" </dev/null > "$d/$i.json" 2> "$d/$i.err" || true) &
done
wait
tar -C "$d" -cf - .
"""


def with_args(script, args):
    """script with "$@" replaced by args, each shell-quoted: refs and repos come
    from Quadlet Image= lines, which a model session can author, so a quote or
    a $(...) in one reaches the host shell as text (home-manager-832c.6.8)."""
    return script.replace('"$@"', " ".join(shlex.quote(a) for a in args))


CHANNEL_TAGS = {"latest", "stable", "main", "master", "edge", "nightly", "beta", "dev"}
VERSION_LABEL = "org.opencontainers.image.version"
SOURCE_LABEL = "org.opencontainers.image.source"
# Docker Hub's anonymous allowance is 100 pulls per 6 hours per client IP, and
# GATHER already spends one manifest read per Docker Hub unit on every pass.
# Two passes inside one window share what is left, so the inspect budget is
# derived from it (see floating_lookup_cap) rather than assumed.
DOCKER_HUB_PULLS_PER_6H = 100
REGISTRY_READ_MARGIN = 16  # podman auto-update's own reads and the list-tags probes
FLOATING_LOOKUP_MAX = 20   # never more, however wide the allowance looks
CACHE_TTL_SECONDS = 45 * 60
# The step's time limit when run-step.py set no deadline (by hand, in a test):
# its STEP_TIMEOUT of 270 s less its STEP_MARGIN of 15 s.
STEP_SECONDS = 255
STARTED = time.time()
# Time kept for the rest of the step (tag lists, registry reads, release feeds)
# when the dry-run is retried, and the shortest retry worth running.
AFTER_RETRY_RESERVE = 90
RETRY_MIN_SECONDS = 30
HOST_OVERHEAD = 10  # ssh and tar around the retried dry-run
RETRY_KILL_GRACE = 5  # the -k of the retried dry-run's timeout
DRY_RUN_SECONDS = 150  # the first dry-run's limit, in GATHER
# A dry-run that hit the registry's rate limit is not retried: a retry only
# spends more of the allowance.
RATE_LIMITED = re.compile(r"toomanyrequests|\b429\b|rate limit", re.I)

errors = []


def untar(data):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for m in tar.getmembers():
            if m.isfile():
                files[m.name.lstrip("./")] = tar.extractfile(m).read().decode(errors="replace")
    return files


def safe_untar(data, what):
    """The files of a tar answer; an unreadable one is an error, not a crash."""
    try:
        return untar(data)
    except (tarfile.TarError, OSError) as e:
        errors.append(f"{what}: the answer was not a readable archive: {e}")
        return {}


def step_deadline():
    """The epoch time by which the step must be done."""
    return _common.DEADLINE if _common.DEADLINE is not None else STARTED + STEP_SECONDS


def read_autoupdate(files):
    """(entries, exit code, stderr lines) of one dry-run."""
    try:
        entries = json.loads(files.get("autoupdate.json") or "[]") or []
    except ValueError:
        entries = []
    lines = [line for line in (files.get("autoupdate.err") or "").splitlines() if line.strip()]
    return entries, (files.get("autoupdate.exit") or "").strip() or "?", lines


def retry_wanted(exit_code, failures, lines):
    """Whether a first dry-run is worth one retry: podman's own error (exit
    125) with at least one real failure, and no rate limit in its stderr."""
    return (exit_code == "125" and bool(failures)
            and not any(RATE_LIMITED.search(line) for line in lines))


def retry_autoupdate():
    """(answer, status, limit) of the dry-run run once more, inside the step's
    deadline with time kept for the rest of the step. answer is None when the
    retry was skipped or failed; status says which, or is the retry's exit
    code. A failed retry is an error, never a crash."""
    left = (step_deadline() - time.time() - AFTER_RETRY_RESERVE
            - HOST_OVERHEAD - RETRY_KILL_GRACE)
    seconds = int(min(DRY_RUN_SECONDS, left))
    if seconds < RETRY_MIN_SECONDS:
        return None, "skipped: deadline", seconds
    try:
        proc = host(RETRY_AUTOUPDATE.replace("SECONDS", str(seconds)),
                    timeout=seconds + RETRY_KILL_GRACE + HOST_OVERHEAD)
    except subprocess.TimeoutExpired:
        errors.append(f"the dry-run retry timed out after {seconds} s;"
                      " the first run's answer is kept")
        return None, "timed out", seconds
    if proc.returncode != 0 or not proc.stdout:
        errors.append(f"the dry-run retry failed (ssh exit {proc.returncode}): "
                      f"{proc.stderr.decode(errors='replace').strip()[-200:] or 'no answer'};"
                      " the first run's answer is kept")
        return None, f"failed: ssh exit {proc.returncode}", seconds
    before = len(errors)
    files = safe_untar(proc.stdout, "the dry-run retry")
    if "autoupdate.exit" not in files:
        if len(errors) == before:
            errors.append("the dry-run retry gave no exit code; the first run's answer is kept")
        return None, "failed: unreadable answer", seconds
    answer = read_autoupdate(files)
    return answer, answer[1], seconds


def image_named(line, image):
    """Whether a stderr line names an image as a whole word:
    docker.io/x/r:latest is not named by docker.io/x/r:latest-alpine."""
    return bool(image) and re.search(
        r"(?<![\w./:@-])" + re.escape(image) + r"(?=:\s|[\s\"',;)]|$)", line) is not None


def named_by(line, entries):
    """The indexes of the entries a stderr line names: by container ID when it
    holds one, else by image."""
    by_id = [i for i, u in enumerate(entries)
             if (u.get("ContainerID") or "")[:12] and u["ContainerID"][:12] in line]
    return by_id or [i for i, u in enumerate(entries) if image_named(line, u.get("Image") or "")]


def unit_name(entry):
    cid = (entry.get("ContainerID") or "")[:12]
    return (entry.get("Unit") or entry.get("ContainerName") or entry.get("Image")
            or (f"container {cid}" if cid else "a container"))


def autoupdate_problems(entries, exit_code, lines, limit=DRY_RUN_SECONDS):
    """(failures, missing) of one dry-run; missing maps a unit to its local
    image. A failing unit counts once, however many lines name it. The command
    counts once more when lines that name no unit are left that no failing unit
    took as its message. A local-policy unit is missing, not failed, when every
    line that names it says its image is not known: nothing is pulled for it,
    and its build unit makes the image again."""
    failed = [u for u in entries if u.get("Updated") == "failed"]
    said = [[] for _ in failed]
    unmatched = []
    for line in lines:
        hit = named_by(line, failed)
        for i in hit:
            said[i].append(line)
        if not hit:
            unmatched.append(line)
    failures, missing = {}, {}
    took_unmatched = False
    for u, own in zip(failed, said):
        unit = unit_name(u)
        if u.get("Policy") == "local" and own and all("image not known" in line for line in own):
            missing.setdefault(unit, u.get("Image") or "unknown")
            continue
        if unit in failures:
            continue
        took_unmatched = took_unmatched or (not own and bool(unmatched))
        failures[unit] = f"{unit}: " + ("; ".join(own or unmatched[:3])[-300:]
                                       or "its update check failed")
    out = list(failures.values())
    if not entries or (exit_code != "0" and ((unmatched and not took_unmatched)
                                             or (not failures and not missing))):
        what = ("gave no answer" + (f" within {limit} s" if exit_code == "124" else f" (exit {exit_code})")
                if not entries else f"failed (exit {exit_code})")
        shown = lines if not entries else unmatched
        out.insert(0, f"podman auto-update --dry-run {what}"
                   + (": " + "; ".join(shown[:10])[-600:] if shown else ""))
    return out, missing


def previous_freshness():
    """freshness.json of the newest earlier pass that ran this step, by the
    file's mtime, as survey.pass_history orders its passes; {} when there is
    none or its file cannot be read: then nothing is known about it."""
    found = []
    for path in PASS_DIR.parent.glob("*/freshness/freshness.json"):
        if path.parent.parent.name == PASS_DIR.name:
            continue
        try:
            found.append((path.stat().st_mtime, str(path)))
        except OSError:
            continue
    if not found:
        return {}
    try:
        data = json.loads(Path(max(found)[1]).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def local_image_problems(missing, before, this_pass):
    """(failures, warnings, local_missing) for the local images not known. A
    unit missing in the previous pass too fails now, with the pass since which
    it has been missing; a newly missing one is a warning. local_missing maps
    each unit to that first pass, for the next pass to read."""
    before = before if isinstance(before, dict) else {}
    failures, warnings, since_of = [], [], {}
    for unit, image in missing.items():
        since = before.get(unit)
        if isinstance(since, str) and since:
            failures.append(f"{unit}: its local image {image} has not been known since pass"
                            f" {since}; its build unit has not made it again")
        else:
            since = this_pass
            warnings.append(f"{unit}: its local image {image} is not known;"
                            " its build unit will make the image again")
        since_of[unit] = since
    return failures, warnings, since_of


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
    """(name, tag) of an image reference; the tag is `latest` when it names none."""
    ref = ImageRef.parse(image)
    return ref.base, ref.tag_or_latest


def docker_hub(image):
    """Whether the image's registry is Docker Hub, which counts its reads."""
    name, _tag = split_ref(image)
    return "/" not in name or name.startswith("docker.io/")


def floating_lookup_cap(hub_units, hub_exact_tag_repos, gathers=1):
    """The candidate manifests one pass may read. Two passes of this size must
    fit Docker Hub's 6 h allowance together with their gathers; exhausting it
    would make `podman auto-update` itself fail and report nothing. gathers is
    the dry-runs this pass made (two when it retried); the next pass is
    counted with one."""
    spent_by_two_gathers = (gathers + 1) * hub_units + 2 * hub_exact_tag_repos
    return max(0, min(FLOATING_LOOKUP_MAX,
                      (DOCKER_HUB_PULLS_PER_6H - REGISTRY_READ_MARGIN
                       - spent_by_two_gathers) // 2))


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
    labels for images whose OCI labels do not name them. An entry that is not a
    table is a typo, not a crash: it is reported and skipped."""
    path = SRC / "marble" / "sources.toml"
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        errors.append(f"marble/sources.toml: {e}")
        return {}
    sources = {}
    for key, entry in data.items():
        if isinstance(entry, dict):
            sources[key] = entry
        else:
            errors.append(f"marble/sources.toml: [{key}] is not a table; ignored")
    return sources


def entry_of(sources, repo):
    """The source map entry for a repository, or {} for a missing or malformed one."""
    entry = (sources or {}).get(repo)
    return entry if isinstance(entry, dict) else {}


def version_of(labels, image, entry=None):
    """The image's version: org.opencontainers.image.version, then a label the
    source map names, then the tag when it carries a version."""
    labels = labels or {}
    entry = entry if isinstance(entry, dict) else {}
    for key in (VERSION_LABEL, entry.get("version_label")):
        if key and labels.get(key):
            return str(labels[key]).strip()
    _repo, tag = split_ref(image)
    if tag not in CHANNEL_TAGS and re.search(r"\d", tag):
        return tag
    return None


def source_of(image, labels, entry=None):
    """The release feed of an image: its OCI source label, then the source map."""
    labels = labels or {}
    entry = entry if isinstance(entry, dict) else {}
    return repo_of(labels.get(SOURCE_LABEL)) or repo_of(entry.get("source"))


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
    entry = entry if isinstance(entry, dict) else {}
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
    """This pass's digest cache. A sibling pass's cache is deliberately not
    read: its answer can be hours old and would be reported as the current
    candidate, hiding a release published since."""
    cache = {"refs": {}, "images": {}}
    try:
        data = json.loads((PASS_DIR / "freshness" / "image-cache.json").read_text())
    except (OSError, ValueError):
        return cache
    if not isinstance(data, dict):
        return cache
    for key in ("refs", "images"):
        for name, value in (data.get(key) or {}).items():
            cache[key][name] = value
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
    return {"digest": ref.get("digest"), "labels": data.get("labels") or {},
            "checked": ref.get("checked")}


def cached_at(cache, image):
    """When an image was last looked up; the epoch when it never was, so that
    the least recently covered images sort first."""
    return parse_time(cached_stamp(cache, image)) or datetime.min.replace(tzinfo=timezone.utc)


def cached_stamp(cache, image):
    """The ISO time of an image's last successful lookup, or None."""
    ref = (cache.get("refs") or {}).get(image) or {}
    return ref.get("checked") if parse_time(ref.get("checked")) else None


def inspect_candidates(refs):
    """Manifest and config labels of each candidate image, one read each. The
    inspects run in parallel, each bounded at 10 s, and the call at most 90 s,
    so a slow registry cannot push the step past STEP_TIMEOUT (270 s)."""
    if not refs:
        return {}
    try:
        proc = host(with_args(INSPECT, refs),
                    timeout=min(60 + 15 * len(refs), 90))
    except subprocess.TimeoutExpired:
        errors.append("the registry lookups ran out of time")
        return {}
    if proc.returncode != 0:
        errors.append(f"the registry lookups exited {proc.returncode}: "
                      f"{proc.stderr.decode(errors='replace').strip()[-200:]}")
        return {}
    files = safe_untar(proc.stdout, "the registry lookups") if proc.stdout else {}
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


def floating_updates(pending, containers, images, sources, exact_tag_repos=(), gathers=1):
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
    stamp = now.isoformat(timespec="seconds")
    cache = load_cache()
    fetched, needed = {}, []
    for image in wanted:
        hit = cached_image(cache, image, now)
        if hit is None:
            needed.append(image)
        else:
            fetched[image] = hit
    # Coverage rotates: the images looked up least recently go first, so a pass
    # that cannot afford every lookup does not starve the same tail each time.
    needed.sort(key=lambda image: cached_at(cache, image))
    cap = floating_lookup_cap(sum(1 for image in wanted if docker_hub(image)),
                              sum(1 for repo in exact_tag_repos if docker_hub(repo)),
                              gathers)
    held_back = needed[cap:]
    needed = needed[:cap]
    if held_back:
        errors.append("registry lookups held back by the Docker Hub allowance: "
                      + ", ".join(held_back))
    for image, data in inspect_candidates(needed).items():
        digest = data.get("Digest") or ""
        labels = data.get("Labels") or {}
        fetched[image] = {"digest": digest, "labels": labels, "checked": stamp}
        if digest:
            cache.setdefault("images", {})[digest] = {"labels": labels}
            cache.setdefault("refs", {})[image] = {"digest": digest, "checked": stamp}
    save_cache(cache)

    floating = []
    notes_releases = []
    for image, units in wanted.items():
        repo, _tag = split_ref(image)
        entry = entry_of(sources, repo)
        info = fetched.get(image) or {}
        candidate_labels = info.get("labels") or {}
        # A lookup this pass is stamped now; a held-back or failed one keeps the
        # age of its last answer (or says it has none), so the reader sees it.
        checked = stamp if image in needed else (cached_stamp(cache, image) or "unknown")
        for unit in units:
            local = local_of(unit, image)
            running_labels = (local.get("Config") or {}).get("Labels") or {}
            running = version_of(running_labels, image, entry) or "unknown"
            if image in held_back:
                source = source_of(image, candidate_labels or running_labels, entry)
                floating.append({"unit": unit, "image": image, "running": running,
                                 "candidate": "unknown", "digest": "unknown",
                                 "running_digest": running_digest(repo, local) or "unknown",
                                 "source": source or "unknown", "notes": "held-back",
                                 "checked": checked,
                                 "notes_path": "freshness/release-notes.md", "notes_urls": []})
                continue
            candidate = version_of(candidate_labels, image, entry) or "unknown"
            source = source_of(image, candidate_labels or running_labels, entry)
            releases, state = release_notes_between(source, running, candidate, entry)
            floating.append({"unit": unit, "image": image, "running": running,
                             "candidate": candidate, "digest": info.get("digest") or "unknown",
                             "running_digest": running_digest(repo, local) or "unknown",
                             "source": source or "unknown", "notes": state,
                             "checked": checked,
                             "notes_path": "freshness/release-notes.md",
                             "notes_urls": [r["url"] for r in releases if r.get("url")],
                             # Match a citation to this image's own upstream notes, not
                             # another section of the combined untrusted markdown.
                             "breaking_lines": [line.strip()[:500] for r in releases
                                                for line in (r.get("notes") or "").splitlines()
                                                if re.search(r"\b(breaking|incompatible|removes?|drops?)\b",
                                                             line, re.I)][:40]})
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
    """(image tag, build context, file) of each [Build] section in the bundle."""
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
            elif key == "File":
                name = value.strip()
                while name.startswith("./"):
                    name = name[2:]
                current["file"] = name
    if in_build and current.get("tag"):
        units.append(current)
    return units


# A local build context in the host checkout. A path under marble/ is counted
# in Marble's own clone (SRC), any other in the state clone (ADR-0015: one
# clone until step 6).
HOST_CHECKOUT = "/var/home/worldofgeese/openclaw-config"
# A git build context: https://<forgejo>/<owner>/<repo>[.git][#<ref>[:<dir>]].
GIT_CONTEXT = re.compile(r"https://([\w.-]+)/([\w.-]+)/([\w.-]+?)(?:\.git)?"
                         r"(?:#([\w./-]+)(?::([\w./-]+))?)?$")


def commit_date(commit):
    for stamp in (commit.get("created"),
                  (((commit.get("commit") or {}).get("committer") or {}).get("date")),
                  (((commit.get("commit") or {}).get("author") or {}).get("date"))):
        when = parse_time(stamp)
        if when:
            return when
    return None


def commits_since(context, since, file=None):
    """Commits on a build context since a time: a Forgejo or GitHub URL (with an
    optional `#<ref>:<dir>`, counting only that directory), or a local path
    inside the host checkout."""
    m = GIT_CONTEXT.match(context)
    if m and m.group(1) == "paphos.hound-celsius.ts.net":
        owner, repo, branch, sub = m.group(2), m.group(3), m.group(4) or "main", m.group(5)
        cutoff = parse_time(since)
        count, page = 0, 1
        try:
            while True:
                path = (f"/repos/{owner}/{repo}/commits?sha={quote(branch)}&since={quote(since)}"
                        + (f"&path={quote(sub)}" if sub else "")
                        + f"&limit=50&page={page}&stat=false&verification=false&files=false")
                commits, _headers = _common._request(_common.FORGEJO_API + path, _common.FORGEJO_TOKEN)
                commits = commits or []
                older = False
                for commit in commits:
                    when = commit_date(commit)
                    if cutoff is not None and (when is None or when < cutoff):
                        older = True
                        break
                    count += 1
                if older or len(commits) < 50:
                    return count, context
                page += 1
        except (HTTPError, URLError, OSError) as e:
            errors.append(f"commits of {context}: {e}")
            return None, context
    if context == HOST_CHECKOUT or context.startswith(HOST_CHECKOUT + "/"):
        sub = context[len(HOST_CHECKOUT):].lstrip("/") or "."
        clone = SRC if lanes.lane(sub) == lanes.MARBLE else CLONE
        target = file if context == HOST_CHECKOUT and file else sub
        out = subprocess.run(["git", "-C", str(clone), "rev-list", "--count", f"--since={since}",
                              "origin/main", "--", target], capture_output=True, text=True)
        if out.returncode != 0:
            errors.append(f"commits of {context}: {out.stderr.strip()[-200:]}")
            return None, context
        name = "marble" if clone is SRC and SRC != CLONE else "openclaw-config"
        return int(out.stdout.strip() or 0), f"{name}/{sub}"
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
    text = (SRC / "marble" / "Containerfile").read_text()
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
        lock = json.loads((SRC / "marble" / "city" / "skills-lock.json").read_text())["skills"]
    except (OSError, ValueError, KeyError) as e:
        errors.append(f"marble/city/skills-lock.json: {e}")
        lock = {}
    for name, pin in sorted(lock.items()):
        skill = SRC / "marble" / "city" / ".agents" / "skills" / name / "SKILL.md"
        try:
            current = re.search(r'^\s+version: "?([\w.-]+)"?$', skill.read_text(), re.M).group(1)
        except (OSError, AttributeError) as e:
            errors.append(f"the version of the skill {name}: {e}")
            continue
        source = pin.get("source") if isinstance(pin, dict) else None
        if not source:
            errors.append(f"marble/city/skills-lock.json: the skill {name} names no source")
            continue
        releases = skipped_releases(source, current)
        out.append({"tool": f"skill {name}", "repo": f"github.com/{source}", "current": current,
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



def maybe_digest_release_notes(notes_text: str, out_dir: Path, adapter=None) -> Path | None:
    """When release-notes.md is large (>4000 chars), produce a concise medium-tier
    (Cohere / Cloudflare Workers AI) digest in freshness/release-notes-digest.md."""
    if len(notes_text) <= 4000:
        return None
    try:
        assets_dir = Path(__file__).resolve().parent.parent
        if str(assets_dir) not in sys.path:
            sys.path.insert(0, str(assets_dir))
        from marble_core.adapters.omniroute import OmniRouteInferenceAdapter
        from marble_core.app.tiered_complete import summarize_release_notes
        client = adapter or OmniRouteInferenceAdapter.from_city_config()
        if client is None:
            return None
        res = summarize_release_notes(client, notes_text[:28000])
        if res and res.text.strip():
            digest_path = out_dir / "release-notes-digest.md"
            digest_path.write_text(
                f"<!-- tier={res.tier_used} model={res.model_served} latency_ms={res.latency_ms} -->\n"
                + res.text.strip()
                + "\n"
            )
            return digest_path
    except Exception as e:  # noqa: BLE001 - the digest is optional; the notes stay
        print(f"freshness: no release-note digest ({type(e).__name__}: {str(e)[:200]})", file=sys.stderr)
        return None
    return None


def render_release_notes(releases):
    """release-notes.md for classify. Our heading and URL stay outside; each release's
    notes, written by whoever controls that upstream repo, sit in an untrusted block."""
    notes = [f"## {r['repo']} {r['tag']} ({(r['published'] or '')[:10]})\n\n{r['url']}\n\n"
             + _common.untrusted_block(f"the {r['repo']} {r['tag']} release notes",
                                       r["notes"].strip())
             for r in releases]
    return "\n".join(notes) or "No skipped releases.\n"


def main():
    try:
        proc = host(GATHER, timeout=200)
    except subprocess.TimeoutExpired:
        done("fail", "Freshness failed: the host query ran out of time.")
    if proc.returncode != 0:
        done("fail", f"Freshness failed: the host query exited {proc.returncode}: "
                     f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    files = safe_untar(proc.stdout, "the host query")
    if "containers.json" not in files or "images.json" not in files:
        done("fail", "Freshness failed: the host query gave no readable container list: "
                     + (errors[-1] if errors else "no answer"))
    try:
        containers = json.loads(files["containers.json"] or "[]")
        images = {i["Id"]: i for i in json.loads(files["images.json"] or "[]")}
        if not isinstance(containers, list):
            raise ValueError("the container list is not a list")
    except (ValueError, TypeError, KeyError) as e:
        done("fail", f"Freshness failed: podman's container or image list was not readable: {e}",
             transient=True)
    autoupdate, au_exit, au_lines = read_autoupdate(files)
    au_exits, au_limit, gathers, first_err = [au_exit], DRY_RUN_SECONDS, 1, None
    # Exit 125 is podman's own error, often one container's: run it once more,
    # but only when it failed for real and not on the registry's rate limit.
    if retry_wanted(au_exit, autoupdate_problems(autoupdate, au_exit, au_lines)[0], au_lines):
        again, status, seconds = retry_autoupdate()
        au_exits.append(status)
        if status != "skipped: deadline":
            gathers, first_err = 2, au_lines
        # A retry with no entries keeps the first run's answer.
        if again is not None and again[0]:
            (autoupdate, au_exit, au_lines), au_limit = again, seconds
    au_failures, missing = autoupdate_problems(autoupdate, au_exit, au_lines, au_limit)
    still_missing, warnings, local_missing = local_image_problems(
        missing, previous_freshness().get("local_missing"), _common.PASS)
    errors[0:0] = au_failures + still_missing

    pending = [u for u in autoupdate if u.get("Updated") == "pending"]
    failed_checks = [u for u in autoupdate if u.get("Updated") == "failed"]

    # Exact tags: registry images whose tag carries a version instead of floating.
    exact_tags = {}
    for c in containers:
        image = c["Image"]
        if ImageRef.parse(image).is_local:
            continue
        name, tag = split_ref(image)
        if tag in CHANNEL_TAGS or not re.search(r"\d", tag):
            continue
        info = images.get(c["ImageID"]) or {}
        exact_tags.setdefault(image, {"image": image, "repo": name, "tag": tag, "containers": [],
                                     "labels": (info.get("Config") or {}).get("Labels") or {}})
        exact_tags[image]["containers"].append(c["Names"][0])

    # Holds: the one pin outside a database, and its lift condition (ticket
    # home-manager-832c.6.3). The unit map says which unit and image a hold
    # names; the checkout carries the comment above the Image= it holds. A
    # release lift needs that image's tags, so its repository joins the list
    # below even when the unit floats.
    held = holds.read(PASS_DIR / "units.json", CLONE, factory_root=SRC)
    if held and not (PASS_DIR / "units.json").exists():
        errors.append("holds: no units.json, so no hold's unit was checked against the map")
    repos = sorted({p["repo"] for p in exact_tags.values()}
                   | set(holds.repos_needed(held)))
    tags = {}
    if repos:
        try:
            listed = host(with_args(LIST_TAGS, repos), timeout=200)
        except subprocess.TimeoutExpired:
            errors.append("the tag lists ran out of time")
            listed = None
        lf = safe_untar(listed.stdout, "the tag lists") if listed and listed.stdout else {}
        for key, repo in ((k, v) for k, v in lf.items() if k.endswith(".repo")):
            stem = key[:-5]
            try:
                tags[repo] = json.loads(lf.get(f"{stem}.json") or "")["Tags"]
            except (ValueError, KeyError, TypeError):
                errors.append(f"tags of {repo}: {lf.get(f'{stem}.err', '').strip()[-200:] or 'no answer'}")
    releases = []
    for p in exact_tags.values():
        p["newer"] = newer(p["tag"], tags.get(p["repo"], []))
        p["latest"] = p["newer"][-1] if p["newer"] else None
        repo = github_repo(p["repo"], p["labels"])
        if p["latest"] and repo:
            p["skipped"] = skipped_releases(repo, p["tag"], p["latest"])
            releases += p["skipped"]
        del p["labels"]
    # A hold lifts when its issue closes or its release exists. Every lookup is
    # read-only, and a failure is unknown, never met: an API that is down never
    # lifts a hold.
    holds.evaluate_all(held, issues=holds.lookup_issues(held), tags=tags)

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
        count, source = (commits_since(unit.get("context", ""), when, unit.get("file"))
                         if when else (None, unit.get("context")))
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

    floating, floating_notes = floating_updates(pending, containers, images, load_sources(), repos,
                                                gathers)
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
              "autoupdate_exits": au_exits, "warnings": warnings,
              "local_missing": local_missing,
              **({"autoupdate_first_err": first_err} if first_err is not None else {}),
              "floating": floating,
              "exact_tags": sorted(exact_tags.values(), key=lambda p: p["image"]),
              "holds": held,
              "local_builds": local, "unsourced_local_images": unsourced,
              "marble_tools": tools, "errors": errors}
    out = PASS_DIR / "freshness"
    out.mkdir(parents=True, exist_ok=True)
    (out / "freshness.json").write_text(json.dumps(report, indent=1) + "\n")
    rendered_notes = render_release_notes(releases)
    (out / "release-notes.md").write_text(rendered_notes)
    maybe_digest_release_notes(rendered_notes, out)

    lines = [(f"Registry images: {len(pending)} of {len(autoupdate)} have a newer digest"
              + (": " + ", ".join(u.get("ContainerName") or u["Unit"] for u in pending) if pending else "")
              + "." + (f" {len(failed_checks)} were not checked: "
                       + ", ".join(u.get("ContainerName") or u["Unit"] for u in failed_checks) + "."
                       if failed_checks else ""))
             if autoupdate else "Registry images: not checked. See the failed lookups."]
    behind = [p for p in exact_tags.values() if p["latest"]]
    lines.append(f"Exact tags: {len(behind)} of {len(exact_tags)} have newer releases"
                 + (": " + "; ".join(f"{p['image']} → {p['latest']} ({len(p['newer'])} newer)"
                                     for p in behind)
                    + ". Move each to a floating tag or record a hold." if behind else "."))
    if held:
        met = [h for h in held if h.get("condition") == "met"]
        lines.append(holds.summary(held)
                     + (" Ready to lift: " + "; ".join(f"{h['unit']} ({holds.lift_text(h)})"
                                                       for h in met) + "." if met else "")
                     + " " + "; ".join(f"{h['unit']} held below {h['cap']}: "
                                       f"{h.get('reason') or 'no reason recorded'}"
                                       f" (lift {h.get('lift') or 'issue'}, {h.get('condition')})"
                                       for h in held) + ".")
    if not floating:
        floating_line = "none pending." if autoupdate else "not checked. See the failed lookups."
    else:
        label_less = [f for f in floating
                      if "unknown" in (f["running"], f["candidate"]) and f["notes"] != "held-back"]
        held_back = [f for f in floating if f["notes"] == "held-back"]
        floating_line = (f"{len(floating)} pending: " + "; ".join(
            f"{f['unit']} {f['image']} {f['running']} -> {f['candidate']} "
            f"(digest {(f['digest'] or 'unknown')[:19]}, notes {f['notes']})" for f in floating) + "."
            + (f" {len(label_less)} of {len(floating)} have no version label or source-map"
               " entry, so their versions and notes are unknown: unknown does not mean up to"
               " date." if label_less else "")
            + (f" {len(held_back)} more have no notes: the registry allowance held their lookup"
               " back." if held_back else ""))
    lines.append("Floating updates: " + floating_line)
    lines.append("Local builds: " + "; ".join(
        f"{b['image']} {b['commits_behind'] if b['commits_behind'] is not None else '?'} commits "
        f"since its build" for b in local) + "."
        + (f" No build source on record: {', '.join(unsourced)}." if unsourced else ""))
    lines.append("Marble's tools: " + "; ".join(
        f"{t['tool']} {t['current']}" + (f" → {t['latest']}" if t["latest"] else " (newest)")
        for t in tools) + ".")
    lines.append(f"{len(releases)} skipped releases, notes in {out}/release-notes.md.")
    if warnings:
        lines.append(f"{len(warnings)} warnings: " + "; ".join(warnings)[:600])
    if errors:
        lines.append(f"{len(errors)} lookups failed: " + "; ".join(errors)[:600])
    metadata = {"marble.pending_digests": len(pending), "marble.newer_tags": len(behind),
                "marble.skipped_releases": len(releases),
                "marble.floating_updates": len(floating),
                "marble.floating_notes_unknown": sum(
                    1 for f in floating if f["notes"] not in ("ok", "changelog", "none")),
                "marble.holds": len(held),
                "marble.holds_liftable": sum(1 for h in held if h.get("condition") == "met"),
                "marble.freshness_errors": len(errors),
                "marble.freshness_warnings": len(warnings)}
    done("pass", "\n".join(lines), metadata)


if __name__ == "__main__":
    main()
