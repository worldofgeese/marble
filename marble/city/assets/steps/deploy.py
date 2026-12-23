#!/usr/bin/env python3
"""Push and deploy one change (spec: Forgejo issue #27, "Change classes and
guards" and "Deploying a change"; built in issue #33). Two steps of
marble-change run this module after a change's apply step, each in its own
step budget (bead home-manager-832c.5.8.1): the push step (assets/steps/push.py,
push_main) does 1 and the push of 2; the deploy step (main) does the rest of 2
and 3. Its settle step checks what it deployed.

The apply step commits the change in the factory's clone without pushing, so
the change is the clone's commits that origin/main lacks. The two steps:

1. drops the change when it made no commit, touches another agent's claim
   (re-read from the live checkout now) or breaks a guard: a removed health
   check, a deleted test or watchdog file, a file outside the change's files, or a commit
   that isn't Marble's own for this change (its Marble-Change line names
   this pass and change, so a model session that outlived its pass can't
   slip a commit in);
2. pushes to main as Marble and deploys over SSH: fast-forwards the live
   ~/openclaw-config, pins the commit the host units run (host/host-pin.sh,
   read from the commit, writes ~/.local/share/openclaw-host/current), runs the
   drift check, installs the bundle, removes the
   installed units that the bundle no longer holds (`quadlet-drift.py --prune`),
   copies host units when systemd/user changed, restarts every unit that reads
   a changed file and, when openclaw.quadlets or systemd/user changed, the
   change's named units too (`units_reading`), and applies the city config
   from the pushed worktree when marble/city changed (the shared clone can lag
   main), then proves with `city-apply.sh --check` that the live city holds that
   commit's files; drift fails the deploy;
3. records the units it acted on, and how each may be acted on, in the step's
   metadata (marble.units, marble.kinds): the settle step that follows hands
   them to assets/checks/health.py, which decides over several attempts whether
   they came up. Nothing is checked here, so a unit that needs longer than a
   restart to be ready is not a failure.

Before it pushes, the backup gate (assets/backup_gate.py, ticket
home-manager-832c.8.3) refuses a change that would create a migrate-on-start
app's container again while no successful Zerobyte receipt is newer than the
last change to that unit's definition on main. The verdict, with the job, its
volume and its receipt time, goes to <pass>/backup-gate.json and into this
step's summary; a refusal fails the step with gc.failure_reason
backup_gate_refused, and a Zerobyte that cannot be read fails it with
backup_gate_unavailable, which is infrastructure and not a missing backup.

Before the backup gate, the owner-keep gate (gate_owner_keep,
marble_core/domain/owner_keep.py) refuses a change that drops or edits a
`# owner-keep:` marker, removes a token a marker keeps, or deletes a marked
unit section, in any file the change touches. The verdict goes to
<pass>/owner-keep.json and into this step's summary; a refusal fails the step
with gc.failure_reason owner_keep_refused, and nothing is pushed (2026-12-16:
pass gcg-336422 removed foundryvtt's CONTAINER_PRESERVE_CONFIG=true and the
owner's Foundry settings were lost).

The push step hands the deploy step its commit, paths and restart set through
<pass>/push-<change>.json; a push step that skipped or failed makes the deploy
step close skipped with the same marble.result, and never install. The result
is in the deploy step's metadata (marble.result: applied, skipped or failed),
which the report step reads. A fast-forward that fails is a loud
Notice. Undoing a change that fails its check is the undo step's job (ticket
home-manager-832c.5.5), not this step's.

Two lanes (ADR-0015 step 5, marble_core/domain/lanes.py), dormant until step 6:
while Marble's clone is the state clone (two_clones() is False) every change
takes the path above, exactly as before the lanes. Once they are two clones, a
path under `marble/` is the Marble lane, every other path the state lane. A
change in both lanes has two worktrees (prepare.py) and lands as two commits,
the Marble side first: the Marble side passes its own guards (lane, files,
tests, health checks, its Marble-Change line, owner-keep), the state side
today's gates too, and only then does the Marble side push, then the state
side (push_lanes). The push record names both lanes. The deploy applies a Marble-lane change to
the city from the Marble worktree with city-apply.sh and runs no host script:
nothing on the host reads it. The marble unit's bind mounts of
marble/entrypoint.sh, ssh_config and known_hosts are being removed: the image's
COPY is the only source of those files. needs_host still sends a Marble-lane
path to the host script when a host unit reads it (found from the units'
Volume= lines), but once the lanes are split deploy() refuses any marble/ path:
the state checkout on the host has no marble/ to install it from.
A change that installs nothing on the host (a city-only apply) passes none of
the host gates: not live_claims (the host checkout has no marble/), not the
backup gate (a city code change touches no service data), not the host git
pull or PIN_STEP (the host pins the state repo only). It still passes
unit_claims.held_by_others for every unit it names.
A state-lane change installs through the host script, as before. A push
record without lanes (a pass pushed before this change) deploys as before.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _common  # noqa: E402
from _common import FORGEJO_WEB, PASS, PASS_DIR, REPO, claims, clip, done, host, sentences  # noqa: E402
import backup_gate  # noqa: E402
import unit_claims  # noqa: E402
import native_worktree as wt  # noqa: E402
from marble_core.domain import lanes, owner_keep  # noqa: E402

from marble_core.adapters.state_repo import (  # noqa: E402
    LOCATION as STATE_REPO, MARBLE_SLUG, MARBLE_SRC, lanes_split, same_clone)
CLONE = STATE_REPO.clone
# Marble's own clone (MARBLE_SRC_REPO): the Marble lane's worktree comes from
# it. Until ADR-0015 step 6 it is the state clone.
MARBLE_CLONE = MARBLE_SRC
# The directory name of the live host checkout (~/openclaw-config) that unit
# files name in Volume=, EnvironmentFile= and ExecStart=. It is a fact about the
# host, not about the copy being read: a pass worktree is named after its bead
# (<worktrees>/<bead>), and a test copy may be named anything (ticket
# home-manager-832c.11.14).
STACK_NAME = STATE_REPO.stack_name
# Host units run a pinned copy of one commit, ~/.local/share/openclaw-host/
# current/ (a symlink to <sha>/), written by host/host-pin.sh on every deploy
# (bead home-manager-832c.11.18). A path under it is still a stack path.
PIN_NAME = "openclaw-host"
# The pin step of the host script. It reads the script from the commit, not
# from the working tree; an undo to a commit without it pins nothing.
PIN_STEP = "git show HEAD:host/host-pin.sh | bash -s -- HEAD >/dev/null || exit 14"
CITY = os.environ.get("GC_CITY") or "/srv/marble/city"
# One list with checks/classify.py, in the domain; no second copy to drift
# (home-manager-832c.6.7.1). Post-commit guard_violations stays in deploy.py
# because it inspects the committed diff inside the one-shot runner step (ADR-0003 §4).
from marble_core.domain.changes import ALWAYS_ALLOWED  # noqa: E402


def two_clones():
    """True once Marble's clone is not the state clone (ADR-0015 step 6): only
    then do the two lanes run. Until then every step behaves as before them."""
    return lanes_split(CLONE, MARBLE_CLONE)


def receipt_clone(receipt):
    """The clone a receipt's worktree was made from.

    Marble's clone when the receipt names it and it is not the state clone (a
    Marble-lane change after the split); the state clone otherwise, so a
    receipt that names any other repository fails its check as before.
    """
    named = (receipt or {}).get("repo")
    if named and two_clones() and same_clone(named, MARBLE_CLONE):
        return MARBLE_CLONE
    return CLONE


def worktree_identity():
    """The receipt identity that prepare published for this change's apply.

    Deploy carries the same metadata as prepare, so it must not fall back to
    its own bead id and find no receipt. Old passes without a receipt keep the
    shared clone; new passes fail closed when the named receipt is missing.
    """
    bead = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD")
    if not bead:
        return None
    receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
    wt.verify_identity(receipt, bead_id=bead, repo=receipt_clone(receipt))
    return bead, receipt


def marble_lane_identity():
    """The Marble side's receipt of a change in both lanes, or None.

    prepare.py publishes it under `<bead>.marble` only for a change in both
    lanes, so a missing receipt file means a one-lane change. A receipt that is
    there but does not verify raises: the push fails closed.
    """
    bead = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_WORKTREE_BEAD")
    if not bead or not two_clones():
        return None
    lane_bead = wt.marble_lane_bead(bead)
    pass_dir = os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR)
    if not wt.receipt_path(lane_bead, pass_dir).exists():
        return None
    receipt = wt.read_receipt(lane_bead, pass_dir=pass_dir)
    wt.verify_identity(receipt, bead_id=lane_bead, repo=MARBLE_CLONE)
    return lane_bead, receipt


try:
    RECEIPT = worktree_identity()
except (wt.ReceiptError, OSError, ValueError):
    RECEIPT = None
WORKTREE = RECEIPT[1]["path"] if RECEIPT else CLONE
RECEIPT_CLONE = receipt_clone(RECEIPT[1]) if RECEIPT else CLONE
MARBLE_LANE_ERROR = ""
try:
    MARBLE_LANE = marble_lane_identity()
except (wt.ReceiptError, OSError, ValueError) as e:
    MARBLE_LANE, MARBLE_LANE_ERROR = None, str(e)[:300]
MARBLE_WORKTREE = MARBLE_LANE[1]["path"] if MARBLE_LANE else None


def git_at(worktree, *args, check=True):
    """git in an explicit worktree."""
    proc = subprocess.run(["git", "-C", str(worktree), *args], capture_output=True, text=True, timeout=120)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()[-300:]}")
    return proc.stdout.strip()


def git(*args, check=True):
    """git in this change's worktree (its state side, for a change in both lanes)."""
    return git_at(WORKTREE, *args, check=check)


def marble_git(*args, check=True):
    """git in the Marble side's worktree of a change in both lanes."""
    return git_at(MARBLE_WORKTREE, *args, check=check)


def notice(subject, body, loud=True):
    """Tell Tao; never raises, and a mail that cannot go out now is kept."""
    return _common.notify(subject, body, loud,
                          f"marble-{re.sub(r'[^a-z]+', '-', subject.lower())[:40]}-{PASS}")


def live_claims():
    """Files and units someone changed on the live checkout by hand. A failed
    cd, git status or quadlet-drift run raises: a check that cannot run must
    not read as a clean checkout (quadlet-drift exits 1 for drift, 0 for none)."""
    proc = host(f"cd {STATE_REPO.host_checkout} && git status --porcelain=v1 --untracked-files=all --ignored=matching && "
                "{ out=$(./quadlet-drift.py </dev/null 2>&1); rc=$?; "
                "printf '%s\\n' \"$out\" | grep -E '^(DRIFT|MISSING|EXTRA)'; "
                "[ $rc -le 1 ] || { printf '%s\\n' \"$out\" | tail -5 >&2; exit 1; }; }", timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(f"cannot read the live checkout: {proc.stderr.decode(errors='replace')[-200:]}")
    units, status = set(), []
    for line in proc.stdout.decode(errors="replace").splitlines():
        if re.match(r"^(DRIFT|MISSING|EXTRA)\s", line):
            units.add(line.split()[1])
        elif line:
            status.append(line)
    return set(claims(status)), units


# Any path the guard treats as a test (unchanged since issue #33) and, narrower,
# a file name the test runner discovers (test_*.py and the like).
TEST_FILE = re.compile(r"(^|/)(tests?|.*test.*\.\w+)$")
TEST_NAME = re.compile(r"(^|/)[^/]*test[^/]*\.\w+$")
# A test the runner discovers: a Python `def test_…(` or a shell `test_…()`.
TEST_CASE = re.compile(r"^\s*(?:async\s+def\s+|def\s+|function\s+)?test\w*\s*\(", re.M)
HEALTH_KEY = re.compile(r"^\s*(HealthCmd|HealthInterval|HealthRetries|HealthStartPeriod|HealthTimeout)=")
# A health check switched off rather than removed (bead home-manager-832c.13.4):
# HealthCmd=none or an empty HealthCmd=, or the podman flags that do the same.
HEALTH_OFF = re.compile(r"^\s*HealthCmd=\s*(none)?\s*$|--no-healthcheck\b|--health-cmd[= ]+[\"']?none\b",
                        re.I)


def _unit_file(path):
    """Whether a path can carry a Quadlet unit's health check."""
    return (path == "openclaw.quadlets" or re.search(r"\.(container|pod|kube|build)$", path) is not None
            or re.search(r"\.d/[^/]+\.conf$", path) is not None)


def _health_cmds(text):
    """HealthCmd= lines per unit: openclaw.quadlets holds many units, each
    named by its # FileName= line; any other file is one unit."""
    counts = {}
    for part in re.split(r"^---\s*$", text or "", flags=re.M):
        name = re.search(r"^# FileName=(\S+?)\r?$", part, flags=re.M)
        key = name.group(1) if name else ""
        counts[key] = counts.get(key, 0) + len(re.findall(r"^\s*HealthCmd=", part, flags=re.M))
    return counts



def _is_local_image(image):
    img = (image or "").strip()
    if not img:
        return False
    first = img.split("/", 1)[0]
    return first == "localhost" or "/" not in img or ("." not in first and ":" not in first)


def _local_autoupdate_violations(path, text):
    """Refuse AutoUpdate=registry on locally-built (localhost/* or unqualified) images."""
    blocks = re.split(r"(?m)^(?=#\s*FileName=)", text) if path == "openclaw.quadlets" else [text]
    hits = []
    for block in blocks:
        if "[Container]" not in block:
            continue
        auto = _directive(block, "AutoUpdate")
        img = _directive(block, "Image")
        if auto and auto.strip().lower() == "registry" and _is_local_image(img):
            m = re.search(r"(?m)^#\s*FileName=(\S+)", block)
            unit = m.group(1) if m else path
            hits.append(f"sets AutoUpdate=registry on local image `{img}` in {unit}")
    return hits


def guard_violations(diff_range, files, git_fn=None):
    """Why the change must not deploy, or [] (ADR-0006 invariant 1).

    A test counts as deleted when it is deleted, renamed (R*) to a name or
    directory the runner does not discover, or left with no test in it; a
    health check counts as removed when a Health*= line goes, when HealthCmd
    is set to none or empty, when a later HealthCmd= overrides the unit's own,
    or when a drop-in sets one (bead home-manager-832c.13.4). git_fn is the git
    of the worktree to read, this change's own by default.
    """
    git = git_fn or globals()["git"]
    problems = []
    base, head = (re.split(r"\.\.\.?", diff_range, maxsplit=1) + ["HEAD"])[:2]
    changed = git("diff", "--name-status", "-M", diff_range).splitlines()
    allowed = set(files) | ALWAYS_ALLOWED
    for line in changed:
        status, path = line.split("\t", 1)
        old = path.split("\t")[0]
        path = path.split("\t")[-1]
        if path not in allowed:
            problems.append(f"{path} is not one of the change's files")
        if status.startswith("D") and TEST_FILE.search(path):
            problems.append(f"deletes the test {path}")
        elif (status.startswith("R") and TEST_FILE.search(old)
              and (old.rpartition("/")[0] != path.rpartition("/")[0]
                   or (TEST_NAME.search(old) and not TEST_NAME.search(path)))):
            problems.append(f"deletes the test {old} (renamed to {path})")
        elif status[:1] in ("M", "R") and TEST_FILE.search(path):
            before = len(TEST_CASE.findall(git("show", f"{base}:{old}", check=False)))
            if before and not TEST_CASE.findall(git("show", f"{head}:{path}", check=False)):
                problems.append(f"empties the test {path} ({before} test(s) before, none after)")
        if "watchdog" in old and (status.startswith("D") or (status.startswith("R") and "watchdog" not in path)):
            problems.append(f"deletes the watchdog's {old}")
    qdiff = git("diff", "-U0", diff_range, "--", "openclaw.quadlets").splitlines()
    removed_health = [l[1:] for l in qdiff if l.startswith("-") and not l.startswith("---") and HEALTH_KEY.match(l[1:])]
    added_health = [l[1:] for l in qdiff if l.startswith("+") and not l.startswith("+++") and HEALTH_KEY.match(l[1:]) and not HEALTH_OFF.search(l[1:])]
    removes = len(removed_health) > len(added_health)
    if removes:
        problems.append("removes a health check from openclaw.quadlets")
    for line in changed:
        status, path = line.split("\t", 1)
        old, path = path.split("\t")[0], path.split("\t")[-1]
        # One health message per file: a removal already refuses it.
        if status.startswith("D") or not _unit_file(path) or (removes and path == "openclaw.quadlets"):
            continue
        diff = git("diff", "-U0", diff_range, "--", path).splitlines()
        added = [l[1:] for l in diff if l.startswith("+") and not l.startswith("+++")]
        if path != "openclaw.quadlets" and any(HEALTH_KEY.match(l[1:]) for l in diff
                                               if l.startswith("-") and not l.startswith("---")):
            problems.append(f"removes a health check from {path}")
            continue
        if any(HEALTH_OFF.search(l) for l in added):
            problems.append(f"disables a health check in {path}")
            continue
        if not any(re.match(r"\s*HealthCmd=", l) for l in added):
            continue
        if re.search(r"\.d/[^/]+\.conf$", path):
            problems.append(f"overrides a health check with the drop-in {path}")
            continue
        now = _health_cmds(git("show", f"{head}:{path}", check=False))
        was = _health_cmds(git("show", f"{base}:{old}", check=False))
        over = sorted(u for u, n in now.items() if n > 1 and n > was.get(u, 0))
        if over:
            problems.append(f"overrides a health check in {path} ({', '.join(u or path for u in over)})")
    for line in changed:
        status, path = line.split("\t", 1)
        path = path.split("\t")[-1]
        if status.startswith("D") or not _unit_file(path):
            continue
        problems.extend(_local_autoupdate_violations(path, git("show", f"{head}:{path}", check=False)))
    return problems


def host_units(paths):
    """The change's systemd user units that the host copies into place."""
    return sorted(p for p in paths if p.startswith("systemd/user/"))


# The Quadlet bundle names each unit after its # FileName= line and its
# [Section], exactly as podman quadlet install does (see quadlet-drift.py).
BUNDLE = "openclaw.quadlets"
QUADLET_SUFFIXES = {"quadlets", "container", "volume", "network", "timer", "build", "image", "pod", "kube"}
QUADLET_UNITS = {"container": ".service", "volume": "-volume.service", "network": "-network.service",
                 "build": "-build.service", "image": "-image.service", "pod": "-pod.service",
                 "kube": "-kube.service", "timer": ".timer"}
# A unit's text names the stack's files through these directives; a Volume= or
# Mount= host source is a file or a directory the container reads in place.
UNIT_REF = re.compile(r"^(Volume|Mount|EnvironmentFile|SeccompProfile|ExecStartPre|ExecStartPost|"
                      r"ExecStart|WorkingDirectory|ReadOnlyPaths|ReadWritePaths)[ \t]*=[ \t]*(.*)$", re.M)


def _quadlet_kind(text):
    """The Quadlet section a bundle part defines (Container, Build, ...), or None
    when the text has none, as a systemd user unit has."""
    return next((k for k in re.findall(r"^\[(\w+)\]", text, flags=re.M)
                 if k.lower() in QUADLET_UNITS), None)


def _quadlet_units(quadlet_dir):
    """(unit name, text) for every unit the Quadlet bundle in quadlet_dir defines."""
    root = Path(quadlet_dir)
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        if not path.is_file() or path.suffix.lstrip(".") not in QUADLET_SUFFIXES:
            continue
        text = path.read_text(errors="replace")
        if path.name != BUNDLE:
            unit = QUADLET_UNITS.get(path.suffix.lstrip("."))
            if unit:
                yield path.name.removesuffix(path.suffix) + unit, text
            continue
        for part in re.split(r"^---[ \t]*\r?$", text, flags=re.M):
            name = re.search(r"^# FileName=(\S+?)\r?$", part, flags=re.M)
            kind = _quadlet_kind(part)
            if name and kind:
                yield name.group(1) + QUADLET_UNITS[kind.lower()], part


def _systemd_units(unit_dir):
    """(unit name, text) for every systemd user unit, each drop-in appended to
    the unit it belongs to. An instance template (name@.service) has no unit to
    act on without an instance, so it is left out, and so is a type-wide
    drop-in directory (service.d/, ticket #1105): it belongs to every service
    and names none."""
    texts = {}
    root = Path(unit_dir)
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        if path.is_file():
            names = [path.name]
        elif path.is_dir() and path.name.endswith(".d"):
            names = [path.name.removesuffix(".d")]
        else:
            continue
        if any("@" in name or "." not in name for name in names):
            continue
        for name in names:
            parts = [path] if path.is_file() else sorted(p for p in path.iterdir() if p.is_file())
            texts.setdefault(name, []).extend(p.read_text(errors="replace") for p in parts)
    for name in sorted(texts):
        yield name, "\n".join(texts[name])


def _unit_texts(quadlet_dir, unit_dir):
    """unit name -> the text of its Quadlet section and its systemd unit file."""
    texts = {}
    for unit, text in list(_quadlet_units(quadlet_dir)) + list(_systemd_units(unit_dir)):
        texts.setdefault(unit, []).append(text)
    return {unit: "\n".join(parts) for unit, parts in sorted(texts.items())}


def _in_stack(value):
    """The path inside the stack that a unit's file name points at, or None.

    Units name host files absolutely (/var/home/..., /home/..., %h/...), while a
    change's paths are relative to the repository that the live checkout holds
    under STACK_NAME (openclaw-config). The remainder after that directory name
    is the changed path, so calendar/radicale-config maps to the unit whose
    Volume= names ~/openclaw-config/calendar/radicale-config. The name of the
    copy being read does not count: a pass worktree is named after
    its bead. A pinned path, ~/.local/share/openclaw-host/<current or sha>/x,
    is the stack path x.
    """
    value = value.strip().strip("\"'")
    value = value.replace("%h", "~").replace("${HOME}", "~")
    if not (value.startswith("/") or value.startswith("~/")):
        return None
    parts = [p for p in value.split("/") if p not in ("", ".", "~")]
    for i, part in enumerate(parts):
        if part == STACK_NAME:
            return "/".join(parts[i + 1:]) or None
        if part == PIN_NAME:
            return "/".join(parts[i + 2:]) or None
    return None


def _stack_refs(text):
    """(directive, stack path) for each stack file a unit's text reads: a Volume=
    or Mount= host source, an EnvironmentFile= or SeccompProfile=, and an
    absolute path in ExecStart*."""
    for key, value in UNIT_REF.findall(text):
        if key == "Volume":
            candidates = [value.split(":", 1)[0]]
        elif key == "Mount":
            fields = dict((f.split("=", 1) + [""])[:2] for f in value.split(",") if "=" in f)
            candidates = [fields.get("source") or fields.get("src") or ""]
        else:
            candidates = [value] + re.findall(r"[^\s'\"]+", value)
        for candidate in candidates:
            rel = _in_stack(candidate.lstrip("-"))
            # A whole ExecStart= value is a command line, so cut its arguments:
            # only the word that names a file is a path inside the stack.
            if rel and not re.search(r"\s", rel):
                yield key, rel


def _references(text):
    """The stack files a unit's text reads, whichever directive names them."""
    return {rel for _, rel in _stack_refs(text)}


def _directive(text, key):
    """The value of a unit's last Key= line, or None when it has none."""
    values = re.findall(rf"^{key}[ \t]*=[ \t]*(.*?)\r?$", text, flags=re.M)
    return (values[-1].strip() or None) if values else None


def _unit_of_path(path):
    """The systemd user unit a changed path defines, or None. A drop-in
    (foo.service.d/x.conf) belongs to its unit; an instance template has none."""
    name = path.removeprefix("systemd/user/").split("/")[0].removesuffix(".d")
    if "@" in name or not name.endswith((".service", ".timer", ".socket")):
        return None
    return name


def _reading_map(paths, *, quadlet_dir, unit_dir, stack_root):
    """Why each unit is on the list: unit -> the changed files it reads.

    Every unit is read from the checkout at the pushed commit, never from a hand
    list. A changed unit or Quadlet definition file counts as read by the unit it
    defines; the bundle itself is not, because a section of the bundle cannot be
    told from its paths alone (its change's named units are restarted instead).

    Requires= and After= do not cascade: a unit that depends on an affected unit
    is not itself restarted. The bundle and the host units already keep the
    restartable pairs explicit (calino.service Wants=/After=radicale.service, and
    a change names the units it needs); cascading would restart most of the stack
    from one shared.env change for no evidence that order needs it.
    """
    reasons = {}
    for unit, text in _unit_texts(quadlet_dir, unit_dir).items():
        refs = _references(text)
        hits = [p for p in paths if any(p == r or p.startswith(r + "/") for r in refs)]
        if hits:
            reasons.setdefault(unit, []).extend(hits)
    for path in paths:
        if path.startswith("systemd/user/"):
            unit = _unit_of_path(path)
        elif path != BUNDLE and Path(path).suffix.lstrip(".") in QUADLET_SUFFIXES:
            suffix = QUADLET_UNITS.get(Path(path).suffix.lstrip("."))
            unit = Path(path).name.removesuffix(Path(path).suffix) + suffix if suffix else None
        else:
            unit = None
        if unit:
            reasons.setdefault(unit, []).append(path)
    return {unit: sorted(set(hits)) for unit, hits in sorted(reasons.items())}


def units_reading(paths, *, quadlet_dir=None, unit_dir=None, stack_root=None):
    """The units that read a changed file, sorted and deterministic.

    A bind-mounted config file, an environment file, a seccomp profile, a script
    a unit starts, or a changed unit file itself all put that unit here: the
    deploy restarts it, so the check sees the new file and not the old process
    (a Radicale config-only change once reported "applied" and crash-looped
    later, ticket home-manager-832c.5.2). Reads the checkout only: file reads,
    no systemctl. Defaults are the worktree's bundle and systemd/user, and the
    worktree itself as the stack root.
    """
    root = Path(stack_root or WORKTREE)
    return sorted(_reading_map(list(paths), quadlet_dir=Path(quadlet_dir or root),
                               unit_dir=Path(unit_dir or root / "systemd" / "user"),
                               stack_root=root))


# Timers the host's systemd ships (/usr/lib/systemd/user) that the repo only
# adds drop-ins to, so their .timer has no text here. A drop-in change to
# podman-auto-update.service must not restart it: that runs podman auto-update
# on the spot, outside its window and before the backups (bead
# home-manager-832c.8.8.1).
VENDOR_TIMERS = frozenset({"podman-auto-update.timer"})


def unit_kinds(units, *, quadlet_dir, unit_dir):
    """How each unit may be acted on, read from the unit text and files.

    "timer": a .timer, or a unit with a matching .timer, in the repo or among
    the host's VENDOR_TIMERS. It is never restarted
    or started: the reload keeps its schedule, and starting it would run backup
    or rebuild work on the spot. "oneshot": Type=oneshot, or a quadlet .build
    unit (-build.service). It is started once, never restarted, because a
    restart of a finished oneshot re-runs the work. "service": restarted.
    """
    texts = _unit_texts(quadlet_dir, unit_dir)
    timers = {unit for unit in texts if unit.endswith(".timer")} | VENDOR_TIMERS
    kinds = {}
    for unit in units:
        base = unit.removesuffix(".timer").removesuffix(".service")
        if unit.endswith(".timer") or f"{base}.timer" in timers:
            kinds[unit] = "timer"
        elif unit.endswith("-build.service") or re.search(r"^Type=oneshot$", texts.get(unit, ""), re.M):
            kinds[unit] = "oneshot"
        else:
            kinds[unit] = "service"
    return kinds


def unit_map(*, quadlet_dir=None, unit_dir=None, stack_root=None):
    """Every unit the checkout defines, with the facts a plan may not guess.

    classify names units and files, so this map is its only source of those
    names (ticket home-manager-832c.5.7: pass ma-piu11 named calendar units
    that do not exist). One entry for each unit the bundle and systemd/user
    define, read with the same parser as units_reading:

    - section: the Quadlet section that defines it (Container, Build, ...), or
      null for a systemd user unit, which has none;
    - image: its Image=, or a [Build] unit's ImageTag=, or null;
    - auto_update: its AutoUpdate= setting, or null;
    - files: the host files it reads, as paths from the stack root;
    - environment_files: the EnvironmentFile= paths among them;
    - health_cmd: whether it has a HealthCmd=;
    - type: its Type=, or null;
    - timer: whether a .timer runs it, so the deploy leaves it on its schedule.

    Defaults are the worktree's bundle and systemd/user, as units_reading.
    """
    root = Path(stack_root or WORKTREE)
    qdir = Path(quadlet_dir or root)
    udir = Path(unit_dir or root / "systemd" / "user")
    texts = _unit_texts(qdir, udir)
    kinds = unit_kinds(list(texts), quadlet_dir=qdir, unit_dir=udir)
    units = {}
    for unit, text in texts.items():
        refs = list(_stack_refs(text))
        units[unit] = {
            "section": _quadlet_kind(text),
            "image": _directive(text, "Image") or _directive(text, "ImageTag"),
            "auto_update": _directive(text, "AutoUpdate"),
            "files": sorted({rel for key, rel in refs if key != "EnvironmentFile"}),
            "environment_files": sorted({rel for key, rel in refs if key == "EnvironmentFile"}),
            "health_cmd": _directive(text, "HealthCmd") is not None,
            "type": _directive(text, "Type"),
            "timer": kinds[unit] == "timer",
        }
    return units


def restart_units(paths, units, *, quadlet_dir=None, unit_dir=None, stack_root=None):
    """The units to act on after a deploy: every unit that reads a changed file,
    plus the change's named units when the change touched the Quadlet bundle or
    a systemd user unit (the earlier rule, kept). A change to the city or the
    docs alone restarts nothing: marble.service runs this step."""
    reading = units_reading(paths, quadlet_dir=quadlet_dir, unit_dir=unit_dir, stack_root=stack_root)
    if units and (BUNDLE in paths or host_units(paths)):
        reading += [u for u in units if u not in reading]
    return sorted(reading)


def _why(action, unit, hits, note):
    """The line the script prints before it acts: by path which unit, and why."""
    why = ", ".join(hits or ())
    return f"{action} {unit}: {why} ({note})" if why else f"{action} {unit} ({note})"


# The fleet-maintenance files that live outside the checkout, with the mode
# each is installed with (quadlet-drift.py HOST_FILES compares the same set).
# 2026-12-20: a change to mother_recovery.py was pushed but never installed,
# and host-drift.service failed for 10 hours until someone copied it by hand.
FLEET_CHECKPOINT = {"mother_checkpoint.py": "0500", "mother_recovery.py": "0500",
                    "checkpoint-heartbeat.sh": "0500", "README.md": "0400"}
FLEET_HOME = "~/.local/share/fleet-maintenance"


def fleet_files(paths):
    """(path, installed path, mode) for each changed fleet-maintenance host file."""
    found = []
    for path in sorted(set(paths)):
        name = path.removeprefix("fleet-maintenance/")
        if name == path:
            continue
        if name in FLEET_CHECKPOINT:
            found.append((path, f"{FLEET_HOME}/checkpoint/{name}", FLEET_CHECKPOINT[name]))
        elif name.startswith("swamp/") and Path(WORKTREE, path).is_file():
            found.append((path, f"{FLEET_HOME}/{name}", "0644"))
    return found


def host_script(paths, units, *, quadlet_dir=None, unit_dir=None, stack_root=None,
                restart=None, kinds=None):
    """The bash script that fast-forwards the live checkout and installs what
    the commits touched. Exit codes: 10 fast-forward, 11 drift, 12 install,
    13 restart or start, 14 pin. Every deploy pins the commit it pulled
    (PIN_STEP), before any unit is copied or acted on.

    restart and kinds are the deploy's own record of what it restarted and how
    each unit may be acted on. The undo step hands them back, so putting the old
    version back acts on the same units the forward deploy did, even though the
    reverted tree no longer defines a unit the change added.
    """
    paths = list(paths)  # read twice below: restart_units sees every path
    root = Path(stack_root or WORKTREE)
    qdir = Path(quadlet_dir or root)
    udir = Path(unit_dir or root / "systemd" / "user")
    quadlets = BUNDLE in paths
    copies = host_units(paths)
    if restart is None:
        restart = restart_units(paths, units, quadlet_dir=qdir, unit_dir=udir, stack_root=root)
    else:
        restart = sorted(restart)
    reasons = _reading_map(paths, quadlet_dir=qdir, unit_dir=udir, stack_root=root)
    read = unit_kinds(restart, quadlet_dir=qdir, unit_dir=udir)
    kinds = {u: (kinds or {}).get(u) or read[u] for u in restart}
    script = ["set -u", f"cd {STATE_REPO.host_checkout}",
              "drift=$(./quadlet-drift.py </dev/null 2>&1); d=$?",
              "git pull -q --ff-only || exit 10", PIN_STEP]
    fleet = fleet_files(paths)
    for path, target, mode in fleet:
        script += [f"install -D -m {mode} {path} {target} || exit 12"]
    if fleet:
        # host-drift.service compares these files once a day; run it now so a
        # fixed drift clears at once. It is a read-only check, so a second run
        # costs nothing; its own OnFailure= alert reports any drift left.
        script += ["systemctl --user start host-drift.service || true"]
    if quadlets:
        script += ["[ $d -eq 0 ] || { printf '%s\\n' \"$drift\"; exit 11; }",
                   "podman quadlet install openclaw.quadlets --replace </dev/null >/dev/null || exit 12",
                   "./quadlet-drift.py --prune </dev/null >/dev/null || exit 12",
                   "systemctl --user daemon-reload || exit 12"]
    for p in copies:
        rel = p.removeprefix("systemd/user/")
        script += [f"install -D -m 644 {p} ~/.config/systemd/user/{rel} || exit 12"]
    if copies:
        script += ["systemctl --user daemon-reload || exit 12"]
    # Act on each affected unit once, in a fixed order, and say why: the paths
    # the unit reads follow its name. A timer keeps its schedule (the reload
    # above is all it needs); a oneshot without a timer is started once, because
    # a restart of finished work runs it again (a backup, a build); anything else
    # is restarted.
    skip = [u for u in restart if kinds[u] == "timer"]
    oneshot = [u for u in restart if kinds[u] == "oneshot"]
    services = [u for u in restart if kinds[u] == "service"]
    for u in skip:
        note = "a timer, left on its schedule" if u.endswith(".timer") else "oneshot on a timer, left to it"
        script += ["echo " + shlex.quote(_why("skip", u, reasons.get(u), note))]
    for u in oneshot:
        script += ["echo " + shlex.quote(_why("start", u, reasons.get(u), "oneshot, not restarted"))]
    for u in services:
        note = ("reads a changed file" if reasons.get(u) else
                "named by the change, and the bundle or a unit file changed")
        script += ["echo " + shlex.quote(_why("restart", u, reasons.get(u), note))]
    if oneshot:
        # A unit that an undo removed has nothing to start (issue #232); a unit
        # that fails to start fails the deploy, so its check reports it.
        script += ["for u in " + " ".join(map(shlex.quote, oneshot)) + "; do",
                   '  [ "$(systemctl --user show -P LoadState -- "$u")" = not-found ] && continue',
                   '  systemctl --user start -- "$u" || exit 13',
                   "done"]
    if services:
        # Restart only the units that still exist: an undo that reverts an added
        # unit removes it, so it has nothing to restart (issue #232). A unit that
        # is missing after a forward deploy fails the change's check instead.
        script += ["set --", "for u in " + " ".join(map(shlex.quote, services)) + "; do",
                   '  [ "$(systemctl --user show -P LoadState -- "$u")" = not-found ] || set -- "$@" "$u"',
                   "done",
                   '[ $# -eq 0 ] || systemctl --user restart -- "$@" || exit 13']
    return "\n".join(script)


def city_apply(source, sha):
    """Apply marble/city from the pushed source, then prove nothing drifted.

    The source is the worktree the pass pushed from, never the shared clone:
    on 2026-11-28 the live city ran an old factory-upgrade.py because
    city-apply.sh changed into the clone, which lagged main. The script is run
    from the source too, so an old copy of the script cannot apply new files.
    """
    script = str(Path(source) / "marble" / "city-apply.sh")
    env = {**os.environ, "MARBLE_SRC": str(source), "MARBLE_SRC_SHA": sha}
    try:
        out = subprocess.run([script], cwd=str(source), env=env, capture_output=True,
                             text=True, timeout=90)
        if out.returncode != 0:
            return (f"city-apply.sh could not apply {sha[:9]} from {source} "
                    f"(exit {out.returncode}): {clip((out.stdout or '') + (out.stderr or ''), 300, tail=True)}")
        chk = subprocess.run([script, "--check"], cwd=str(source), env=env, capture_output=True,
                             text=True, timeout=45)
    except (OSError, subprocess.SubprocessError) as e:
        return f"city-apply.sh could not run from {source}: {clip(e, 200, tail=True)}"
    if chk.returncode != 0 or "no drift" not in (chk.stdout or ""):
        return (f"city-apply.sh --check reports drift after applying {sha[:9]} from {source}; "
                f"the live city does not match the pushed commit: "
                f"{clip((chk.stdout or '') + (chk.stderr or ''), 300, tail=True)}")
    return None


# Under the step budget (run-step.py, home-manager-832c.5.8). The push runs in
# its own step since home-manager-832c.5.8.1, so the install gets this in full;
# _common.budget still cuts it, and city_apply after it, to what is left.
INSTALL_TIMEOUT = 120


def deploy(paths, units, sha=None, source=None):
    """Fast-forward the live checkout and install what the commits touched.

    A change to marble/city is then applied from source, this change's
    worktree by default (the Marble side's worktree for a change in both lanes).

    Once the lanes are split (ADR-0015 step 6) this is the state lane's deploy
    only: a marble/ path here is refused, because the host checkout it pulls
    has no marble/. The Marble lane goes to the city alone (marble_city_apply).
    """
    marble_paths = [p for p in paths if lanes.lane(p) == lanes.MARBLE]
    if marble_paths and two_clones():
        return (f"the state lane's deploy was given Marble-lane paths ({', '.join(marble_paths[:5])}); "
                f"the host checkout has no marble/ once Marble has its own repository, so nothing "
                f"was installed")
    try:
        proc = host(host_script(paths, units), timeout=INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        return f"the install did not finish in the {e.timeout:.0f}s left to the deploy step"
    err = clip((proc.stdout + proc.stderr).decode(errors="replace"), 400, tail=True)
    if proc.returncode == 10:
        notice("a deploy stopped: the fast-forward failed",
               f"Pass {PASS} pushed to main, but `git pull --ff-only` in {STATE_REPO.host_checkout} failed, so "
               f"the deploy installed nothing. {clip(err, 300, tail=True)}")
        return "the fast-forward of the live checkout failed"
    if proc.returncode == 11:
        return f"the drift check shows units another agent changed: {clip(err, 200, tail=True)}"
    if proc.returncode == 14:
        return f"pinning the pulled commit for the host units (host/host-pin.sh) failed: {err}"
    if proc.returncode != 0:
        return f"the install failed (exit {proc.returncode}): {err}"
    if any(p.startswith("marble/city/") for p in paths):
        if source is not None:
            return city_apply(source, sha)
        return city_apply(WORKTREE, sha or git("rev-parse", "HEAD"))
    return None


def needs_host(paths, units=(), restart=None):
    """True when these paths need the host script: a state-lane path, or a
    Marble-lane path that a host unit reads from the state checkout, found
    from the units' Volume= lines (restart_units). The marble unit's bind
    mounts of marble/entrypoint.sh, ssh_config and known_hosts that made such
    paths are being removed (the image's COPY is the only source), so a
    Marble-lane change is applied to the city alone; once the lanes are split
    deploy() refuses a marble/ path that still gets here."""
    if any(lanes.lane(p) == lanes.STATE for p in paths):
        return True
    return bool(restart_units(paths, list(units)) if restart is None else restart)


def marble_city_apply(paths, source, sha):
    """Apply a Marble-lane change to the city from its worktree, or None when
    it touches no city file. No host script: nothing on the host reads it."""
    if any(p.startswith("marble/city/") for p in paths):
        return city_apply(source, sha)
    return None


def gate_backups(paths, restart):
    """The backup gate's report when this deploy creates a migrate-on-start app
    again, or None when it creates none of them.

    The unit's definition is its Quadlet section or its systemd file: a change to
    either makes the deploy create the container again, so the data must have
    been copied after the last time that happened: the later of main's last
    change to the definition (its own section, its systemd file and the stack
    files it reads, never another app's section: bead home-manager-832c.8.12)
    and the unit's last start on the host (backup_gate.baseline). A unit whose
    database is in the logical dumps also needs a passing restore-test receipt no
    older than 7 d (backup_gate.restore_receipt, bead home-manager-832c.8.8.2.1).
    Reading the start times, the jobs and that receipt are the only calls out,
    and only when a unit is affected.
    """
    rows = backup_gate.load()
    root = Path(WORKTREE)
    try:
        after = backup_gate.sections((root / BUNDLE).read_text(errors="replace"))
    except OSError:
        after = {}
    before = backup_gate.sections(git("show", f"origin/main:{BUNDLE}", check=False))
    rewritten = backup_gate.changed(before, after, paths, _unit_of_path)
    affected = sorted(set(restart) & set(rows) & set(rewritten))
    if not affected:
        return None
    texts = _unit_texts(root, root / "systemd" / "user")
    reads = {unit: sorted(_references(texts.get(unit, ""))) for unit in affected}
    since = {unit: {"at": 0, "why": "unknown"} for unit in affected}
    try:
        # git must answer: a failed git is GitFailed (fail closed), never "no change".
        since = backup_gate.baseline(affected, git_fn=git, host_fn=host, reads=reads)
        jobs = backup_gate.jobs()
        # The restore test's receipt (bead home-manager-832c.8.8.2.1), read only
        # when a unit's database is in the dumps it restores.
        restore = (backup_gate.restore_receipt(host)
                   if any(backup_gate.uses_dump(rows[unit]) for unit in affected) else None)
    except backup_gate.Unavailable as e:
        return backup_gate.unavailable(affected=affected, determination=rows, changed=rewritten,
                                       since=since, error=e)
    return backup_gate.evaluate(affected=affected, determination=rows, changed=rewritten, since=since,
                                text=texts,
                                previous=before, jobs=jobs, worktree=root, restore=restore)


def gate_owner_keep(diff_range="origin/main..HEAD", git_fn=None):
    """The owner-keep gate's report when the change touches a file whose main
    text carries a `# owner-keep:` marker, or None when it touches none.

    Each changed file is read on both sides (a rename from its old name, a
    deleted file as empty) and owner_keep.problems compares them, per unit
    section in openclaw.quadlets and as one section anywhere else. A side git
    cannot read raises RuntimeError: the caller refuses, it never assumes the
    marker is gone or kept. git_fn is the git of the worktree to read.
    """
    git = git_fn or globals()["git"]
    base, head = (re.split(r"\.\.\.?", diff_range, maxsplit=1) + ["HEAD"])[:2]
    found = []
    for line in git("diff", "--name-status", "-M", diff_range).splitlines():
        status, rest = line.split("\t", 1)
        old, new = rest.split("\t")[0], rest.split("\t")[-1]
        if status.startswith("A"):
            continue
        before = git("show", f"{base}:{old}")
        if owner_keep.PREFIX not in before:
            continue
        after = "" if status.startswith("D") else git("show", f"{head}:{new}")
        found += owner_keep.problems(before, after, file=old, bundle=old == BUNDLE)
    return owner_keep.report(found) if found else None


def result(outcome, res, change, summary, gc=None, cleanup=True, **extra):
    """Close the step with marble.result res. cleanup=False keeps the change's
    worktree: a push that went out leaves it for the deploy step, which installs
    and applies from it (bead home-manager-832c.5.8.1)."""
    meta = {"marble.result": res, "marble.change": change["change_id"], "marble.class": change["class"],
            "marble.title": change["title"], "marble.issue": change.get("issue", "")}
    meta.update({f"marble.{k}": v for k, v in extra.items()})
    meta.update(gc or {})
    try:
        if not RECEIPT:
            raise wt.ReceiptError("no worktree receipt was handed to deploy")
        bead, saved = RECEIPT
        receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
        if receipt["attempt_id"] != saved["attempt_id"]:
            raise wt.ReceiptError("the worktree receipt changed during deploy")
        if cleanup and receipt["cleanup"] != "done":
            receipt = (wt.cleanup(bead) if RECEIPT_CLONE == CLONE
                       else wt.cleanup(bead, repo=RECEIPT_CLONE))
        meta["marble.worktree_cleanup"] = receipt["cleanup"] if cleanup else "kept"
    except (wt.ReceiptError, OSError, ValueError) as e:
        meta["marble.worktree_cleanup"] = "pending"
        meta["gc.failure_reason"] = wt.FAIL_CLOSED
        meta["marble.worktree_cleanup_error"] = str(e)[:200]
    if MARBLE_LANE:
        try:
            bead, saved = MARBLE_LANE
            receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
            if receipt["attempt_id"] != saved["attempt_id"]:
                raise wt.ReceiptError("the Marble side's worktree receipt changed during deploy")
            if cleanup and receipt["cleanup"] != "done":
                receipt = wt.cleanup(bead, repo=MARBLE_CLONE)
            meta["marble.marble_worktree_cleanup"] = receipt["cleanup"] if cleanup else "kept"
        except (wt.ReceiptError, OSError, ValueError) as e:
            meta["marble.marble_worktree_cleanup"] = "pending"
            meta["gc.failure_reason"] = wt.FAIL_CLOSED
            meta["marble.marble_worktree_cleanup_error"] = str(e)[:200]
    done(outcome, summary, meta)


# The push step hands the deploy step what it pushed through this file in the
# pass directory: a step's metadata reaches only its own process. It is written
# before `git push` with state "pushing", so a push step killed after the push
# still lets the deploy step find the commit on main and install it.
def push_record_path(cid):
    return PASS_DIR / f"push-{re.sub(r'[^A-Za-z0-9._-]+', '_', cid)}.json"


def write_push_record(cid, **fields):
    path = push_record_path(cid)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"pass": PASS, "change": cid, **fields}, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def read_push_record(cid):
    """The push step's record for this change in this pass, or None."""
    try:
        record = json.loads(push_record_path(cid).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("pass") != PASS or record.get("change") != cid:
        return None
    return record


def push_closed(outcome, res, change, summary, gc=None, **extra):
    """Close the push step without a push: record why for the deploy step,
    and clean the worktree up, since nothing will be installed from it."""
    try:
        write_push_record(change["change_id"], result=res, summary=summary)
    except OSError:
        pass  # the deploy step treats a missing record as nothing pushed
    result(outcome, res, change, summary, gc=gc, **extra)


def load_change(cid):
    try:
        return next(c for c in json.loads((PASS_DIR / "plan.json").read_text())["changes"]
                    if c["change_id"] == cid)
    except (OSError, ValueError, StopIteration, KeyError) as e:
        done("fail", f"Change {cid!r} is not in plan.json: {e}")


def verify_worktree():
    """Fail closed unless the worktree still matches prepare's exact receipt."""
    bead, saved = RECEIPT
    receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
    wt.verify_identity(receipt, bead_id=bead, repo=RECEIPT_CLONE, expected_path=WORKTREE,
                       expected_branch=saved["branch"])
    wt.verify(bead_id=bead, receipt=receipt, repo=RECEIPT_CLONE)


def verify_marble_worktree():
    """The same check for the Marble side's worktree of a change in both lanes."""
    bead, saved = MARBLE_LANE
    receipt = wt.read_receipt(bead, pass_dir=os.environ.get("MARBLE_PASS_DIR") or str(PASS_DIR))
    wt.verify_identity(receipt, bead_id=bead, repo=MARBLE_CLONE, expected_path=MARBLE_WORKTREE,
                       expected_branch=saved["branch"])
    wt.verify(bead_id=bead, receipt=receipt, repo=MARBLE_CLONE)


def commit_link(lane, sha):
    """The Forgejo link of a commit in its lane's repository."""
    return f"{FORGEJO_WEB}/{MARBLE_SLUG if lane == lanes.MARBLE else REPO}/commit/{sha}"


# Under one step's budget (run-step.py, home-manager-832c.5.8): the push step
# runs fetch, the live claims (90 s), the guards, the backup gate and this push.
PUSH_TIMEOUT = 120


def foreign_commits(commits, tag, git_fn):
    """The commits that are not Marble's own for this change (short shas).
    git_fn is the git of the worktree they are in, this change's own by default."""
    git_fn = git_fn or globals()["git"]
    return [sha[:9] for sha in commits
            if git_fn("log", "-1", "--format=%an", sha) != "Marble"
            or tag not in [l.strip() for l in git_fn("log", "-1", "--format=%B", sha).splitlines()]]


def owner_keep_refusal(change, diff_range, git_fn):
    """Close the push as failed when the owner-keep gate refuses one lane."""
    try:
        kept = gate_owner_keep(diff_range, git_fn=git_fn)
    except RuntimeError as e:
        kept = {"state": "refused", "reason": owner_keep.REFUSED, "problems": [],
                "message": f"Owner-keep gate could not read the change, so it refuses it: {e}"}
    if kept:
        kept_path = PASS_DIR / "owner-keep.json"
        kept_path.write_text(json.dumps(kept, indent=1, sort_keys=True) + "\n")
        print(f"owner-keep: {kept['message']}", file=sys.stderr)
        push_closed("fail", "failed", change, f"{change['title']}: not deployed: {kept['message']}",
                    owner_keep=kept_path.name,
                    gc={"gc.failure_class": "hard", "gc.failure_reason": kept["reason"]})


def push_worktree(worktree):
    """`git push origin HEAD:main` from one worktree."""
    return subprocess.run(["git", "-C", str(worktree), "push", "-q", "origin", "HEAD:main"],
                          capture_output=True, text=True, timeout=PUSH_TIMEOUT)


def push_main(before_push=None):
    """The push step (marble.step=push, assets/steps/push.py): guard the
    change and push it to main. Installing it is the deploy step's job, in its
    own step budget (bead home-manager-832c.5.8.1).

    before_push(paths, units, restart) runs once every gate has passed, just
    before the push; a string it returns refuses the push with that reason.
    marble-migration copies the database into its new volume there (#1114).

    While Marble's clone is the state clone (until ADR-0015 step 6) this is the
    whole push, as before the lanes; once they are two clones push_lanes
    pushes each lane."""
    if two_clones():
        return push_lanes(before_push)
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")
    change = load_change(cid)
    files = [f for f in change["files"].split(",") if f]
    units = [u for u in change["units"].split(",") if u]
    git("fetch", "-q", "origin")
    if RECEIPT:
        # Fail closed before a push if the worktree no longer matches the
        # exact receipt published by prepare.
        verify_worktree()
    commits = git("rev-list", "--reverse", "origin/main..HEAD").split()
    # The guard below must be complete before anything is pushed. If the
    # worktree receipt is gone, deploy cannot ship a commit as this change.
    if not RECEIPT:
        done("fail", f"Deploy {cid} has no worktree receipt; no commit was pushed.",
             {"marble.worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    if not commits:
        push_closed("skipped", "skipped", change, f"{change['title']}: the apply step made no commit.")
    diff_range = "origin/main..HEAD"
    paths = git("diff", "--name-only", diff_range).split()
    try:
        claimed_files, claimed_units = live_claims()
    except RuntimeError as e:
        push_closed("fail", "failed", change, f"{change['title']}: {e}")
    hit = sorted(set(paths) & claimed_files)
    busy = sorted({u.rsplit(".", 1)[0] for u in units} & {u.rsplit(".", 1)[0] for u in claimed_units})
    problems = guard_violations(diff_range, files)
    if hit or busy or problems:
        why = sentences(([f"another agent's claim on {', '.join(hit + busy)}"] if hit or busy else []) + problems)
        push_closed("skipped", "skipped", change, f"{change['title']}: not deployed: {why}",
                    claims=", ".join(hit + busy))
    # Only this change's own commits go out: authored as Marble and tagged by
    # its apply step. A model session that outlived an earlier pass can commit
    # into the clone too; its commits carry another tag, or none.
    tag = f"Marble-Change: {PASS}/{cid}"
    foreign = [sha[:9] for sha in commits
               if git("log", "-1", "--format=%an", sha) != "Marble"
               or tag not in [l.strip() for l in git("log", "-1", "--format=%B", sha).splitlines()]]
    if foreign:
        push_closed("skipped", "skipped", change, f"{change['title']}: not deployed: the commits "
                    f"{', '.join(foreign)} are not Marble's commits for this change (no '{tag}').")

    try:
        kept = gate_owner_keep(diff_range)
    except RuntimeError as e:
        kept = {"state": "refused", "reason": owner_keep.REFUSED, "problems": [],
                "message": f"Owner-keep gate could not read the change, so it refuses it: {e}"}
    if kept:
        kept_path = PASS_DIR / "owner-keep.json"
        kept_path.write_text(json.dumps(kept, indent=1, sort_keys=True) + "\n")
        print(f"owner-keep: {kept['message']}", file=sys.stderr)
        push_closed("fail", "failed", change, f"{change['title']}: not deployed: {kept['message']}",
                    owner_keep=kept_path.name,
                    gc={"gc.failure_class": "hard", "gc.failure_reason": kept["reason"]})

    restart = restart_units(paths, units)
    # Claim beads (ticket #1106): a fault agent that holds one of these units
    # gets it; this change is dropped before anything is pushed.
    try:
        held = unit_claims.held_by_others(set(units) | set(restart), holder=PASS)
    except unit_claims.ClaimError as e:
        push_closed("fail", "failed", change, f"{change['title']}: cannot read the claim beads: {e}")
    if held:
        push_closed("skipped", "skipped", change,
                    f"{change['title']}: not deployed: another agent's claim on {', '.join(held)}",
                    claims=", ".join(held))
    report = gate_backups(paths, restart)
    if report:
        gate_path = PASS_DIR / "backup-gate.json"
        gate_path.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
        print(f"backup-gate: {report['message']}", file=sys.stderr)
        if report["state"] != "allowed":
            push_closed("fail", "failed", change, f"{change['title']}: {report['message']}",
                        backup_gate=gate_path.name,
                        gc={"gc.failure_class": "hard", "gc.failure_reason": report["reason"]})

    if before_push:
        why = before_push(paths, units, restart)
        if why:
            push_closed("fail", "failed", change, f"{change['title']}: not deployed: {why}",
                        gc={"gc.failure_class": "hard", "gc.failure_reason": "before_push_refused"})
    base = git("rev-parse", "origin/main")
    head = git("rev-parse", "HEAD")
    write_push_record(cid, result="pushing", base=base, head=head, paths=paths, units=units,
                      restart=restart, gate=report["message"] if report else "")
    push = subprocess.run(["git", "-C", WORKTREE, "push", "-q", "origin", "HEAD:main"], capture_output=True,
                          text=True, timeout=PUSH_TIMEOUT)
    if push.returncode != 0:
        push_closed("fail", "failed", change, f"{change['title']}: the push failed: {push.stderr.strip()[-200:]}")
    write_push_record(cid, result="pushed", base=base, head=head, paths=paths, units=units,
                      restart=restart, gate=report["message"] if report else "")
    gate = {"backup_gate": "backup-gate.json"} if report else {}
    result("pass", "pushed", change, f"{change['title']}: pushed {head[:9]} to main; the deploy step installs it.",
           cleanup=False, commit=head, **gate)


def push_lanes(before_push=None):
    """push_main once Marble's clone is not the state clone: guard the
    change and push it to main. Installing it is the deploy step's job, in its
    own step budget (bead home-manager-832c.5.8.1).

    before_push(paths, units, restart) runs once every gate has passed, just
    before the push; a string it returns refuses the push with that reason.
    marble-migration copies the database into its new volume there (#1114).

    A change in both lanes (ADR-0015 step 5) has its Marble side in a second
    worktree. That side passes the lane rule, the guards, its Marble-Change
    line and owner-keep first; the state side then passes the same and the
    host gates; the Marble side pushes, then the state side."""
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")
    change = load_change(cid)
    files = [f for f in change["files"].split(",") if f]
    units = [u for u in change["units"].split(",") if u]
    git("fetch", "-q", "origin")
    if RECEIPT:
        # Fail closed before a push if the worktree no longer matches the
        # exact receipt published by prepare.
        verify_worktree()
    commits = git("rev-list", "--reverse", "origin/main..HEAD").split()
    # The guard below must be complete before anything is pushed. If the
    # worktree receipt is gone, deploy cannot ship a commit as this change.
    if not RECEIPT:
        done("fail", f"Deploy {cid} has no worktree receipt; no commit was pushed.",
             {"marble.worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    if MARBLE_LANE_ERROR:
        done("fail", f"Deploy {cid}: the Marble side's worktree receipt does not verify "
             f"({MARBLE_LANE_ERROR}); no commit was pushed.",
             {"marble.marble_worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    two = MARBLE_LANE is not None
    marble_commits = []
    if two:
        marble_git("fetch", "-q", "origin")
        verify_marble_worktree()
        marble_commits = marble_git("rev-list", "--reverse", "origin/main..HEAD").split()
    if not commits and not marble_commits:
        push_closed("skipped", "skipped", change, f"{change['title']}: the apply step made no commit.")
    diff_range = "origin/main..HEAD"
    tag = f"Marble-Change: {PASS}/{cid}"
    marble_paths, marble_host = [], False
    if marble_commits:
        # The Marble side first: its own lane, files, guards and commits.
        marble_paths = marble_git("diff", "--name-only", diff_range).split()
        problems = [f"{p} is not under marble/, so it does not belong in the Marble side's worktree"
                    for p in lanes.outside(marble_paths, lanes.MARBLE)]
        problems += guard_violations(diff_range, files, git_fn=marble_git)
        if problems:
            push_closed("skipped", "skipped", change,
                        f"{change['title']}: not deployed: the Marble side {sentences(problems)}")
        foreign = foreign_commits(marble_commits, tag, marble_git)
        if foreign:
            push_closed("skipped", "skipped", change, f"{change['title']}: not deployed: the Marble "
                        f"side's commits {', '.join(foreign)} are not Marble's commits for this "
                        f"change (no '{tag}').")
        owner_keep_refusal(change, diff_range, marble_git)
        marble_host = needs_host(marble_paths, units)

    paths = git("diff", "--name-only", diff_range).split() if commits else []
    # The lane of this change's own worktree: the state side of a change in
    # both lanes; for a one-lane change the lane its files are in (a change
    # in both lanes from before prepare split them stays the state lane).
    lane = lanes.STATE if two else (lanes.lane_of(paths) or lanes.STATE)
    own_host = bool(commits) and (lane == lanes.STATE or needs_host(paths, units))
    # Today's host gates cover every path the host script installs.
    host_paths = (paths if own_host else []) + (marble_paths if marble_host else [])
    hit, busy = [], []
    if host_paths:
        try:
            claimed_files, claimed_units = live_claims()
        except RuntimeError as e:
            push_closed("fail", "failed", change, f"{change['title']}: {e}")
        hit = sorted(set(host_paths) & claimed_files)
        busy = sorted({u.rsplit(".", 1)[0] for u in units} & {u.rsplit(".", 1)[0] for u in claimed_units})
    problems = []
    if commits:
        if two:
            problems += [f"{p} is under marble/, so it belongs in the Marble side's worktree"
                         for p in lanes.outside(paths, lanes.STATE)]
        problems += guard_violations(diff_range, files)
    if hit or busy or problems:
        why = sentences(([f"another agent's claim on {', '.join(hit + busy)}"] if hit or busy else []) + problems)
        push_closed("skipped", "skipped", change, f"{change['title']}: not deployed: {why}",
                    claims=", ".join(hit + busy))
    if commits:
        # Only this change's own commits go out: authored as Marble and tagged
        # by its apply step. A model session that outlived an earlier pass can
        # commit into the clone too; its commits carry another tag, or none.
        foreign = foreign_commits(commits, tag, None)
        if foreign:
            push_closed("skipped", "skipped", change, f"{change['title']}: not deployed: the commits "
                        f"{', '.join(foreign)} are not Marble's commits for this change (no '{tag}').")
        owner_keep_refusal(change, diff_range, None)

    restart = restart_units(host_paths, units) if host_paths else []
    report = None
    if host_paths or units:
        # Claim beads (ticket #1106): a fault agent that holds one of these
        # units gets it; this change is dropped before anything is pushed. A
        # city-only apply skips every host gate but this one: it still names
        # its units (ADR-0015).
        try:
            held = unit_claims.held_by_others(set(units) | set(restart), holder=PASS)
        except unit_claims.ClaimError as e:
            push_closed("fail", "failed", change, f"{change['title']}: cannot read the claim beads: {e}")
        if held:
            push_closed("skipped", "skipped", change,
                        f"{change['title']}: not deployed: another agent's claim on {', '.join(held)}",
                        claims=", ".join(held))
    if host_paths:
        report = gate_backups(host_paths, restart)
        if report:
            gate_path = PASS_DIR / "backup-gate.json"
            gate_path.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
            print(f"backup-gate: {report['message']}", file=sys.stderr)
            if report["state"] != "allowed":
                push_closed("fail", "failed", change, f"{change['title']}: {report['message']}",
                            backup_gate=gate_path.name,
                            gc={"gc.failure_class": "hard", "gc.failure_reason": report["reason"]})

    if before_push:
        why = before_push(paths, units, restart)
        if why:
            push_closed("fail", "failed", change, f"{change['title']}: not deployed: {why}",
                        gc={"gc.failure_class": "hard", "gc.failure_reason": "before_push_refused"})

    pushed = {}
    if marble_commits:
        pushed[lanes.MARBLE] = {"worktree": "marble", "base": marble_git("rev-parse", "origin/main"),
                                "head": marble_git("rev-parse", "HEAD"), "paths": marble_paths,
                                "host": marble_host}
    if commits:
        pushed[lane] = {"worktree": "own", "base": git("rev-parse", "origin/main"),
                        "head": git("rev-parse", "HEAD"), "paths": paths, "host": own_host}
    gate_message = report["message"] if report else ""

    def record(state, **extra):
        own = pushed.get(lane) or pushed[lanes.MARBLE]
        write_push_record(cid, result=state, base=own["base"], head=own["head"],
                          paths=[p for l in pushed.values() for p in l["paths"]], units=units,
                          restart=restart, gate=gate_message, lanes=pushed, **extra)

    record("pushing")
    if marble_commits:
        push = push_worktree(MARBLE_WORKTREE)
        if push.returncode != 0:
            push_closed("fail", "failed", change, f"{change['title']}: the Marble side's push failed: "
                        f"{push.stderr.strip()[-200:]}")
    if commits:
        push = push_worktree(WORKTREE)
        if push.returncode != 0:
            if marble_commits:
                state_failed(change, record, pushed, lane, f"the state side's push failed: "
                             f"{push.stderr.strip()[-200:]}")
            push_closed("fail", "failed", change, f"{change['title']}: the push failed: {push.stderr.strip()[-200:]}")
    record("pushed")
    head = (pushed.get(lane) or pushed[lanes.MARBLE])["head"]
    gate = {"backup_gate": "backup-gate.json"} if report else {}
    extra = ({"marble_commit": pushed[lanes.MARBLE]["head"]} if two and lanes.MARBLE in pushed else {})
    pushed_what = (" and ".join(f"the {name} side {l['head'][:9]}" for name, l in pushed.items())
                   if two else head[:9])
    result("pass", "pushed", change, f"{change['title']}: pushed {pushed_what} to main; the deploy step installs it.",
           cleanup=False, commit=head, **gate, **extra)


def state_failed(change, record, pushed, lane, why):
    """The Marble side is on main but the state side is not: the deploy step
    still applies the Marble side (it is written to work with the old state),
    and the push step fails with both facts."""
    marble = pushed[lanes.MARBLE]["head"]
    pushed.pop(lane, None)
    record("pushed", dropped=why)
    notice("a two-lane change landed half",
           f"Pass {PASS}: {change['title']}: the Marble side {marble[:9]} is on main, but {why}. "
           f"The deploy step applies the Marble side only.")
    result("fail", "failed", change, f"{change['title']}: the Marble side {marble[:9]} is on main, "
           f"but {why}.", cleanup=False, commit=marble, marble_commit=marble,
           gc={"gc.failure_class": "hard", "gc.failure_reason": "state_side_not_pushed"})


def lane_worktree(name):
    """The worktree a pushed lane came from: 'own' or 'marble'."""
    return MARBLE_WORKTREE if name == "marble" else WORKTREE


def main():
    """The deploy step: install what the push step pushed, then record the
    units it acted on for the settle step. It pushes nothing."""
    cid = os.environ.get("GC_SCRIPT_BEAD_METADATA_MARBLE_CHANGE", "")
    change = load_change(cid)
    record = read_push_record(cid)
    if record is None:
        result("skipped", "failed", change,
               f"{change['title']}: not deployed: the push step left no record, so nothing was pushed.")
    state = record.get("result")
    if state == "skipped":
        result("skipped", "skipped", change, record.get("summary") or f"{change['title']}: not pushed.")
    if state not in ("pushed", "pushing"):
        result("skipped", "failed", change,
               f"{change['title']}: not deployed: the push step {state or 'did not finish'}: "
               f"{clip(record.get('summary') or '', 200)}")
    if not RECEIPT:
        done("fail", f"Deploy {cid} has no worktree receipt; nothing was installed.",
             {"marble.worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    if record.get("lanes"):
        return deploy_lanes(change, record, state)
    head = record["head"]
    if git("rev-parse", "HEAD") != head:
        result("fail", "failed", change, f"{change['title']}: the worktree is no longer at the pushed "
               f"commit {head[:9]}; nothing was installed.", commit=head)
    verify_worktree()
    if state == "pushing":
        # The push step died during or after its push: install only a commit main holds.
        git("fetch", "-q", "origin")
        if subprocess.run(["git", "-C", WORKTREE, "merge-base", "--is-ancestor", head, "origin/main"],
                          capture_output=True, timeout=60).returncode != 0:
            result("skipped", "failed", change,
                   f"{change['title']}: not deployed: the push step stopped and {head[:9]} is not on main.")
    paths, units, restart = record["paths"], record["units"], record["restart"]
    link = f"{FORGEJO_WEB}/{REPO}/commit/{head}"
    err = deploy(paths, units, sha=head)
    if err:
        result("fail", "failed", change, f"{change['title']}: {err}", commit=head)
    applied(change, record, restart, link, head)


def applied(change, record, restart, link, head, **extra):
    """Close the deploy step as applied, with the units the settle step checks."""
    # The settle step checks these units over several attempts; deploy only says
    # which ones it acted on, and how each may be acted on.
    kinds = unit_kinds(restart, quadlet_dir=Path(WORKTREE),
                       unit_dir=Path(WORKTREE) / "systemd" / "user")
    settled = (f"Settle checks {len(restart)} units." if restart else
               "Settle checks no units.")
    proved = f" {record['gate']}" if record.get("gate") else ""
    gate = {"backup_gate": "backup-gate.json"} if record.get("gate") else {}
    result("pass", "applied", change,
           f"{change['class']}: {change['title']}. Commit {link}. {settled}{proved}",
           commit=head, units=" ".join(restart), kinds=json.dumps(kinds, sort_keys=True), **gate, **extra)


def deploy_lanes(change, record, state):
    """Deploy a push record that names its lanes (ADR-0015 step 5).

    Each lane's worktree must still be at the commit it pushed, and a push
    step that stopped must have left that commit on its main. The Marble lane
    is applied to the city from its own worktree first, with no host script,
    unless a host unit still reads one of its paths; then the host script
    installs the state lane (and any such Marble path) as before.
    """
    pushed = record["lanes"]
    if lanes.MARBLE in pushed and pushed[lanes.MARBLE].get("worktree") == "marble" and not MARBLE_LANE:
        done("fail", f"Deploy {change['change_id']} has no worktree receipt for its Marble side; "
             "nothing was installed.",
             {"marble.marble_worktree_cleanup": "pending", "gc.failure_reason": wt.FAIL_CLOSED})
    for name, lane in pushed.items():
        tree = lane_worktree(lane.get("worktree"))
        if git_at(tree, "rev-parse", "HEAD") != lane["head"]:
            result("fail", "failed", change, f"{change['title']}: the {name} side's worktree is no longer "
                   f"at the pushed commit {lane['head'][:9]}; nothing was installed.", commit=lane["head"])
    verify_worktree()
    if MARBLE_LANE:
        verify_marble_worktree()
    half = ""
    if state == "pushing":
        # The push step died during or after its push: install only commits main holds.
        missing = []
        for name, lane in pushed.items():
            tree = lane_worktree(lane.get("worktree"))
            git_at(tree, "fetch", "-q", "origin")
            if subprocess.run(["git", "-C", str(tree), "merge-base", "--is-ancestor", lane["head"],
                               "origin/main"], capture_output=True, timeout=60).returncode != 0:
                missing.append(name)
        if missing and (len(pushed) == 1 or lanes.MARBLE in missing):
            name = missing[0]
            result("skipped", "failed", change, f"{change['title']}: not deployed: the push step "
                   f"stopped and the {name} side {pushed[name]['head'][:9]} is not on main.")
        if missing:
            # The Marble side reached main and the state side did not: apply
            # the Marble side (written to work with the old state) and fail,
            # as push_lanes does when the state push fails.
            marble_head = pushed[lanes.MARBLE]["head"]
            half = (f"the push step stopped after the Marble side {marble_head[:9]} reached main, "
                    f"and the state side {pushed[missing[0]]['head'][:9]} is not on main")
            pushed = {lanes.MARBLE: pushed[lanes.MARBLE]}
            notice("a two-lane change landed half",
                   f"Pass {PASS}: {change['title']}: {half}. The deploy step applies the Marble side only.")
    units, restart = record["units"], record["restart"]
    marble = pushed.get(lanes.MARBLE)
    err = None
    if marble and not marble.get("host"):
        # The Marble side first, from its own worktree: no host pull, no pin.
        err = marble_city_apply(marble["paths"], lane_worktree(marble.get("worktree")), marble["head"])
    host_lanes = [l for l in pushed.values() if l.get("host")]
    host_paths = [p for l in host_lanes for p in l["paths"]]
    if not err and host_paths:
        if marble and marble.get("host"):
            err = deploy(host_paths, units, sha=marble["head"],
                         source=lane_worktree(marble.get("worktree")))
        else:
            err = deploy(host_paths, units, sha=(host_lanes[0]["head"]))
    head = record["head"]
    links = " and ".join(commit_link(name, l["head"]) for name, l in pushed.items())
    if err:
        result("fail", "failed", change, f"{change['title']}: {err}", commit=head)
    if half:
        result("fail", "failed", change, f"{change['title']}: applied only the Marble side: {half}.",
               commit=marble["head"], marble_commit=marble["head"],
               gc={"gc.failure_class": "hard", "gc.failure_reason": "state_side_not_pushed"})
    extra = {"marble_commit": marble["head"]} if marble and len(pushed) == 2 else {}
    applied(change, record, restart if host_paths else [], links, head, **extra)


if __name__ == "__main__":
    main()
