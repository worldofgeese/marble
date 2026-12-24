#!/usr/bin/env python3
"""Refresh Marble's pack pins from upstream main in a pre-update pass.

Gas City resolves a versionless pack import to a registry release or a git tag,
not to main. Explicit `sha:` pins are the way to keep Marble on the latest
upstream commit. This step reads both upstream main heads with git ls-remote,
writes them at the five known version lines in the tracked city files, runs
the native gc import upgrade to rebuild packs.lock, commits those three files
in the factory clone, pushes HEAD:main, fast-forwards the live checkout and
applies the city files through deploy.deploy (city-apply.sh and gc reload).
Once Marble's clone is not the state clone (ADR-0015 step 6), the commit is in
Marble's clone and the city files are applied from it with no host script:
they are all Marble-lane files, which nothing on the host reads.

A failure after writing and before the push restores those three files and the
clone's index, so a later pass starts from the same state. Once main has the
commit nothing is rolled back: a deploy that fails then is reported with the
pushed SHA (bead home-manager-832c.9.5), and the next pass, finding the pins
current, deploys them again. It refuses a clone with uncommitted
edits in those files instead of committing them with the pack refresh.

The gating variable is the one the step runner sets from the step's
`marble.kind` metadata, the same one factory-build.py reads for post-update.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS, done  # noqa: E402
import deploy  # noqa: E402

from marble_core.adapters.state_repo import MARBLE_SRC  # noqa: E402
from marble_core.adapters.git import Git  # noqa: E402
# Every file this step pins (pack.toml, city.toml, packs.lock, the Containerfile)
# is Marble's own, so it works in Marble's clone. Today that is the same clone
# as deploy.CLONE in assets/steps/deploy.py.
CLONE = Path(MARBLE_SRC)
# marble/Containerfile installs the pinned gc release into /usr/local/bin, so
# inside the step container PATH gc is the native binary. The host agent's PATH
# wrapper is not there, and no /tmp gc artifact is provisioned for the step.
GC = "gc"
SOURCES = {
    "gascity": "https://github.com/gastownhall/gascity.git",
    "gascity-packs": "https://github.com/gastownhall/gascity-packs.git",
}
PRE_UPDATE = {"pre-update", "pre_update", "preupdate"}
# Packs in the order their sha pins appear in each tracked file. Line numbers
# were hardcoded here before, and an unrelated config-key move broke the
# refresh; the order of the pins is the stable part of the contract.
PINS = {
    "marble/city/pack.toml": ("gascity", "gascity", "gascity-packs"),
    "marble/city/city.toml": ("gascity-packs",) * 4,  # the city and its three rigs
}
COMMIT_FILES = (*PINS, "marble/city/packs.lock")
# The gc pack's formula copies (assets/gc-formula-requires.py) follow the gc
# pin: a pin moved without them made gc doctor warn "the copies were made from"
# the old pin after the pre-update pass of 2026-12-23.
COPIES = "marble/city/packs/gc-formula-requires"


def copies(clone):
    """[COPIES] when clone has the copies pack, else []."""
    return [COPIES] if (Path(clone) / COPIES).is_dir() else []


NET_TIMEOUT = 60
GC_TIMEOUT = 120
GIT_TIMEOUT = 120


def containerfile_gc_commit(clone=None):
    """Read ARG GC_COMMIT=<40hex> from marble/Containerfile so packs pin to the exact edge binary commit."""
    cf = (clone or CLONE) / "marble" / "Containerfile"
    if not cf.is_file():
        return None
    m = re.search(r"^ARG GC_COMMIT=([0-9a-f]{40})$", cf.read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else None


def upstream_head(repo):
    out = Git(None, timeout=NET_TIMEOUT).output("ls-remote", repo, "refs/heads/main")
    for line in out.splitlines():
        sha, sep, ref = line.partition("\t")
        if sep and ref.strip() == "refs/heads/main":
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise RuntimeError(f"{repo} main is not a 40-hex SHA: {sha!r}")
            return sha
    raise RuntimeError(f"{repo} has no refs/heads/main")


def version_lines(lines, path):
    """One-based line numbers of the sha pins, in file order."""
    found = [i for i, line in enumerate(lines, 1)
             if re.match(r'\s*version\s*=', line)]
    if len(found) != len(PINS[path]):
        raise ValueError(f"{path}: expected {len(PINS[path])} version lines, found {len(found)}")
    return found


def rewrite(text, path, pins, heads):
    """Replace only sha pins; fail if their count or shape changed."""
    lines = text.splitlines(keepends=True)
    for lineno, name in zip(version_lines(lines, path), pins):
        line = lines[lineno - 1]
        body = line.rstrip("\r\n")
        if not re.fullmatch(r'version = "sha:[0-9a-f]{40}"', body):
            raise ValueError(f'{path}:{lineno} is no longer version = "sha:<40hex>"')
        lines[lineno - 1] = f'version = "sha:{heads[name]}"' + line[len(body):]
    return "".join(lines)


def import_upgrade(city):
    if not shutil.which(GC):
        raise RuntimeError(f"the native gc binary {GC} is absent; no other gc may run this step")
    proc = subprocess.run([GC, "--city", str(city), "import", "upgrade"], capture_output=True,
                          text=True, timeout=GC_TIMEOUT)
    if proc.returncode != 0:
        raise RuntimeError(f"gc import upgrade failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def refresh_copies(work):
    """Regenerate the gc formula copies in work for its new gc pin: work's own
    gc-formula-requires.py --refresh, so the copies match work's pack.toml."""
    script = work / "marble" / "city" / "assets" / "gc-formula-requires.py"
    r = subprocess.run([sys.executable, str(script), "--refresh"], cwd=work,
                       capture_output=True, text=True, timeout=GIT_TIMEOUT)
    if r.returncode:
        raise RuntimeError(f"gc-formula-requires.py --refresh: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def git(clone, *args):
    """git in clone; a failure raises GitError, a RuntimeError."""
    return Git(clone, timeout=GIT_TIMEOUT).run(*args).strip()


def preflight():
    """Keep the commit to the three pack files and to the published base."""
    git(CLONE, "fetch", "-q", "origin")
    dirty = git(CLONE, "status", "--porcelain=v1", "--untracked-files=all",
                "--", *COMMIT_FILES, *copies(CLONE)).splitlines()
    if dirty:
        raise RuntimeError("the clone has uncommitted changes in "
                           + ", ".join(dirty) + "; refusing to overwrite them")
    ahead = git(CLONE, "rev-list", "--count", "origin/main..HEAD")
    if ahead != "0":
        raise RuntimeError(f"the clone has {ahead} commit(s) ahead of origin/main; refusing to push them")
    if git(CLONE, "rev-list", "--count", "HEAD..origin/main") != "0":
        git(CLONE, "merge", "-q", "--ff-only", "origin/main")
    if git(CLONE, "rev-parse", "HEAD") != git(CLONE, "rev-parse", "origin/main"):
        raise RuntimeError("the clone did not fast-forward to origin/main")
    claimed, _ = deploy.live_claims()
    hit = sorted(set(COMMIT_FILES) & claimed)
    if hit:
        raise RuntimeError("another agent's uncommitted live files: " + ", ".join(hit))


def rollback(original, committed):
    """Put the clone's three files and their index entries back before failing."""
    problems = []
    try:
        if committed:
            git(CLONE, "reset", "-q", "--soft", "HEAD~1")
        git(CLONE, "reset", "-q", "--", *COMMIT_FILES, *copies(CLONE))
        for rel in copies(CLONE):
            git(CLONE, "checkout", "-q", "HEAD", "--", rel)
            git(CLONE, "clean", "-fdq", "--", rel)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        problems.append(f"the git reset failed: {e}")
    for rel, data in original.items():
        try:
            (CLONE / rel).write_bytes(data)
        except OSError as e:
            problems.append(f"{rel} could not be restored: {e}")
    if problems:
        return "; recovery failed: " + "; ".join(problems)
    return "; the clone is back at its pre-step files"


def push(commit):
    """Push the pin commit to main. A push that reports failure but whose
    commit is main's head anyway (the reply was lost) counts as pushed, so the
    caller never rolls back a commit main already has."""
    try:
        git(CLONE, "push", "-q", "origin", "HEAD:main")
    except RuntimeError:
        try:
            remote = git(CLONE, "ls-remote", "origin", "refs/heads/main").split("\t", 1)[0]
        except (RuntimeError, OSError, subprocess.SubprocessError):
            remote = ""
        if remote != commit:
            raise



def prepare_worktree(clone, pass_id):
    """Create a detached per-pass worktree at origin/main (home-manager-832c.9.5.1)."""
    import tempfile
    wt_dir = Path(tempfile.mkdtemp(prefix=f"marble-packs-{pass_id or 'pass'}-"))
    git(clone, "worktree", "add", "--detach", str(wt_dir), "origin/main")
    return wt_dir


def cleanup_worktree(clone, wt_dir):
    """Remove the detached per-pass worktree best-effort."""
    try:
        git(clone, "worktree", "remove", "--force", str(wt_dir))
    except Exception as e:  # noqa: BLE001 - the next pass's worktree sweep removes it
        print(f"factory-packs: worktree {wt_dir} not removed: {str(e)[:200]}", file=sys.stderr)


def apply_city(source, sha, wt_dir=None):
    """Apply the pinned city files: an error string, or None.

    While Marble's clone is the state clone, as before the lanes: deploy.deploy
    fast-forwards the live checkout and applies the city from deploy.WORKTREE,
    which is wt_dir for the duration when the commit was made in a worktree.
    Once they are two clones (ADR-0015 step 6), every pinned file is under
    marble/city, the Marble lane: the city is applied from source at sha, with
    no host script.
    """
    if deploy.two_clones():
        return deploy.marble_city_apply(list(COMMIT_FILES), source, sha)
    prev_wt = getattr(deploy, "WORKTREE", None)
    if wt_dir is not None:
        deploy.WORKTREE = wt_dir
    try:
        return deploy.deploy(list(COMMIT_FILES), [])
    finally:
        if wt_dir is not None and prev_wt is not None:
            deploy.WORKTREE = prev_wt


def main():
    if os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_KIND", "post-update") not in PRE_UPDATE:
        done("pass", "Factory packs: skipped (not a pre-update pass).",
             {"marble.result": "skipped", "marble.step": "factory-packs"})

    meta = {"marble.step": "factory-packs"}
    try:
        preflight()
        wt_dir = None
        work = CLONE
        try:
            cand = prepare_worktree(CLONE, PASS)
            if (cand / COMMIT_FILES[0]).exists():
                wt_dir = cand
                work = cand
            else:
                cleanup_worktree(CLONE, cand)
        except Exception as e:  # noqa: BLE001 - work in the clone itself instead
            print(f"factory-packs: no per-pass worktree, using the clone: {str(e)[:200]}", file=sys.stderr)
            wt_dir = None
            work = CLONE
        try:
            gc_commit = containerfile_gc_commit(work)
            heads = {
                "gascity": gc_commit or upstream_head(SOURCES["gascity"]),
                "gascity-packs": upstream_head(SOURCES["gascity-packs"]),
            }
            meta["marble.gascity_sha"] = heads["gascity"]
            meta["marble.gascity_packs_sha"] = heads["gascity-packs"]
            edits = []
            for rel, pins in PINS.items():
                path = work / rel
                text = path.read_text()
                new = rewrite(text, rel, pins, heads)
                if new != text:
                    edits.append((path, new))
            if not edits:
                err = (apply_city(work, git(work, "rev-parse", "HEAD")) if deploy.two_clones()
                       else deploy.deploy(list(COMMIT_FILES), []))
                if err:
                    done("fail", f"Factory packs: {err}", {**meta, "marble.result": "failed"})
                done("pass", "Marble's pack pins already match upstream main. Nothing changed; "
                     "the live city matches the clone.",
                     {**meta, "marble.result": "unchanged"})
            original = {rel: (work / rel).read_bytes() for rel in COMMIT_FILES}
            committed = False
            try:
                for path, new in edits:
                    path.write_text(new)
                import_upgrade(work / "marble" / "city")
                if copies(work):
                    refresh_copies(work)
                git(work, "add", "-A", "--", *COMMIT_FILES, *copies(work))
                git(work, "commit", "-q", "-m", "chore(marble): refresh pack pins to upstream main",
                    "-m", f"Marble-Change: {PASS}/factory-packs", "--", *COMMIT_FILES, *copies(work))
                committed = True
                commit = git(work, "rev-parse", "HEAD")
                if work == CLONE:
                    push(commit)
                else:
                    git(work, "push", "-q", "origin", "HEAD:main")
                    git(CLONE, "pull", "-q", "--ff-only", "origin", "main")
            except Exception as e:  # every failure before the push lands must roll back
                recovery = rollback(original, committed) if work == CLONE else ""
                done("fail", f"Factory packs: {e}{recovery}", {**meta, "marble.result": "failed"})
            try:
                err = apply_city(work, commit, wt_dir)
            except Exception as e:  # still after the push: report it, roll nothing back
                err = f"{type(e).__name__}: {e}"
            if err:
                done("fail", f"Factory packs: pushed {commit} to main, but the deploy failed: {err}. "
                     "The clone and origin/main both hold the commit; the next pre-update pass finds the "
                     "pins current and deploys them again.",
                     {**meta, "marble.result": "failed", "marble.commit": commit, "marble.pushed": "yes",
                      "gc.failure_class": "hard", "gc.failure_reason": "deploy_failed_after_push"})
        finally:
            if wt_dir is not None:
                cleanup_worktree(CLONE, wt_dir)
    except Exception as e:
        done("fail", f"Factory packs: {e}", {**meta, "marble.result": "failed"})

    done("pass", "Refreshed Marble's pack pins to upstream main (gascity "
         f"{heads['gascity'][:9]}, gascity-packs {heads['gascity-packs'][:9]}). Pushed "
         f"{commit[:9]}, " + ("" if deploy.two_clones() else "fast-forwarded the live checkout and ")
         + "applied the three city files "
         "(city-apply.sh reloaded gc).",
         {**meta, "marble.result": "applied", "marble.commit": commit})


if __name__ == "__main__":
    main()
