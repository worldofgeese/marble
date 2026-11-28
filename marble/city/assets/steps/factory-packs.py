#!/usr/bin/env python3
"""Refresh Marble's pack pins from upstream main in a pre-update pass.

Gas City resolves a versionless pack import to a registry release or a git tag,
not to main. Explicit `sha:` pins are the way to keep Marble on the latest
upstream commit. This step reads both upstream main heads with git ls-remote,
writes them at the five known version lines in the tracked city files, runs
the native gc import upgrade to rebuild packs.lock, and commits those three
files in the factory clone without pushing.

The gating variable is the one the step runner sets from the step's
`marble.kind` metadata, the same one factory-build.py reads for post-update.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, done  # noqa: E402

# deploy.CLONE in assets/steps/deploy.py.
CLONE = Path("/srv/marble/openclaw-config")
# The verified native binary. Never use the PATH gc wrapper from a step.
GC = Path("/tmp/marble-gascity-edge.VGWrda/gc")
SOURCES = {
    "gascity": "https://github.com/gastownhall/gascity.git",
    "gascity-packs": "https://github.com/gastownhall/gascity-packs.git",
}
PRE_UPDATE = {"pre-update", "pre_update", "preupdate"}
# One-based line numbers in the tracked files.
PINS = {
    "marble/city/pack.toml": ((11, "gascity"), (14, "gascity"), (17, "gascity-packs")),
    "marble/city/city.toml": ((30, "gascity-packs"), (38, "gascity-packs")),
}
COMMIT_FILES = (*PINS, "marble/city/packs.lock")
NET_TIMEOUT = 60
GC_TIMEOUT = 120
GIT_TIMEOUT = 120


def upstream_head(repo):
    proc = subprocess.run(["git", "ls-remote", repo, "refs/heads/main"], capture_output=True,
                          text=True, timeout=NET_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-remote {repo} failed: {proc.stderr.strip()[-200:]}")
    for line in proc.stdout.splitlines():
        sha, sep, ref = line.partition("\t")
        if sep and ref.strip() == "refs/heads/main":
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise RuntimeError(f"{repo} main is not a 40-hex SHA: {sha!r}")
            return sha
    raise RuntimeError(f"{repo} has no refs/heads/main")


def rewrite(text, path, pins, heads):
    """Replace only the expected version lines; fail if one moved or changed shape."""
    lines = text.splitlines(keepends=True)
    for lineno, name in pins:
        if lineno > len(lines):
            raise ValueError(f"{path}:{lineno} is missing")
        line = lines[lineno - 1]
        body = line.rstrip("\r\n")
        if not re.fullmatch(r'version = "sha:[0-9a-f]{40}"', body):
            raise ValueError(f'{path}:{lineno} is no longer version = "sha:<40hex>"')
        lines[lineno - 1] = f'version = "sha:{heads[name]}"' + line[len(body):]
    return "".join(lines)


def import_upgrade(city):
    if not GC.is_file():
        raise RuntimeError(f"the native gc binary {GC} is absent; no other gc may run this step")
    proc = subprocess.run([str(GC), "--city", str(city), "import", "upgrade"], capture_output=True,
                          text=True, timeout=GC_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f"gc import upgrade failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def git(clone, *args):
    proc = subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True,
                          timeout=GIT_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def main():
    if os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_KIND", "post-update") not in PRE_UPDATE:
        done("pass", "Factory packs: skipped (not a pre-update pass).",
             {"marble.result": "skipped", "marble.step": "factory-packs"})

    meta = {"marble.step": "factory-packs"}
    try:
        heads = {name: upstream_head(url) for name, url in SOURCES.items()}
        meta["marble.gascity_sha"] = heads["gascity"]
        meta["marble.gascity_packs_sha"] = heads["gascity-packs"]
        edits = []
        for rel, pins in PINS.items():
            path = CLONE / rel
            text = path.read_text()
            new = rewrite(text, rel, pins, heads)
            if new != text:
                edits.append((path, new))
        if not edits:
            done("pass", "Marble's pack pins already match upstream main. Nothing changed.",
                 {**meta, "marble.result": "unchanged"})
        for path, new in edits:
            path.write_text(new)
        import_upgrade(CLONE / "marble" / "city")
        git(CLONE, "add", "--", *COMMIT_FILES)
        git(CLONE, "commit", "-q", "-m", "chore(marble): refresh pack pins to upstream main",
            "-m", f"Marble-Change: {PASS}/factory-packs", "--", *COMMIT_FILES)
        commit = git(CLONE, "rev-parse", "HEAD")
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
        done("fail", f"Factory packs: {e}", {**meta, "marble.result": "failed"})

    done("pass", "Refreshed Marble's pack pins to upstream main (gascity "
         f"{heads['gascity'][:9]}, gascity-packs {heads['gascity-packs'][:9]}). Committed "
         f"{len(COMMIT_FILES)} files in the clone, not pushed.",
         {**meta, "marble.result": "applied", "marble.commit": commit})


if __name__ == "__main__":
    main()
