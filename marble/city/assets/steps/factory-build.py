#!/usr/bin/env python3
"""Build the factory's next image (spec: Forgejo issue #27, "Upgrading the
factory"; built in issue #34). The first of the post-update pass's two factory
steps; factory-upgrade rehearses the image and ships it.

1. Raises each tool that marble/Containerfile pins from a GitHub release to its
   newest release, as this pass's freshness step lists them, with the SHA-256
   the release publishes for the asset. A `# marble-hold: <tool> <N` line in
   the Containerfile keeps that tool below major N; the line names the
   upstream issue that lifts the hold.
2. Bumps the factory's tag in openclaw.quadlets (the build and the container)
   to <gc version>-<build date>, with .2, .3 and so on when an image already
   has that tag: a build never writes into an existing tag, so never into the
   one the live container uses.
3. Commits both in the clone as Marble, with `Marble-Change: <pass>/upgrade`,
   and doesn't push.
4. Builds the image on loving-kypris from that commit into the new tag.
Two lanes (ADR-0015 step 5), dormant until step 6: once Marble's clone is not
the state clone, step 3 makes two commits. Commit A holds the Marble-lane files
(the Containerfile and the skills) in a worktree of Marble's clone, commit B
the tag bump in openclaw.quadlets in a worktree of the state clone. With
nothing to change in the Marble files there is no A, and the image is built
from Marble's main. Step 4 builds from `git archive <A> marble`.

It skips a pre-update pass, and a pass with no newer release and no commit to
the image's files since the live image was built. The new image is recorded in
factory.json in the pass directory.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, PASS_DIR, HTTPError, URLError, done, github, host  # noqa: E402
import native_worktree as wt  # noqa: E402

from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
from marble_core.adapters.state_repo import MARBLE_SRC, lanes_split, same_clone  # noqa: E402
CLONE = Path(STATE_REPO.clone)
# Marble's own clone when it is not the state clone (ADR-0015 step 6), else None.
MARBLE_CLONE = None if same_clone(MARBLE_SRC, CLONE) else Path(MARBLE_SRC)
WORKTREE_BEAD = f"{PASS}/upgrade"
# Commit A's worktree, when Marble's clone is not the state clone (ADR-0015).
MARBLE_WORKTREE_BEAD = wt.marble_lane_bead(WORKTREE_BEAD)
CONTAINERFILE = "marble/Containerfile"
BUNDLE = "openclaw.quadlets"
REPO_NAME = "localhost/marble"
# The files the image copies in; city config is applied, not built in.
IMAGE_FILES = [CONTAINERFILE, "marble/entrypoint.sh", "marble/supervisor.toml", "marble/known_hosts",
               "marble/ssh_config", "marble/gh", "marble/sharp-search-mcp"]
BUILD_TIMEOUT = 240


WORKTREE = CLONE


def git_at(tree, *args):
    """git in tree, failing loudly."""
    proc = subprocess.run(["git", "-C", str(tree), *args], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def git(*args):
    """git in the state side's worktree (the only one until ADR-0015 step 6)."""
    return git_at(WORKTREE, *args)


# The Marble side's own worktree, once Marble's clone is a repository of its
# own; None while it is the state side's worktree.
MARBLE_WORKTREE = None


def marble_git(*args):
    """git in the Marble side's worktree."""
    return git(*args) if MARBLE_WORKTREE is None else git_at(MARBLE_WORKTREE, *args)


def split():
    """True when Marble's clone is a repository of its own (ADR-0015 step 6):
    only then are there two commits and two worktrees."""
    return MARBLE_CLONE is not None and lanes_split(str(CLONE), str(MARBLE_CLONE))


def commit_a(add_paths, message):
    """Commit A, the Marble-lane files, in the Marble side's worktree:
    (its sha, True), or (that worktree's HEAD, False) when the files did not
    change and the image is built from Marble's main as it is."""
    marble_git("add", "--", *add_paths)
    if not marble_git("diff", "--cached", "--name-only"):
        return marble_git("rev-parse", "HEAD"), False
    marble_git("commit", "-q", "-m", message, "-m", f"Marble-Change: {PASS}/upgrade")
    return marble_git("rev-parse", "HEAD"), True


def cleanup(receipts):
    """Remove the worktrees of a build that shipped nothing: (pending, why
    pending, the first failure_reason native cleanup gave)."""
    pending, why, failure = False, "", ""
    for bead, receipt, repo in receipts:
        cleaned = wt.cleanup(bead, receipt=receipt, repo=repo)
        failure = failure or cleaned.get("failure_reason") or ""
        if cleaned.get("cleanup") != "done":
            pending = True
            why = why or cleaned.get("failure_reason") or cleaned.get("cleanup_error") or "refused"
    return pending, why, failure


def numbers(tag):
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def on_host(script, timeout=90):
    proc = host(script, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{script.split()[0]} on the host failed: "
                           f"{(proc.stdout + proc.stderr).decode(errors='replace').strip()[-300:]}")
    return proc.stdout.decode(errors="replace").strip()


EDGE_REPO = "gastownhall/gascity"
EDGE_ASSET = "gascity_edge_linux_amd64.tar.gz"


def edge_bump(text):
    """Resolve the gascity rolling edge release and verify its GitHub API SHA-256 digest.

    Returns None if the Containerfile does not track the rolling edge asset.
    Raises RuntimeError (refusing the build) if the GitHub API digest or commit is
    missing, malformed, or inconsistent.
    """
    if EDGE_ASSET not in text:
        return None
    cur_commit = (re.search(r"^ARG GC_COMMIT=([0-9a-f]{40})$", text, re.M) or [None, ""])[1]
    cur_sha = (re.search(r"^ARG GC_SHA256=([0-9a-f]{64})$", text, re.M) or [None, ""])[1]
    release = github(f"/repos/{EDGE_REPO}/releases/tags/edge") or {}
    assets = release.get("assets") or []
    asset = next((a for a in assets if a.get("name") == EDGE_ASSET), None)
    if not asset:
        raise RuntimeError(f"gascity edge release has no {EDGE_ASSET} asset; refusing build")
    digest = asset.get("digest") or ""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError(f"gascity edge release digest for {EDGE_ASSET} is missing or invalid ({digest!r}); refusing build")
    sha = digest.split(":", 1)[1]

    ref = github(f"/repos/{EDGE_REPO}/git/ref/tags/edge") or {}
    commit = (ref.get("object") or {}).get("sha") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError(f"gascity edge tag commit is missing or invalid ({commit!r}); refusing build")
    body_match = re.search(r"@\s*([0-9a-f]{40})\b", release.get("body") or "")
    if body_match and body_match.group(1) != commit:
        raise RuntimeError(
            f"gascity edge tag commit {commit} disagrees with release body {body_match.group(1)}; refusing build"
        )
    return {
        "old_commit": cur_commit,
        "commit": commit,
        "old_sha": cur_sha,
        "sha": sha,
        "changed": commit != cur_commit or sha != cur_sha,
    }



FJ_CODEBERG_API = "https://codeberg.org/api/v1/repos/forgejo-contrib/forgejo-cli/releases/latest"
FJ_ASSET = "forgejo-cli-x86_64-linux.tar.gz"
SIMPLE_ENGLISH_LOCK = "marble/city/skills-lock.json"
SIMPLE_ENGLISH_SKILL = "marble/city/.agents/skills/simple-english/SKILL.md"


def _fetch_bytes(url, timeout=60):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "marble-factory"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fj_bump(text):
    """Return ('FJ', current, latest, sha256) if Codeberg has a newer fj release, else None."""
    import hashlib
    m = re.search(r"^ARG FJ_VERSION=(\S+)$", text, re.M)
    if not m:
        return None
    current = m.group(1)
    try:
        rel = json.loads(_fetch_bytes(FJ_CODEBERG_API, timeout=30).decode("utf-8"))
    except (HTTPError, URLError, OSError, ValueError):
        return None
    tag = (rel.get("tag_name") or "").strip()
    latest = tag.lstrip("v")
    if not latest or latest == current:
        return None
    assets = rel.get("assets") or []
    asset = next((a for a in assets if a.get("name") == FJ_ASSET), None)
    if not asset or not asset.get("browser_download_url"):
        return None
    try:
        blob = _fetch_bytes(asset["browser_download_url"], timeout=120)
    except (HTTPError, URLError, OSError):
        return None
    # Codeberg publishes no checksum for forgejo-cli's assets, so the pin is the
    # digest of this download (trust on first use over HTTPS). It is at least
    # the asset the release lists, and a tarball that holds an fj binary.
    if asset.get("size") not in (None, len(blob)) or not _holds_fj(blob):
        return None
    sha = hashlib.sha256(blob).hexdigest()
    return ("FJ", current, latest, sha)


def _holds_fj(blob):
    import io
    import tarfile
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            return any(m.isfile() and m.name.rsplit("/", 1)[-1] == "fj" for m in tar.getmembers())
    except (tarfile.TarError, OSError, EOFError):
        return False


def simple_english_bump(root):
    """Update marble/city/skills-lock.json + installed SKILL.md files when a
    skill's upstream publishes a new release. A skill is prompt text every agent
    reads, so it moves only to a release its author tagged, never to the tip of
    main; a repository with no release is left where it is.
    Returns (old_ref, new_ref) for simple-english if it moved (or the first moved skill), else None."""
    import hashlib
    lock_path = Path(root) / SIMPLE_ENGLISH_LOCK
    if not lock_path.exists():
        return None
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    moved = None
    changed = False
    for name, entry in (lock.get("skills") or {}).items():
        if not isinstance(entry, dict):
            continue
        source = entry.get("source")
        cur_ref = entry.get("ref")
        rel_path = entry.get("skillPath") or "SKILL.md"
        skill_path = Path(root) / "marble" / "city" / ".agents" / "skills" / name / "SKILL.md"
        if not source or not cur_ref or not skill_path.exists():
            continue
        try:
            release = github(f"/repos/{source}/releases/latest") or {}
            tag = (release.get("tag_name") or "").strip()
            if not tag or release.get("draft") or release.get("prerelease"):
                continue
            commit = github(f"/repos/{source}/commits/{tag}") or {}
            new_ref = (commit.get("sha") or "").strip()
            if not re.fullmatch(r"[0-9a-f]{40}", new_ref) or new_ref == cur_ref:
                continue
            raw_url = f"https://raw.githubusercontent.com/{source}/{new_ref}/{rel_path}"
            content = _fetch_bytes(raw_url, timeout=30)
            digest = hashlib.sha256(content).hexdigest()
            skill_path.write_bytes(content)
            entry["ref"] = new_ref
            entry["release"] = tag
            entry["computedHash"] = digest
            changed = True
            if moved is None or name == "simple-english":
                moved = (cur_ref, new_ref)
        except (HTTPError, URLError, OSError, ValueError):
            continue
    if changed:
        lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return moved


# gc refuses a bd whose command tree matches none of the inventories it pins
# (internal/bdflags/inventory/bd-<version>.json at its commit): bd 1.4.1 came out
# hours before gc vetted it, and pass gcg-515073's rehearsal failed gc doctor's
# bd-command-inventory check. So bd moves only to a release the gc being built vets.
GC_REPO = "gastownhall/gascity"
BD_INVENTORY = "internal/bdflags/inventory/bd-{version}.json"


def bd_vetted(version, gc_commit):
    """Whether the gc build at `gc_commit` pins an inventory for bd `version`:
    True, False, or None when it cannot be told (no commit, API down)."""
    if not re.fullmatch(r"[0-9a-f]{40}", gc_commit or ""):
        return None
    try:
        github(f"/repos/{GC_REPO}/contents/{BD_INVENTORY.format(version=version)}?ref={gc_commit}")
        return True
    except HTTPError as e:
        return False if e.code == 404 else None
    except (URLError, OSError):
        return None


def bumps(text, tools, gc_commit=None):
    """[(VAR, current, new, sha256)] for every pin with a newer allowed release; notes for the rest.
    bd only moves to a release the gc at `gc_commit` (default: the pinned GC_COMMIT) vets."""
    pins = dict(re.findall(r"^ARG (\w+)_VERSION=(\S+)$", text, re.M))
    if gc_commit is None:
        m = re.search(r"^ARG GC_COMMIT=([0-9a-f]{40})$", text, re.M)
        gc_commit = m.group(1) if m else ""
    holds = {t.lower(): int(n) for t, n in re.findall(r"^# marble-hold: (\S+) <(\d+)\b", text, re.M)}
    latest = {t["tool"]: t.get("skipped") or [] for t in tools}
    out, notes = [], []
    for repo, var, asset in re.findall(
            r'https://github\.com/([\w.-]+/[\w.-]+)/releases/download/v\$\{(\w+)_VERSION\}/([^"\s]+)"', text):
        tool, current = var.lower(), pins.get(var)
        cap = holds.get(tool)
        allowed = [r["tag"] for r in latest.get(tool, [])
                   if numbers(r["tag"]) > numbers(current) and (cap is None or numbers(r["tag"])[0] < cap)]
        if cap is not None and len(allowed) < len(latest.get(tool, [])):
            notes.append(f"{tool} held below {cap} (marble-hold in {CONTAINERFILE})")
        if tool == "bd":
            vetted = []
            for t in sorted(allowed, key=numbers, reverse=True):
                ok = bd_vetted(t.lstrip("v"), gc_commit)
                if ok:
                    vetted.append(t)
                    break
                why = "has no inventory for it" if ok is False else "cannot be asked whether it vets it"
                notes.append(f"bd {t.lstrip('v')}: gc {gc_commit[:7] or '(no commit)'} {why}, "
                             "and gc refuses a bd it has not vetted")
            allowed = vetted
        if not allowed:
            continue
        tag = max(allowed, key=numbers)
        version = tag.lstrip("v")
        name = asset.replace(f"${{{var}_VERSION}}", version)
        try:
            release = github(f"/repos/{repo}/releases/tags/{tag}") or {}
        except (HTTPError, URLError, OSError) as e:
            notes.append(f"{tool} {version}: cannot read its release ({e})")
            continue
        digest = next((a.get("digest") or "" for a in release.get("assets") or [] if a.get("name") == name), "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            notes.append(f"{tool} {version}: the release publishes no SHA-256 for {name}")
            continue
        out.append((var, current, version, digest.split(":", 1)[1]))
    return out, notes


def main():
    if os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_KIND", "post-update") != "post-update":
        done("skipped", "Only the post-update pass builds the factory's next image.")
    try:
        tools = json.loads((PASS_DIR / "freshness" / "freshness.json").read_text())["marble_tools"]
    except (OSError, ValueError, KeyError) as e:
        done("fail", f"No freshness reading of the factory's tools: {e}")
    try:
        live = on_host("podman inspect marble --format '{{.ImageName}}|{{.Created}}' </dev/null")
        live_image, created = live.split("|", 1)
        subprocess.run(["git", "-C", str(CLONE), "fetch", "-q", "origin"],
                       capture_output=True, text=True, timeout=120, check=True)
        receipt = wt.worktree_for(WORKTREE_BEAD, repo=CLONE)
        root = Path(receipt["path"])
        globals()["WORKTREE"] = root
        receipts = [(WORKTREE_BEAD, receipt, CLONE)]
        mroot = root  # the Marble side's worktree: the same one until the split
        if split():
            subprocess.run(["git", "-C", str(MARBLE_CLONE), "fetch", "-q", "origin"],
                           capture_output=True, text=True, timeout=120, check=True)
            marble_receipt = wt.worktree_for(MARBLE_WORKTREE_BEAD, repo=MARBLE_CLONE)
            mroot = Path(marble_receipt["path"])
            globals()["MARBLE_WORKTREE"] = mroot
            receipts.append((MARBLE_WORKTREE_BEAD, marble_receipt, MARBLE_CLONE))
        text = (mroot / CONTAINERFILE).read_text()
        bundle = (root / BUNDLE).read_text()
        if bundle.count(f"={live_image}\n") != 2:
            done("fail", f"{BUNDLE} does not name the live image {live_image} in the factory's build and "
                         "container: the bundle and the running factory disagree.")
        changed = marble_git("log", "--format=%h", f"--since={created[:19].replace(' ', 'T')}", "origin/main", "--",
                      *IMAGE_FILES).split()
        edge = edge_bump(text)
        pinned_gc = re.search(r"^ARG GC_COMMIT=([0-9a-f]{40})$", text, re.M)
        raised, notes = bumps(text, tools, gc_commit=(edge["commit"] if edge and edge["changed"]
                                                      else (pinned_gc.group(1) if pinned_gc else "")))
        fj_b = fj_bump(text)
        if fj_b:
            raised.append(fj_b)
        se_bump = simple_english_bump(mroot)
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as e:
        done("fail", f"Cannot read the factory's image and pins: {e}")
    edge_changed = bool(edge and edge["changed"])
    if not raised and not changed and not edge_changed and not se_bump:
        done("skipped", "The factory's image is current: no newer release of its tools"
             + (f" ({'; '.join(notes)})" if notes else "") + ", and its files did not change since the build.")

    if edge_changed:
        text = re.sub(r"^ARG GC_COMMIT=\S+$", f"ARG GC_COMMIT={edge['commit']}", text, flags=re.M)
        text = re.sub(r"^ARG GC_SHA256=\S+$", f"ARG GC_SHA256={edge['sha']}", text, flags=re.M)
    for var, _current, version, sha in raised:
        text = re.sub(rf"^ARG {var}_VERSION=\S+$", f"ARG {var}_VERSION={version}", text, flags=re.M)
        text = re.sub(rf"^ARG {var}_SHA256=\S+$", f"ARG {var}_SHA256={sha}", text, flags=re.M)
    gc_version_match = re.search(r"^ARG GC_VERSION=(\S+)$", text, re.M)
    if not gc_version_match:
        done("fail", f"The factory's {CONTAINERFILE} has no ARG GC_VERSION line, so its image cannot be named.")
    gc_version = gc_version_match.group(1)
    gc_commit_match = re.search(r"^ARG GC_COMMIT=([0-9a-f]{40})$", text, re.M)
    gc_commit = gc_commit_match.group(1) if gc_commit_match else ""
    tag_prefix = f"edge-{gc_commit[:7]}" if gc_version == "edge" and gc_commit else gc_version
    base = f"{REPO_NAME}:{tag_prefix}-{datetime.now(timezone.utc):%Y%m%d}"
    try:
        tag, n = base, 1
        while host(f"podman image exists {shlex.quote(tag)} </dev/null").returncode == 0:
            n += 1
            tag = f"{base}.{n}"
        (mroot / CONTAINERFILE).write_text(text)
        what_parts = []
        if edge_changed:
            what_parts.append(f"gc edge {(edge['old_commit'][:7] or 'none')} to {edge['commit'][:7]}")
        what_parts.extend(f"{v.lower()} {old} to {new}" for v, old, new, _ in raised)
        if se_bump:
            what_parts.append(f"simple-english {se_bump[0][:7]} to {se_bump[1][:7]}")
        what = ", ".join(what_parts) or "its files changed"
        skills = [SIMPLE_ENGLISH_LOCK, "marble/city/.agents/skills"] if se_bump else []
        if not split():
            # One clone: one commit with the image's files and the tag bump.
            (root / BUNDLE).write_text(bundle.replace(f"={live_image}\n", f"={tag}\n"))
            git("add", "--", CONTAINERFILE, BUNDLE, *skills)
            git("commit", "-q", "-m", f"build(marble): factory image {tag.split(':', 1)[1]}: {what}",
                "-m", f"Marble-Change: {PASS}/upgrade")
            commit = git("rev-parse", "HEAD")
            marble_commit, made_a = commit, True
        else:
            # Commit A (the Marble lane), then commit B (the state lane): the
            # tag bump names an image built from A.
            marble_commit, made_a = commit_a(
                [CONTAINERFILE, *skills], f"build(marble): factory image {tag.split(':', 1)[1]}: {what}")
            (root / BUNDLE).write_text(bundle.replace(f"={live_image}\n", f"={tag}\n"))
            git("add", "--", BUNDLE)
            git("commit", "-q", "-m", f"build(marble): run the factory on image {tag.split(':', 1)[1]}",
                "-m", f"Marble-Change: {PASS}/upgrade")
            commit = git("rev-parse", "HEAD")
    except (RuntimeError, subprocess.SubprocessError, OSError) as e:
        done("fail", f"Cannot commit the factory's tag bump: {e}")

    # The build context is the commit itself, so the image is exactly what ships.
    script = ("set -eu; d=$(mktemp -d); trap 'rm -rf \"$d\"' EXIT; tar -x -C \"$d\"; cd \"$d/marble\"; "
              f"podman build -q --pull=newer -t {shlex.quote(tag)} -f Containerfile . </dev/null")
    # Every failure here, the archive's included, ends in the cleanup below:
    # an escaped exception left the unshipped tag bump in the worktree.
    proc, err = None, ""
    try:
        archive = subprocess.run(["git", "-C", str(mroot), "archive", "--format=tar", marble_commit, "marble"],
                                 capture_output=True, timeout=60)
        if archive.returncode != 0:
            err = "git archive failed: " + archive.stderr.decode(errors="replace").strip()[-300:]
        else:
            proc = subprocess.run(["ssh", "host", script], input=archive.stdout, capture_output=True,
                                  timeout=BUILD_TIMEOUT)
            err = (proc.stdout + proc.stderr).decode(errors="replace").strip()[-300:]
    except subprocess.TimeoutExpired as e:
        proc, err = None, f"{'the build' if e.cmd[0] == 'ssh' else 'git archive'} took over {e.timeout} s"
    except OSError as e:
        proc, err = None, f"cannot run the build: {e}"
    if proc is None or proc.returncode != 0:
        # Nothing shipped: the tag bump is only in this owned worktree. Native
        # cleanup removes it so the next retry gets a fresh worktree at the
        # current origin/main and cannot read its own unshipped tag as live.
        pending, why, failure = cleanup(receipts)
        detail = f"worktree cleanup is pending ({why})" if pending else "worktree cleaned"
        done("fail", f"The factory image {tag} did not build: {err or 'no output'}. "
             + detail,
             {"marble.worktree_cleanup": "pending" if pending else "done"}
             | ({"gc.failure_reason": failure} if failure else {}))
    (PASS_DIR / "factory.json").write_text(json.dumps(
        {"tag": tag, "previous": live_image, "commit": commit, "gc_commit": gc_commit,
         "what": what, "notes": notes, "worktree_bead": WORKTREE_BEAD}
        # ADR-0015 step 5, two clones only: commit A and its own worktree.
        | ({"marble_commit": marble_commit, "marble_commit_made": made_a,
            "marble_worktree_bead": MARBLE_WORKTREE_BEAD} if split() else {}), indent=1) + "\n")
    built = (f"from commit {marble_commit[:9]} in {mroot}, with the tag bump {commit[:9]} in {root}"
             if split() else f"from commit {commit[:9]} in {root}")
    done("pass", f"Built {tag} ({what}) {built}, not pushed. The live factory "
         f"stays on {live_image}." + (f" {'; '.join(notes)}." if notes else ""),
         {"marble.image": tag, "marble.commit": commit}
         | ({"marble.marble_commit": marble_commit} if split() else {})
         | ({"marble.gascity_commit": gc_commit} if gc_commit else {}))


if __name__ == "__main__":
    main()
