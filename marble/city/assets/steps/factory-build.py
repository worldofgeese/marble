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

CLONE = Path("/srv/marble/openclaw-config")
WORKTREE_BEAD = f"{PASS}/upgrade"
CONTAINERFILE = "marble/Containerfile"
BUNDLE = "openclaw.quadlets"
REPO_NAME = "localhost/marble"
# The files the image copies in; city config is applied, not built in.
IMAGE_FILES = [CONTAINERFILE, "marble/entrypoint.sh", "marble/supervisor.toml", "marble/known_hosts",
               "marble/ssh_config", "marble/gh"]
BUILD_TIMEOUT = 240


WORKTREE = CLONE


def git(*args):
    proc = subprocess.run(["git", "-C", str(WORKTREE), *args], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def numbers(tag):
    return tuple(int(n) for n in re.findall(r"\d+", tag))


def on_host(script, timeout=90):
    proc = host(script, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"{script.split()[0]} on the host failed: "
                           f"{(proc.stdout + proc.stderr).decode(errors='replace').strip()[-300:]}")
    return proc.stdout.decode(errors="replace").strip()


def bumps(text, tools):
    """[(VAR, current, new, sha256)] for every pin with a newer allowed release; notes for the rest."""
    pins = dict(re.findall(r"^ARG (\w+)_VERSION=(\S+)$", text, re.M))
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
        text = (root / CONTAINERFILE).read_text()
        bundle = (root / BUNDLE).read_text()
        if bundle.count(f"={live_image}\n") != 2:
            done("fail", f"{BUNDLE} does not name the live image {live_image} in the factory's build and "
                         "container: the bundle and the running factory disagree.")
        changed = git("log", "--format=%h", f"--since={created[:19].replace(' ', 'T')}", "origin/main", "--",
                      *IMAGE_FILES).split()
        raised, notes = bumps(text, tools)
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as e:
        done("fail", f"Cannot read the factory's image and pins: {e}")
    if not raised and not changed:
        done("skipped", "The factory's image is current: no newer release of its tools"
             + (f" ({'; '.join(notes)})" if notes else "") + ", and its files did not change since the build.")

    for var, current, version, sha in raised:
        text = re.sub(rf"^ARG {var}_VERSION=\S+$", f"ARG {var}_VERSION={version}", text, flags=re.M)
        text = re.sub(rf"^ARG {var}_SHA256=\S+$", f"ARG {var}_SHA256={sha}", text, flags=re.M)
    gc_version = re.search(r"^ARG GC_VERSION=(\S+)$", text, re.M).group(1)
    base = f"{REPO_NAME}:{gc_version}-{datetime.now(timezone.utc):%Y%m%d}"
    try:
        tag, n = base, 1
        while host(f"podman image exists {shlex.quote(tag)} </dev/null").returncode == 0:
            n += 1
            tag = f"{base}.{n}"
        (root / CONTAINERFILE).write_text(text)
        (root / BUNDLE).write_text(bundle.replace(f"={live_image}\n", f"={tag}\n"))
        what = ", ".join(f"{v.lower()} {old} to {new}" for v, old, new, _ in raised) or "its files changed"
        git("add", "--", CONTAINERFILE, BUNDLE)
        git("commit", "-q", "-m", f"build(marble): factory image {tag.split(':', 1)[1]}: {what}",
            "-m", f"Marble-Change: {PASS}/upgrade")
        commit = git("rev-parse", "HEAD")
    except (RuntimeError, subprocess.SubprocessError, OSError) as e:
        done("fail", f"Cannot commit the factory's tag bump: {e}")

    # The build context is the commit itself, so the image is exactly what ships.
    script = ("set -eu; d=$(mktemp -d); trap 'rm -rf \"$d\"' EXIT; tar -x -C \"$d\"; cd \"$d/marble\"; "
              f"podman build -q --pull=newer -t {shlex.quote(tag)} -f Containerfile . </dev/null")
    archive = subprocess.run(["git", "-C", str(WORKTREE), "archive", "--format=tar", commit, "marble"],
                             capture_output=True, timeout=60)
    try:
        proc = subprocess.run(["ssh", "host", script], input=archive.stdout, capture_output=True,
                              timeout=BUILD_TIMEOUT)
        err = (proc.stdout + proc.stderr).decode(errors="replace").strip()[-300:]
    except subprocess.TimeoutExpired:
        proc, err = None, f"it took over {BUILD_TIMEOUT} s"
    if archive.returncode != 0 or proc is None or proc.returncode != 0:
        # Nothing shipped: the tag bump is only in this owned worktree. Native
        # cleanup removes it so the next retry gets a fresh worktree at the
        # current origin/main and cannot read its own unshipped tag as live.
        cleaned = wt.cleanup(WORKTREE_BEAD, receipt=receipt, repo=CLONE)
        pending = cleaned.get("cleanup") != "done"
        detail = f"worktree cleanup is pending ({cleaned.get('failure_reason') or cleaned.get('cleanup_error') or 'refused'})" if pending else "worktree cleaned"
        done("fail", f"The factory image {tag} did not build: {err or archive.stderr.decode()[-300:]}. "
             + detail,
             {"marble.worktree_cleanup": "pending" if pending else "done"}
             | ({"gc.failure_reason": cleaned["failure_reason"]} if cleaned.get("failure_reason") else {}))
    (PASS_DIR / "factory.json").write_text(json.dumps(
        {"tag": tag, "previous": live_image, "commit": commit, "what": what, "notes": notes,
         "worktree_bead": WORKTREE_BEAD}, indent=1) + "\n")
    done("pass", f"Built {tag} ({what}) from commit {commit[:9]} in {root}, not pushed. The live factory "
         f"stays on {live_image}." + (f" {'; '.join(notes)}." if notes else ""),
         {"marble.image": tag, "marble.commit": commit})


if __name__ == "__main__":
    main()
