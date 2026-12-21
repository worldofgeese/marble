#!/usr/bin/env python3
"""Native Gas City worktree ownership for Marble's pass steps.

`gc worktree` has three subcommands: ensure, verify and cleanup. There is no
status, list, prune or force mode. This module is the only caller: it passes the
complete identity of one worktree to the native binary and records the exact
provenance the binary returns in a receipt under the pass directory. A step
that cannot match its receipt fails closed; Marble never resets or cleans a
worktree it does not own.

The native cleanup refuses dirty work, unreachable commits and commits that are
not merged into the base. On refusal it marks cleanup pending in the receipt,
so a human can inspect the directory; nothing is deleted by recovery code.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import PASS_DIR  # noqa: E402

from marble_core.adapters.state_repo import LOCATION as STATE_REPO  # noqa: E402
CLONE = Path(STATE_REPO.clone)
CITY = Path(os.environ.get("GC_CITY") or "/srv/marble/city")
GC = os.environ.get("MARBLE_GC") or "gc"
TIMEOUT = 120
LIFECYCLE = "active"
CREATOR = "marble-pass"
OWNER = "marble-runner"
GENERATION = "marble-1"
BASE_REF = "origin/main"
RECEIPTS = PASS_DIR / "worktrees"
FAIL_CLOSED = "worktree_native_unsupported"
DIRTY = "worktree_dirty"
IDENTITY = (
    "schema_version", "bead_id", "store_ref", "repo_identity", "path", "branch",
    "base_ref", "base_sha", "creator", "owner", "generation", "lifecycle", "attempt_id",
)
PROVENANCE_KEYS = (
    "path", "branch", "base_ref", "base_sha", "creator", "owner", "generation",
    "lifecycle", "bead_id", "store_ref", "repo_identity",
)


# ADR-0015 step 5: a change in both lanes has a second worktree, for its
# Marble side (marble/), from Marble's own clone, under this bead.
MARBLE_LANE = ".marble"


def marble_lane_bead(bead_id):
    """The bead id of a two-lane change's Marble-side worktree."""
    return f"{bead_id}{MARBLE_LANE}"


class ReceiptError(RuntimeError):
    """A worktree result cannot be bound to the step's exact identity."""


def component(bead_id):
    """A bead id as one safe path and branch component."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", bead_id).strip("-.")
    if not name or name in (".", ".."):
        raise ReceiptError(f"unsafe bead id {bead_id!r}")
    return name


def receipt_path(bead_id, pass_dir=None):
    """Receipt path for a bead, optionally outside this process's pass."""
    base = Path(pass_dir) / "worktrees" if pass_dir is not None else RECEIPTS
    return base / f"{component(bead_id)}.json"


def read_receipt_file(path):
    """Read and check a receipt at an explicit path."""
    path = Path(path)
    try:
        receipt = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ReceiptError(f"cannot read the worktree receipt {path}: {e}") from e
    if not isinstance(receipt, dict):
        raise ReceiptError(f"worktree receipt {path} is not an object")
    # An older receipt may keep the native provenance under `identity`.
    if "identity" in receipt and "attempt_id" not in receipt:
        receipt = {**receipt, **receipt["identity"]}
        receipt.pop("identity", None)
    missing = [k for k in IDENTITY if not receipt.get(k)]
    if missing:
        raise ReceiptError(f"worktree receipt {path} lacks {', '.join(missing)}")
    return receipt


def read_receipt(bead_id, pass_dir=None):
    """Read the receipt whose bead id must match exactly."""
    path = receipt_path(bead_id, pass_dir)
    receipt = read_receipt_file(path)
    if receipt.get("bead_id") != bead_id:
        raise ReceiptError(f"worktree receipt {path} does not name {bead_id}")
    return receipt


def write_receipt(bead_id, receipt, pass_dir=None):
    path = receipt_path(bead_id, pass_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return path


def git_common_dir(repo):
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "--path-format=absolute",
                           "--git-common-dir"], capture_output=True, text=True, timeout=TIMEOUT)
    if proc.returncode != 0:
        raise ReceiptError(f"cannot read the repository identity of {repo}: {proc.stderr.strip()[-200:]}")
    return str(Path(proc.stdout.strip()).resolve())


def identity_fields(bead_id, repo, root, path, branch, base_sha, base_ref=BASE_REF):
    return {
        "schema_version": "1",  # gc's JSON envelope, not receipt schema 2
        "bead_id": bead_id,
        "store_ref": "city",
        "repo_identity": git_common_dir(repo),
        "path": str(path),
        "branch": branch,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "creator": CREATOR,
        "owner": OWNER,
        "generation": GENERATION,
        "lifecycle": LIFECYCLE,
    }


def native_call(verb, *args):
    """Call only the named native subcommand; parse its JSON envelope."""
    proc = subprocess.run([GC, "--city", str(CITY), "worktree", verb, *args],
                          capture_output=True, text=True, timeout=TIMEOUT)
    try:
        result = json.loads(proc.stdout)
    except ValueError as e:
        raise ReceiptError(f"gc worktree {verb} gave no JSON (exit {proc.returncode}): "
                           f"{(proc.stderr or proc.stdout).strip()[-300:]}") from e
    if not isinstance(result, dict) or result.get("ok") is not True:
        error = result.get("error") if isinstance(result, dict) else None
        detail = (error.get("message") if isinstance(error, dict) else None) or ""
        stderr = (proc.stderr or proc.stdout or "").strip()
        # The native binary emits a generic JSON error for a failed ensure and
        # writes the concrete provenance mismatch to stderr. Keep it so an
        # orphan's actual base can be recovered without mutating the worktree.
        if "see stderr" in detail:
            detail = f"{detail} {stderr}".strip()
        raise ReceiptError(f"gc worktree {verb} failed (exit {proc.returncode}): "
                           f"{(detail or stderr).strip()[-300:]}")
    return result


def worktree_root(root=None, path=None, branch=None):
    if root is None:
        root = os.environ.get("GC_WORKTREES_DIR") or os.environ.get("T3CODE_WORKTREES_DIR")
        if not root and os.environ.get("T3CODE_HOME"):
            root = str(Path(os.environ["T3CODE_HOME"]) / "worktrees")
        root = Path(root) if root else CITY / ".gc" / "worktrees"
    root = Path(root)
    return root, (Path(path) if path else None), branch


def worktree_flags(identity, repo):
    return (
        "--repo", str(repo), "--root", str(Path(identity["path"]).parent),
        "--path", identity["path"], "--branch", identity["branch"],
        "--base", identity["base_ref"], "--bead", identity["bead_id"],
        "--store-ref", identity["store_ref"], "--creator", identity["creator"],
        "--owner", identity["owner"], "--generation", identity["generation"],
        "--lifecycle", identity["lifecycle"],
    )


def ensure(bead_id, base_ref=BASE_REF, repo=CLONE, root=None, path=None, branch=None):
    """Ensure the owned worktree exists at the base and publish its receipt."""
    repo = Path(repo)
    root, path, branch = worktree_root(root, path, branch)
    name = component(bead_id)
    path = path or root / name
    branch = branch or f"marble/{name.replace('.', '-')}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch):
        raise ReceiptError(f"unsafe worktree branch {branch!r}")
    if Path(path).parent != root:
        raise ReceiptError(f"worktree path {path} is not a direct child of {root}")
    base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{base_ref}^{{commit}}"],
                              capture_output=True, text=True, timeout=TIMEOUT)
    if base_sha.returncode != 0:
        raise ReceiptError(f"{base_ref} is not resolved in {repo}: {base_sha.stderr.strip()[-200:]}")
    base_sha = base_sha.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        # `git rev-parse <ref>^{commit}` emits the ref name on stdout even when
        # it cannot resolve the ref; its nonzero status is the real signal.
        raise ReceiptError(f"{base_ref} did not resolve to a commit SHA in {repo}")
    identity = identity_fields(bead_id, repo, root, path, branch, base_sha, base_ref)
    pass_dir = os.environ.get("MARBLE_PASS_DIR")
    flags = worktree_flags(identity, repo)
    try:
        result = native_call("ensure", "--json", *flags, "--base-sha", base_sha)
    except ReceiptError as ensure_error:
        # A prepare that failed after native creation but before publishing the
        # Marble receipt leaves a receipt-less orphan at this exact slot. Only
        # an explicit "path exists" failure qualifies: transient or binary
        # errors must fail closed without touching the worktree.
        message = str(ensure_error)
        exists_error = ("verifying worktree" in message and str(path) in message
                        or "already exists" in message.lower())
        if (not exists_error or not Path(path).exists()
                or receipt_path(bead_id, pass_dir=pass_dir).exists()):
            raise
        # An older pass may own this exact slot from a different base. The
        # native ensure error names that durable base; verify and clean the
        # orphan with it, not with the current base of this attempt.
        actual = re.search(r'base SHA is "([0-9a-f]{40})"', message)
        if not actual:
            raise ReceiptError(f"cleanup: pending for {path}: orphan base is unknown")
        orphan_base = actual.group(1)
        # verify is read-only: it checks the durable provenance against every
        # ownership flag and supplies the attempt id cleanup requires.
        try:
            verified = native_call("verify", "--json", *flags, "--base-sha", orphan_base)
        except ReceiptError as verify_error:
            raise ReceiptError(f"cleanup: pending for {path}: orphan cannot be verified: "
                               f"{verify_error}") from verify_error
        orphan = verified.get("provenance") or {}
        for key in PROVENANCE_KEYS:
            if key == "base_sha":
                continue
            if orphan.get(key) != identity[key]:
                raise ReceiptError(f"cleanup: pending for {path}: orphan provenance {key} mismatch")
        attempt_id = orphan.get("attempt_id")
        if not attempt_id:
            raise ReceiptError(f"cleanup: pending for {path}: orphan has no attempt id")
        try:
            cleaned = native_call("cleanup", "--json", *flags, "--base-sha", orphan_base,
                                  "--attempt-id", attempt_id)
        except ReceiptError as cleanup_error:
            raise ReceiptError(f"cleanup: pending for {path}: {cleanup_error}") from cleanup_error
        if cleaned.get("cleanup_pending") or Path(path).exists():
            raise ReceiptError(f"cleanup: pending for {path}")
        result = native_call("ensure", "--json", *flags, "--base-sha", base_sha)
    provenance = result.get("provenance") or {}
    for key in PROVENANCE_KEYS:
        want = identity[key]
        got = provenance.get(key)
        if got != want:
            raise ReceiptError(f"gc worktree ensure returned {key}={provenance.get(key)!r}, "
                               f"wanted {identity[key]!r}")
    identity["attempt_id"] = provenance.get("attempt_id") or provenance.get("created_at")
    if not identity["attempt_id"]:
        raise ReceiptError("gc worktree ensure returned no attempt id")
    for key in ("created_at", "head"):
        identity[key] = provenance.get(key) or result.get(key) or ""
    identity["repo_identity"] = provenance["repo_identity"]
    identity["base"] = base_ref
    identity["repo"] = str(repo)
    identity["cleanup"] = "not-needed"
    identity["failure_reason"] = ""
    write_receipt(bead_id, identity, pass_dir=pass_dir)
    # The receipt is published in the prepare pass. Record the clone it was
    # made from there too, so other passes can verify without reading the
    # current MARBLE_PASS_DIR.
    if pass_dir:
        (receipt_path(bead_id, pass_dir=pass_dir).parent / "receipt-repo").write_text(str(repo) + "\n")
    verify(receipt=identity, repo=repo)
    return read_receipt(bead_id)


def verify(bead_id=None, receipt=None, repo=CLONE):
    """Verify the exact receipt identity without changing it."""
    receipt = receipt or read_receipt(bead_id)
    repo = Path(repo)
    # `verify` has no --attempt-id flag: the native call checks the durable
    # provenance, and we compare the returned attempt id against our receipt.
    result = native_call("verify", "--json", *worktree_flags(receipt, repo),
                         "--base-sha", receipt["base_sha"])
    provenance = result.get("provenance") or {}
    if provenance.get("attempt_id") != receipt["attempt_id"]:
        raise ReceiptError("gc worktree verify returned a different attempt id")
    return result


def verify_identity(receipt, bead_id=None, expected_path=None, expected_branch=None,
                    base_sha=None, repo=CLONE):
    """Check that the receipt and the on-disk worktree are the same attempt."""
    if bead_id is not None and receipt.get("bead_id") != bead_id:
        raise ReceiptError(f"worktree receipt belongs to {receipt.get('bead_id')!r}, not {bead_id!r}")
    if receipt.get("repo") and Path(receipt["repo"]).resolve() != Path(repo).resolve():
        raise ReceiptError(f"worktree receipt belongs to {receipt['repo']}, not {repo}")
    for key in IDENTITY:
        if not receipt.get(key):
            raise ReceiptError(f"worktree receipt lacks {key}")
    if expected_path and str(Path(expected_path)) != receipt["path"]:
        raise ReceiptError(f"worktree path is {receipt['path']}, not {expected_path}")
    if expected_branch and expected_branch != receipt["branch"]:
        raise ReceiptError(f"worktree branch is {receipt['branch']}, not {expected_branch}")
    if base_sha and base_sha != receipt["base_sha"]:
        raise ReceiptError(f"worktree base is {receipt['base_sha']}, not {base_sha}")
    path = Path(receipt["path"])
    if path.is_symlink() or not path.is_dir():
        raise ReceiptError(f"worktree path {path} is not a directory owned by the receipt")
    gitfile = path / ".git"
    if not gitfile.is_file():
        raise ReceiptError(f"worktree path {path} is not a linked worktree")
    common = subprocess.run(["git", "-C", str(path), "rev-parse",
                             "--path-format=absolute", "--git-common-dir"],
                            capture_output=True, text=True, timeout=TIMEOUT)
    if common.returncode != 0:
        raise ReceiptError(f"cannot read the worktree's git dir: {common.stderr.strip()[-200:]}")
    if Path(common.stdout.strip()).resolve() != Path(receipt["repo_identity"]).resolve():
        raise ReceiptError("the worktree belongs to a different repository")
    ref = subprocess.run(["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"],
                         capture_output=True, text=True, timeout=TIMEOUT)
    want = f"refs/heads/{receipt['branch']}"
    if ref.returncode != 0 or ref.stdout.strip() != want:
        raise ReceiptError(f"worktree HEAD is {ref.stdout.strip() or 'detached'}, not {want}")
    head = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                          capture_output=True, text=True, timeout=TIMEOUT)
    if head.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", head.stdout.strip()):
        raise ReceiptError(f"cannot read the worktree HEAD: {head.stderr.strip()[-200:]}")
    status = subprocess.run(["git", "-C", str(path), "status", "--porcelain=v1",
                             "--untracked-files=all"], capture_output=True, text=True, timeout=TIMEOUT)
    if status.returncode != 0:
        raise ReceiptError(f"cannot read the worktree status: {status.stderr.strip()[-200:]}")
    if status.stdout.strip():
        raise ReceiptError(DIRTY + ": " + status.stdout.strip()[:300])
    return receipt


def worktree_for(bead_id, base_ref=BASE_REF, repo=CLONE, root=None, path=None, branch=None):
    """Verify an existing receipt, or ensure one at the current base."""
    try:
        receipt = read_receipt(bead_id)
    except ReceiptError:
        return ensure(bead_id, base_ref=base_ref, repo=repo, root=root, path=path, branch=branch)
    current = subprocess.run(["git", "-C", str(repo), "rev-parse", f"{base_ref}^{{commit}}"],
                             capture_output=True, text=True, timeout=TIMEOUT)
    if current.returncode == 0 and current.stdout.strip() != receipt["base_sha"]:
        # A previous pass's worktree is pinned to an old base. Native cleanup
        # is the only removal path: it refuses dirty or unmerged work. Only a
        # successful cleanup allows a fresh ensure at the new base.
        cleaned = cleanup(bead_id, receipt=receipt, repo=repo)
        if cleaned["cleanup"] != "done":
            raise ReceiptError(f"stale worktree cleanup is pending: {cleaned.get('failure_reason')}")
        return ensure(bead_id, base_ref=base_ref, repo=repo, root=root, path=path, branch=branch)
    verify_identity(receipt, bead_id=bead_id, expected_path=path, expected_branch=branch, repo=repo)
    verify(bead_id=bead_id, receipt=receipt, repo=repo)
    return receipt


def cleanup(bead_id, receipt=None, repo=CLONE):
    """Remove the owned worktree with the native gates; never force.

    Native cleanup decides whether the work is merged. The local tracking ref
    is refreshed from the remote but never written: moving it backwards would
    make the next ensure start from a stale base.
    """
    receipt = receipt or read_receipt(bead_id)
    repo = Path(repo)
    verify_identity(receipt, bead_id=bead_id, repo=repo)
    # Refresh the remote-tracking base: the deploy step may just have pushed
    # this worktree's commits to main. Never guess that a local ref is current.
    subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin"],
                   capture_output=True, text=True, timeout=TIMEOUT)
    try:
        result = native_call("cleanup", "--json", *worktree_flags(receipt, repo),
                             "--base-sha", receipt["base_sha"], "--attempt-id", receipt["attempt_id"])
    except ReceiptError as e:
        receipt["cleanup"] = "pending"
        receipt["failure_reason"] = FAIL_CLOSED
        receipt["cleanup_error"] = str(e)[:300]
        write_receipt(bead_id, receipt)
        return receipt
    if result.get("cleanup_pending"):
        receipt["cleanup"] = "pending"
        receipt["failure_reason"] = (result.get("error") or {}).get("code") or FAIL_CLOSED
        write_receipt(bead_id, receipt)
        return receipt
    receipt["cleanup"] = "done"
    receipt["failure_reason"] = ""
    write_receipt(bead_id, receipt)
    return receipt
