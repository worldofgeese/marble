#!/usr/bin/env python3
"""Refuse a classify plan that breaks policy, and say why (ticket
home-manager-832c.6.2).

This is the native `[steps.check]` of the classify step. Gas City runs it after
the model closes each classify iteration (research/gascity-docs/
reference/specs/formula-spec-v2.md, section "3.1 Check"): exit 0 closes the
step, any other nonzero exit is a "not yet" verdict that runs another iteration
while `max_attempts` lasts. The check gets no step identity and its output does
not reach the next iteration, so the reasons go into a feedback file that the
classify prompt tells the model to read first:

    <pass>/classify-feedback.md      what to fix, for the model
    <pass>/classify-check.json       the verdict, for plan.py; its `notes` list,
                                     for the Report, says what the check
                                     could not test (no freshness data)

The model runs the same rules itself before it closes the step, with
`--self-check` (or MARBLE_SELF_CHECK=1): that run prints the verdict and writes
only the feedback file. It never writes classify-check.json, because only the
native run's verdict may tell plan.py and stall-watch that a plan passed.

Exit codes: 0 pass, 1 refused (a verdict, costs an attempt), 75 the city or bd
did not answer (no verdict, no attempt), 78 the check cannot run here: no pass
directory, no units.json, no repository clone or no `origin/main` in it. The
native run first removes any verdict an earlier run left, so plan.py never reads
a stale one. Once it knows the pass directory, a 78 writes a verdict with
`"kind": "config"` and the feedback file: plan.py then fails the step with the
reason, because a broken environment is a fault, not a refused plan. Gas City 1.5.1 re-runs only a 75
without spending an attempt (internal/convergence/gate_infra.go
ClassifyInfraBlind); it reads 78 like 1, so a 78 spends an attempt and, repeated,
fails the step when `max_attempts` runs out. The 78 is for the record and for
people (assets/exitcodes.py; home-manager-af4k).

This check is the one place plan-time policy is enforced (bead
home-manager-832c.6.7). plan.py holds no rule: it fans out a plan only when
classify-check.json says ok for the classify.json it reads (`plan_sha256`), so
every refusal reaches the model through classify-feedback.md and nothing is
dropped after the check passed it. The prompt describes these rules for the
model; the deploy step's guard and backup gate test the committed diff, which
does not exist at plan time.

The rules come from the bead and the no-pin policy (AGENTS.md, the `# marble-hold:`
form, docs/adr/0003 "free inference only"):

- the plan is an object with a `changes` list of at most 3 changes;
- each change has a non-empty class, title, plan and check; `files` and `units`
  are lists of names;
- every class is known and not retired (`version-bump` is retired: an image
  floats or the unit carries a hold, nothing bumps a version);
- every unit is a unit name and a key in units.json, the map the context step
  wrote, and every file is a path inside the repository that exists on
  `origin/main` of the shared clone, fetched first (`git cat-file -e
  origin/main:<path>`): the clone's working tree can be behind main, and a file
  added since then is real (bead home-manager-832c.11.38);
- no change touches a file or unit another agent claims (context.json's
  `claims`, written by the same context step); AGENTS.md and GLOSSARY.md are
  shared and never count as claimed;
- a check tests real behaviour (health, logs, an HTTP or database query), not
  only whether a unit is running;
- a check can fail: it does not end in an unconditional success (`|| exit 0`,
  `|| true`, `|| :`, `|| echo ...`, `; true`, `; exit 0`, a bare `exit 0`, `true`
  or `echo`), and it reads no
  host path the check cannot know exists. The check runs on loving-kypris, and
  the only host files the unit map knows are the repository's (units.json
  `files`, under the host checkout `~/openclaw-config`), the user's unit
  directories and the system trees (`/dev`, `/proc`, `/run`, `/etc`, ...); a
  container's file is read with `podman exec`, a log with `podman logs` or
  `journalctl` (bead home-manager-832c.11.33, live pass ma-e5fhd);
- a check that runs `podman image inspect` with a `--format` template uses
  only fields podman image inspect can evaluate, in the plain, pipe, and
  nested forms: `.Tag` and `.Config.Image` are not fields podman can
  evaluate, so the check fails whatever the change did (pass gcg-612353,
  change c2);
- a config change whose only effect is a comment plus a restart
  (`comment_only_config`): the plan describes a comment-only edit, or it
  only notes a gap (for example `1 commit behind source`) with a later
  rebuild, and names no concrete functional edit. A setting, a probe, or
  a threshold counts as a functional edit, so such a plan passes. Pass
  gcg-612353 changes c1 and c2 noted a 1-commit gap in words, the apply
  step turned each note into one comment line, and deploy restarted the
  named unit for a change with no functional effect;
- a check writes no `or true`: `or` is not shell syntax, so the words become
  arguments to the command before them, and the check tests the wrong thing and
  fails a working change (pass gcg-195194);
- no exact non-database image tag is introduced: the unit floats (a floating
  tag for the same image in the same plan is a float), or the change is class
  hold with a `# marble-hold:` comment carrying the reason, the lift condition
  and an issue URL;
- a database image (PostgreSQL, Redis, TimescaleDB) moves only as class
  migration, which names its `database` unit and runs through the
  marble-migration workflow (#1109, the #1092 amendment);
- a deletion is Tao's decision (ADR-0014), so it is refused;
- `marble/Containerfile` is the factory's image: no plan touches it, whatever
  its class; the post-update pass's factory steps build, rehearse and ship it;
- AutoUpdate= is removed only by class hold, with its `# marble-hold:` comment
  and an issue URL;
- a hold's `# marble-hold:` line is the form assets/checks/holds.py parses: the
  unit it holds, `<N`, the issue URL, `reason="..."`, `lift=issue` or
  `lift=release:X.Y.Z`, `created=YYYY-MM-DD` and `bead=<id>`. A line without the
  fields is accepted only when the checkout already carries it;
- the unit a hold names is a key in units.json;
- a new hold is for a break. A hold is new when it holds a unit the checkout
  holds nowhere (holds.read); a change that lifts, edits or relaxes an existing
  hold is never refused by these two rules, so lifting stays easy. A new hold on
  a unit that freshness/freshness.json lists with a pending registry digest or
  floating update is refused unless it states the break: in its hold line's
  `reason=` first, else in its title or plan (URLs and negations such as "no
  breaking changes" do not count), because the nightly `podman auto-update`
  applies those. A new hold on a locally built image (`AutoUpdate=local`) is
  refused: auto-update never pulls it, so the hold does nothing (pass
  gcg-195194, bead home-manager-832c.27);
- no secret is written in plaintext into the plan, title or check: name the
  secret's file or Podman secret, never its value;
- a change does not say it removes a setting that a `# owner-keep:` marker in
  main's openclaw.quadlets keeps (marble_core/domain/owner_keep.py reads the
  words; the deploy step's diff gate is the authority and refuses the commit
  with owner_keep_refused whatever the plan said);
- a change a pass deployed and undid (an active tombstone, ADR-0009) is not
  planned again, even under a reworded title, while the tombstone lasts. It may
  come back once if its `plan` names the revert commit and the new approach; a
  second failure refuses it until the tombstone expires (bead
  home-manager-832c.17);
- a change that has the deploy create a unit in assets/migrating-units.json
  again (it names the unit and touches the bundle or its systemd file) is
  refused while `backup_gate.py check` refuses that unit, so the model drops it
  from the pass with the gate's reason instead of the deploy failing it (bead
  home-manager-832c.8.12). A gate that cannot answer within GATE_TIMEOUT
  refuses nothing here: the deploy's gate is the authority and fails closed.

No rule asks for a decision on every pending floating update: the owner's policy
is that images float and the nightly auto-update applies them.
"""
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
_ASSETS_DIR = str(Path(__file__).resolve().parents[1])
if _ASSETS_DIR not in sys.path:
    sys.path.insert(0, _ASSETS_DIR)
from marble_core.domain import changes as _domain_changes
from marble_core.adapters.state_repo import LOCATION as STATE_REPO, MARBLE_SRC, same_clone  # noqa: E402
from marble_core.domain import owner_keep
from marble_core.domain import lanes  # noqa: E402
from marble_core.adapters import files  # noqa: E402
from marble_core.adapters.git import Git, GitError  # noqa: E402
from marble_core.adapters.state_tree import DirTree, GitRefTree, LaneTree  # noqa: E402
from marble_core.ports.state_tree import StateTree  # noqa: E402
from marble_core.domain.changes import (
    clean_path, clip, image_base, image_tag, plan_digest, text_of, unit_of,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(Path(__file__).resolve().parents[1]) not in sys.path:  # assets/exitcodes.py
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import holds as holdlib  # noqa: E402
import intake  # noqa: E402
from marble_core.domain import commission  # noqa: E402
from marble_core.adapters import commission_probe  # noqa: E402
import tombstones as tomblib  # noqa: E402

from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402
MAX_CHANGES = 3
# The migration lane runs classify -> plan.py -> migrations step -> marble-migration
# (#1109). Its stages back up, rehearse, copy and roll back for real (#1114); set it
# False again to refuse every migration while a stage is broken.
MIGRATION_STAGES_BUILT = True
# The databases marble-migration moves: PostgreSQL servers, which it copies into a
# new volume with pg_dump and pg_restore (host/db-backup.py cutover). It has no
# copy for Redis yet, so a Redis image does not move.
MIGRATING_DATABASES = ("postgres", "timescale")
CLASSES = {"docs", "config", "security", "secret", "suppression", "restart", "hold",
           "migration", "deletion", "factory", "log-noise"}
RETIRED = {"version-bump":
           "no class bumps an image version: a unit's image floats, or the unit carries a "
           "hold, and the factory steps own marble/Containerfile and the tool versions it pins"}
DATABASES = ("postgres", "redis", "timescale", "pgvector", "mysql", "mariadb")
FLOATING = {"latest", "main", "master", "stable", "lts", "current", "edge", "rolling",
            "nightly", "dev"}
FACTORY_IMAGE = "marble/Containerfile"
BUNDLE = "openclaw.quadlets"
ASSETS = Path(__file__).resolve().parents[1]
MIGRATING = ASSETS / "migrating-units.json"
BACKUP_GATE = ASSETS / "backup_gate.py"
# The check runs under a 60 s timeout (formulas/maintenance-pass.toml), so the
# backup gate gets less: a gate that does not answer in time refuses nothing here.
GATE_TIMEOUT = 35
# Shared files every change may touch even while another agent claims them.
ALWAYS_ALLOWED = _domain_changes.ALWAYS_ALLOWED
PASSES = Path(os.environ.get("MARBLE_PASSES") or "/srv/marble/passes")
CITY = Path(os.environ.get("GC_CITY") or "/srv/marble/city")
REPO = Path(STATE_REPO.clone)
# Marble's own clone once it is not the state clone (ADR-0015 step 6): marble/
# plan paths are checked against its origin/main. None while one clone holds both.
MARBLE_CLONE = None if same_clone(MARBLE_SRC, STATE_REPO.clone) else Path(MARBLE_SRC)
FEEDBACK = "classify-feedback.md"
VERDICT = "classify-check.json"
CONTEXT = "context.json"

UNIT_NAME = re.compile(r"[\w@.-]+\.(?:service|timer|container|socket)")
# name:tag, but not 22:00 or a scheme:// URL. The name must start a word and
# carry a letter; the tag is alphanumeric with . _ -.
IMAGE_REF = re.compile(r"(?<![\w/:-])([a-z0-9][a-z0-9._/-]*):([a-z0-9][a-z0-9._-]*)", re.I)
AUTOUPDATE = re.compile(r"(?i)\bautoupdate\b")
REMOVE = re.compile(r"(?i)\b(remove|removes|removed|drop|drops|dropped|delete|deletes|deleted|"
                    r"take out|takes out|no longer|without)\b")
BEHAVIOUR = re.compile(r"(?i)\b(podman|curl|wget|http|psql|pg_isready|redis-cli|sqlite|"
                       r"timescale|journalctl|grep|healthcheck|logs|nc|ss|image_exists|"
                       r"show\s+-P)\b")
SECRET_KEY = re.compile(r"(?i)\b([\w-]*(?:password|passwd|passphrase|secret|token|api[_-]?key|"
                        r"access[_-]?key|private[_-]?key|client[_-]?secret|credentials?))\b"
                        r"\s*[:=]\s*(['\"]?)([^\s'\"]+)")
SAFE_VALUE = re.compile(r"(?i)^(?:$|\$|/run/secrets/|\{\{|<|\.\.\.|x{3,}|\*{3,}|"
                        r"change[-_]?me|placeholder|redacted|todo)")
URL_CREDENTIALS = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.I)
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
# Words that state a break, which is what a hold is for.
BREAK = re.compile(r"(?i)\b(?:break|breaks|breaking|broke|broken|incompatib\w*|regression\w*|"
                   r"regress(?:es|ed)?|crash\w*|drops|dropped|remov(?:e|es|ed|al)|no longer|"
                   r"deprecat\w*|requires? (?:a )?migration|fails? to start|data loss|"
                   r"corrupt\w*|CVE-\d{4}-\d+)\b")
# A break word after one of these, in the same clause, says there is no break:
# "no breaking changes", "does not break".
NEGATION = re.compile(r"(?i)\b(?:no|not|never|without|nothing|none|cannot|\w+n't)\b")
# A config plan whose only effect is a comment plus a restart
# (`comment_only_config`, pass gcg-612353 changes c1 and c2): it describes a
# comment-only edit, or it only notes a gap with a later rebuild, and names
# no concrete functional edit. A setting (`KEY=` or the word setting), a
# probe (a probe, a HealthCmd, a health check) or a threshold (a threshold,
# a timeout or a limit) counts as a functional edit.
COMMENT_ONLY_EDIT = re.compile(
    r"(?i)(?:\bcomment[- ]only\b"
    r"|\b(?:add|adds|adding|record|records|write|writes|put|puts|leave|leaves|insert|inserts)\b"
    r"[^.\n]{0,80}\bcomment\b"
    r"|\b(?:one|a|an|single)\s+comment\s+line\b"
    r"|\bcomment\s+line\b"
    r"|\bcomment\b[^.\n]{0,100}\b(?:restart|rebuild)\b"
    r"|\b(?:restart|rebuild)\b[^.\n]{0,100}\bcomment\b"
    r"|[\"'`]\s*#\s)")
NOTED_GAP = re.compile(
    r"(?i)(?:\b\d+\s*commits?\s+behind\b|\b\d+-commit\s+gap\b|\bcommit\s+gap\b"
    r"|\bbehind\s+source\b)")
LATER_REBUILD = re.compile(
    r"(?i)(?:\brebuild\s+when\b|\brebuild\s+later\b|\blater\s+rebuild\b"
    r"|\brebuild\s+once\b|\bwhen\s+source\s+is\s+updated\b|\bwhen\s+source\s+updated\b)")
FUNCTIONAL_EDIT = re.compile(
    r"(?i)(?:\b[A-Za-z][\w-]*\s*=(?!=)"
    r"|\b(?:setting|probe|healthcmd|health[\s-]?check|threshold|timeout|limit)\b)")
URL = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.I)
FRESHNESS = Path("freshness") / "freshness.json"


# Commands that succeed whatever happened before them.
ALWAYS_OK = {"true", ":", "echo", "printf", "set", "sleep"}
# Words that run the command after them: `command true` is `true`.
WRAPPERS = {"command", "builtin", "env"}
OPERATORS = ("||", "&&", ";;", "|&", ">>", ">&", "&>", "<<", "<&", "<>", "|", ";", "&",
             "(", ")", "<", ">")
REDIRECTS = {">", ">>", ">&", "&>", "<", "<<", "<&", "<>"}
# Host trees a check may read: the system's, and what it builds at runtime.
HOST_ROOTS = ("/dev", "/proc", "/sys", "/run", "/tmp", "/usr", "/bin", "/sbin", "/etc",
              "/lib", "/lib64")
# Under the user's home (FCOS: /home -> /var/home): the unit directories; the
# checkout `openclaw-config` is known file by file, from the repository.
HOME = re.compile(r"^(?:/var)?/home/[^/]+/(.*)$")
HOME_DIRS = (".config/containers/systemd", ".config/systemd/user")
CHECKOUT = STATE_REPO.stack_name
# Commands whose arguments are not host paths: a container's, a URL, text.
NOT_HOST = {"podman", "ssh", "curl", "wget", "echo", "printf", "systemctl", "journalctl"}
# Commands whose `-c` argument is code that may name host paths.
INLINE_CODE = re.compile(r"python[\d.]*|sh|bash")
# Shell keywords before a command: `if podman ...`, `do curl ...`.
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "{", "time"}
OPENERS = {"for", "while", "until", "if", "case", "select", "{"}
CLOSERS = {"done", "fi", "esac", "}"}
# Commands whose first positional argument is a pattern or a program.
PATTERN_FIRST = {"grep", "egrep", "fgrep", "zgrep", "rg", "sed", "awk", "jq", "yq"}
# `podman image inspect --format` template fields podman image inspect can
# evaluate (podman-image-inspect(1)); `.Tag` is not one. The nested fields
# podman can evaluate under `.Config` were probed on loving-kypris with
# read-only `podman image inspect --format '{{.Config.<field>}}'` runs:
# `Image`, `Volume`, and `Shell` are not among them.
INSPECT_TEMPLATE_FIELDS = frozenset("""
    Annotations Architecture Author Comment Config Created Digest GraphDriver HealthCheck
    History ID Labels ManifestType NamesHistory Os Parent RepoDigests RepoTags RootFS
    Size User Version VirtualSize
""".split())
INSPECT_CONFIG_FIELDS = frozenset("""
    ArgsEscaped Cmd Entrypoint Env ExposedPorts Healthcheck Labels StopSignal User
    Volumes WorkingDir
""".split())
INSPECT_TEMPLATE_ACTION = re.compile(r"\{\{(.*?)\}\}", re.S)
INSPECT_TEMPLATE_PATH = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)(?:\.([A-Za-z_][A-Za-z0-9_]*))?")
# Strings inside a template action are text, not fields: their dots lie.
INSPECT_TEMPLATE_STRING = re.compile(r'"(?:\\.|[^"\\])*"|`[^`]*`')
INSPECT_FORMAT_FLAG = re.compile(r"(?:--format|-f)(?:=|\s*)")
INSPECT_RUN = re.compile(r"\b(?:[/\w.-]*/)?podman\s+image\s+inspect\b")


class Missing(Exception):
    """The check cannot run here: no verdict, but it spends an attempt (exit 78)."""


class Unreachable(Exception):
    """The city or bd did not answer: no verdict, no attempt spent."""


MAIN = "origin/main"


class Main(GitRefTree):
    """The shared clone's `origin/main`, the tree plan paths are checked against.

    The clone's working tree is whatever a step last checked out, often behind
    main; `origin/main` after a fetch is what the deploy step rebases onto. A
    failed fetch keeps the last fetched `origin/main` (still main, if older).
    """

    def __init__(self, repo):
        super().__init__(Git(Path(repo), timeout=60), MAIN)


def git(repo, *args, timeout=60):
    """git's stdout, or None when it fails or cannot run."""
    try:
        return Git(repo, timeout=timeout).output(*args)
    except (GitError, OSError, subprocess.SubprocessError):
        return None


def open_main(repo):
    """Fetch the clone and return its Main; Missing when it has no origin/main."""
    if not Path(repo).is_dir():
        raise Missing(f"the repository clone {repo} is not a directory")
    if git(repo, "fetch", "-q", "origin") is None:
        print(f"git fetch in {repo} failed: checking paths against the last fetched {MAIN}",
              file=sys.stderr)
    if git(repo, "rev-parse", "--verify", "-q", MAIN + "^{commit}") is None:
        raise Missing(f"the repository clone {repo} has no {MAIN} to check paths against")
    return Main(repo)


def state_tree(repo):
    """The StateTree plan paths are checked against: open_main's Main, or a
    plain directory (a test's checkout) read from disk."""
    return repo if isinstance(repo, StateTree) else DirTree(repo)


def tree_has(repo, path):
    """Whether this repository path exists in the tree. git that cannot run
    reads as "not there", as before."""
    try:
        return state_tree(repo).has(path)
    except (OSError, subprocess.SubprocessError):
        return False


def repo_dir(repo):
    """The repository's folder on disk, for holds.py."""
    return repo.root if isinstance(repo, StateTree) else repo


# clip, plan_digest, clean_path imported from marble_core.domain.changes


def read_claims(pass_dir):
    """context.json's claims as (files, units); Missing when the context step
    left none (it writes context.json beside units.json)."""
    try:
        claims = json.loads((pass_dir / CONTEXT).read_text())["claims"]
        files = {str(f) for f in claims.get("files") or []}
        units = {str(u) for u in claims.get("units") or []}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Missing(f"{CONTEXT} carries no claims in {pass_dir}: {clip(e)}")
    return files, units


def write_json(path, data):
    files.write_json(path, data, indent=2)


def resolve_pass_dir():
    """Where classify.json lives: MARBLE_PASS_DIR, else the root bead of this step.

    The check runs with GC_BEAD_ID and no pass var. The root bead's id is the
    pass directory name (assets/run-step.py's PASS), and `bd show` carries it as
    gc.root_bead_id, the same lookup plan.py makes.
    """
    env = os.environ.get("MARBLE_PASS_DIR")
    if env:
        return Path(env)
    bead = os.environ.get("GC_BEAD_ID") or os.environ.get("GC_SCRIPT_BEAD_ID")
    if not bead:
        raise Missing("no MARBLE_PASS_DIR and no GC_BEAD_ID: cannot find the pass directory")
    try:
        proc = subprocess.run(["gc", "bd", "show", bead, "--json"], cwd=str(CITY),
                              capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise Missing("bd is not on the PATH the check runs with")
    except (OSError, subprocess.SubprocessError) as e:
        raise Unreachable(f"bd could not run: {clip(e)}")
    if proc.returncode != 0:
        raise Unreachable(f"bd show {bead} failed: {clip(proc.stderr)}")
    try:
        data = json.loads(proc.stdout or "{}")
        data = data[0] if isinstance(data, list) and data else data
        root = (data.get("metadata") or {}).get("gc.root_bead_id") or bead
    except (ValueError, AttributeError) as e:
        raise Unreachable(f"bd show {bead} is not JSON: {clip(e)}")
    return PASSES / str(root)


def refs(text, units):
    """The image references in a piece of text, as (name, tag).

    A bare word before a colon is prose ("reason: because", "23:15 UTC"), not an
    image. An image's name carries a registry path or a domain, or it is the name of
    an image a unit in units.json runs.
    """
    out = []
    for m in IMAGE_REF.finditer(str(text or "")):
        name, tag = m.group(1).rstrip(".").lower(), m.group(2).lower()
        if not re.search(r"[a-z]", name) or name in ("http", "https", "ssh"):
            continue
        if "/" not in name and "." not in name and unit_of(name, units) is None:
            continue
        out.append((name, tag))
    return out



def is_database(facts):
    return _domain_changes.is_database(facts, DATABASES)


def floating(tag):
    return _domain_changes.floating(tag, FLOATING)


def hold_missing(change):
    """What a hold's plan lacks: the comment, an issue URL, the reason and its lift."""
    text = text_of(change)
    low = text.lower()
    missing = []
    if "# marble-hold:" not in text:
        missing.append("a `# marble-hold:` comment")
    if not re.search(r"https?://\S+", text):
        missing.append("an issue URL")
    if "reason" not in low:
        missing.append("the reason")
    if "lift" not in low:
        missing.append("the lift condition")
    if not change.get("files"):
        missing.append("the file that carries the comment")
    return missing


HOLD_START = re.compile(r"#[ \t]*marble-hold:")


def hold_lines(text):
    """Every `# marble-hold:` line a plan's text writes, as (text, hold): on its
    own line, or inline in backticks (pass gcg-195194 wrote them inline). An
    inline line ends at its closing backtick, any other at the end of its line.
    A mention of the form with no fields ("the `# marble-hold:` line") is none."""
    found = []
    for line in str(text or "").splitlines():
        for m in HOLD_START.finditer(line):
            end = len(line)
            if m.start() > 0 and line[m.start() - 1] == "`":
                close = line.find("`", m.end())
                end = close if close >= 0 else end
            segment = line[m.start():end]
            hold = holdlib.parse_line(segment)
            if hold is not None:
                found.append((segment, hold))
    return found


def hold_problems(change, units, repo):
    """The problems in the `# marble-hold:` lines a hold's plan writes.

    A lift removes a line, and the checkout may already carry it in the older
    Containerfile form, so a line the repository already has passes without the
    fields. A new line must have them: that is what makes a hold a record and
    not a pin someone forgot.
    """
    text = text_of(change)
    problems_found = []
    existing = holdlib.known_lines(repo_dir(repo)) if repo is not None else set()
    for _, hold in hold_lines(text):
        label = f"`{holdlib.clip_line(hold['text'])}" + "`"
        if not hold["ok"]:
            problems_found.append(f"{label} is not a hold line: {hold['error']}")
            continue
        known = hold["text"] in existing  # quoted by a lift: the checkout has it
        if hold["unit"] not in units and not known:
            problems_found.append(
                f"{label} names `{hold['unit']}`, which is not a unit in units.json. A hold "
                "names the unit it holds, so its name is in that map.")
        missing = holdlib.problems(hold, allow_legacy=known)
        if missing:
            problems_found.append(
                f"{label} needs {', '.join(missing)}. A hold line is " + holdlib.FORM
                + ", on the line above the Image= it holds.")
    return problems_found


# An answer that claims an action the plan does not take: classify only reads,
# so with no change nothing was fixed (gcg-443402 said "updated to 95cc11fc…,
# resolving CheckpointError" over "changes": [] after a hand edit on the host).
CLAIMED_ACTION = re.compile(
    r"(?i)\b(?:(?:i|we|marble|this pass)(?: have| has)? (?:fixed|updated|changed|edited|restarted|"
    r"resolved|repaired|rewrote|reset)|updated (?:it |the [\w-]+ )?to|(?:is|has been|was) "
    r"(?:now )?(?:fixed|updated|resolved|repaired))\b")


def answer_problems(plan):
    answer = str(plan.get("answer") or "")
    if plan.get("changes") or not answer:
        return []
    claim = CLAIMED_ACTION.search(answer)
    if not claim:
        return []
    return [f"the answer says \"{claim.group(0)}\" but the plan makes no change. Classify only reads, "
            "and changed nothing: say what you found and what Tao or a later pass should do."]


def secret_findings(text):
    """What looks like a plaintext secret in this text. Never returns a value."""
    found = []
    for m in SECRET_KEY.finditer(str(text or "")):
        key, value = m.group(1), m.group(3)
        if SAFE_VALUE.match(value):
            continue
        if len(value.rstrip(".,;:)")) < 4:
            continue
        found.append(f"`{key}=` carries a value in plaintext")
    if URL_CREDENTIALS.search(str(text or "")):
        found.append("a URL carries a user and a password")
    if PRIVATE_KEY.search(str(text or "")):
        found.append("a private key is written out")
    return found


def substitutions(text):
    """(text with each `$(...)` and backtick substitution as one placeholder word,
    the substitutions' bodies). Their status never decides the check's, and
    their paths are read like the rest."""
    out, bodies, i, quote = [], [], 0, None
    while i < len(text):
        c = text[i]
        if quote == "'":
            quote = None if c == "'" else quote
        elif c == "'" and quote is None:
            quote = "'"
        elif c == '"':
            quote = None if quote == '"' else '"'
        elif text.startswith("$(", i) or c == "`":
            depth, j = 0, i + (2 if c == "$" else 1)
            while j < len(text):
                if c == "`" and text[j] == "`":
                    break
                if c == "$" and text[j] == "(":
                    depth += 1
                elif c == "$" and text[j] == ")":
                    if depth == 0:
                        break
                    depth -= 1
                j += 1
            bodies.append(text[i + (2 if c == "$" else 1):j])
            out.append("__SUBST__")
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out), bodies


def shell_lists(text):
    """The check as lists of (operator, words) pipelines, one list per `;` or
    `&`. Operators are `||`, `&&` and `|`; the first pipeline's is None.
    Raises ValueError when the shell cannot be read (an unclosed quote)."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.commenters = ""
    lexer.wordchars += ":@%+,^!$[]{}"  # a URL, $VAR/path or {a,b} stays one word
    tokens = []
    for token in lexer:
        if token and set(token) <= set("();<>|&"):
            while token:  # a run like `);` or `||(` is several operators
                op = next(o for o in OPERATORS if token.startswith(o))
                tokens.append(("op", op))
                token = token[len(op):]
        else:
            tokens.append(("word", token))
    lists, current, op, words, skip = [], [], None, [], False
    for kind, token in tokens:
        if kind == "word":
            if skip:
                skip = False
                continue
            words.append(token)
            continue
        if token in REDIRECTS:
            if words and words[-1].isdigit():
                words.pop()  # 2>&1: the descriptor is not an argument
            skip = token not in ("<", "<<", "<>")  # a read target stays a word
            continue
        if token in ("(", ")"):
            continue
        if token in ("||", "&&", "|", "|&"):
            current.append((op, words))
            op, words = ("|" if token == "|&" else token), []
            continue
        current.append((op, words))  # ; ;; &
        lists.append(current)
        current, op, words = [], None, []
    current.append((op, words))
    lists.append(current)
    # an empty pipeline is a trailing `;`, not a command
    lists = [[(o, w) for o, w in pipes if w] for pipes in lists]
    return [pipes for pipes in lists if pipes]


def command_words(words):
    """A simple command without its leading keywords and FOO=bar assignments."""
    while words and (words[0] in KEYWORDS or re.fullmatch(r"[A-Za-z_]\w*=.*", words[0])):
        words = words[1:]
    return words


def unwrapped(words):
    """A simple command as (name, arguments): without its keywords, its FOO=bar
    assignments and the `command`, `builtin` or `env [-i] [FOO=bar]` that only
    run it, and with the name's directory and case dropped (`/usr/bin/env
    true`, `TRUE`). Names are lowered because a check that writes `OR TRUE`
    means the same as `or true`."""
    words = command_words(words)
    while words and words[0].rsplit("/", 1)[-1].lower() in WRAPPERS:
        wrapper = words[0].rsplit("/", 1)[-1].lower()
        words = words[1:]
        while words and (words[0].startswith("-") or (
                wrapper == "env" and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]))):
            words = words[1:]
    if not words:
        return None, []
    return words[0].rsplit("/", 1)[-1].lower(), words[1:]


def status_zero(word):
    """Whether `exit WORD` exits 0: `0`, `00`, `+0`."""
    try:
        return int(word, 10) == 0
    except ValueError:
        return False


def command_ok(words):
    """Whether this simple command always exits 0."""
    name, args = unwrapped(words)
    if name is None:
        return False
    if name in ("exit", "return"):
        return bool(args) and status_zero(args[0])
    return name in ALWAYS_OK


def whole_success(words):
    """Whether these words are one always-ok command and nothing more:
    `true`, `:`, `exit 0`, `sleep 0`, `echo any words`. `true f` is not: the
    `or` before it is more likely an argument (`jq -e .a or true f`)."""
    if not command_ok(words):
        return False
    name, args = unwrapped(words)
    if name in ("echo", "printf"):
        return True
    if name in ("exit", "return", "sleep"):
        return len(args) == 1
    return not args


def prose_or(lists):
    """`... or true` in a check, as (the command, `or true`), or None. Only an
    `or` followed by a whole always-ok command to the end of its simple command
    counts (pass gcg-195194 wrote `podman images | grep -q NAME or true`)."""
    for pipes in lists:
        for _, words in pipes:
            for i in range(1, len(words)):
                if words[i].lower() == "or" and whole_success(words[i + 1:]):
                    name, _ = unwrapped(words[:i])
                    return name or words[0], " ".join(words[i:i + 2])
    return None


def split_pipelines(pipes):
    """An and-or list's pipelines as (operator before it, [commands])."""
    out = []
    for op, words in pipes:
        if op == "|" and out:
            out[-1][1].append(words)
        else:
            out.append((op, [words]))
    return out


def list_cannot_fail(pipes, pipefail):
    """Whether an and-or list always exits 0: its last pipeline always does,
    and it follows `||` (or it is the only one, or `&&` after one that also
    cannot fail)."""
    chain = split_pipelines(pipes)
    for i in range(len(chain) - 1, -1, -1):
        op, commands = chain[i]
        last_ok = (all(command_ok(c) for c in commands) if pipefail
                   else command_ok(commands[-1]))
        if commands[0] and commands[0][0] == "!":
            last_ok = False
        if not last_ok:
            return False
        if op != "&&":
            return True
    return True


# Reserved words at the start of a command, for the compound-command reading
# below (home-manager-832c.11.33.1). Loops and case are read as opaque: their
# status depends on what ran last, so they are never proved to exit 0.
RESERVED = {"if", "then", "elif", "else", "fi", "{", "}", "!",
            "for", "while", "until", "case", "select", "do", "done", "esac"}
LOOPS = {"for", "while", "until", "case", "select"}
LOOP_ENDS = {"done", "esac"}


def compound_tokens(lists):
    """shell_lists() output as one flat stream: ("kw", word) for a reserved
    word that starts a command, ("op", op) between pipelines, ("sep", None)
    between lists and ("cmd", words) for each simple command."""
    tokens = []
    for n, pipes in enumerate(lists):
        if n:
            tokens.append(("sep", None))
        for op, words in pipes:
            if op:
                tokens.append(("op", op))
            while words and words[0] in RESERVED:
                tokens.append(("kw", words[0]))
                if words[0] in LOOPS:  # `for i in a b`: the rest is the loop's
                    words = []
                    break
                words = words[1:]
            if words:
                tokens.append(("cmd", words))
    return tokens


def parse_compound(tokens):
    """The token stream as a sequence of and-or lists, each a list of
    (operator, node). A node is ("simple", words), ("if", bodies),
    ("group", body), ("not", node) or ("opaque", None) for a loop or case.
    Raises ValueError for a stream it cannot read."""
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else (None, None)

    def expect(word):
        nonlocal pos
        if peek() != ("kw", word):
            raise ValueError(f"expected {word}")
        pos += 1

    def sequence(stops):
        nonlocal pos
        seq = []
        while True:
            while peek()[0] == "sep":
                pos += 1
            kind, value = peek()
            if kind is None or (kind == "kw" and value in stops):
                return seq
            seq.append(and_or())
            if peek()[0] == "sep":
                continue
            kind, value = peek()
            if not (kind is None or (kind == "kw" and value in stops)):
                raise ValueError("a command runs on from a compound")

    def and_or():
        nonlocal pos
        items = [(None, node())]
        while peek()[0] == "op":
            op = peek()[1]
            pos += 1
            items.append((op, node()))
        return items

    def node():
        nonlocal pos
        kind, value = peek()
        if kind == "cmd":
            pos += 1
            return ("simple", value)
        if kind != "kw":
            raise ValueError("no command")
        pos += 1
        if value == "!":
            return ("not", node())
        if value == "{":
            body = sequence({"}"})
            expect("}")
            return ("group", body)
        if value == "if":
            bodies = []
            conditions = [sequence({"then"})]
            expect("then")
            bodies.append(sequence({"elif", "else", "fi"}))
            while peek() == ("kw", "elif"):
                pos += 1
                conditions.append(sequence({"then"}))
                expect("then")
                bodies.append(sequence({"elif", "else", "fi"}))
            if peek() == ("kw", "else"):
                pos += 1
                bodies.append(sequence({"fi"}))
            expect("fi")
            return ("if", {"conditions": conditions, "bodies": bodies})
        if value in LOOPS:
            depth = 1
            while depth:
                kind, word = peek()
                if kind is None:
                    raise ValueError("an unclosed loop")
                pos += 1
                if kind == "kw":
                    depth += (word in LOOPS) - (word in LOOP_ENDS)
            return ("opaque", None)
        raise ValueError(f"an unexpected {value}")

    seq = sequence(set())
    if pos != len(tokens):
        raise ValueError("unread tokens")
    return seq


def exits_early(seq):
    """Whether a command anywhere in seq can leave the shell with a status
    that is not 0 (`exit 1`, `exit $rc`, `return 2`)."""
    def walk(node):
        kind, value = node
        if kind == "simple":
            words = command_words(value)
            return bool(words) and words[0] in ("exit", "return") and words[1:2] != ["0"]
        if kind == "not":
            return walk(value)
        if kind == "group":
            return exits_early(value)
        if kind == "if":
            return any(exits_early(s) for s in value["conditions"] + value["bodies"])
        return kind == "opaque"
    return any(walk(n) for items in seq for _, n in items)


def node_cannot_fail(node, pipefail):
    """Whether one node always exits 0. An if does when every branch does (no
    branch taken exits 0 too); a { } group when its last command does."""
    kind, value = node
    if kind == "simple":
        return command_ok(value)
    if kind == "group":
        return sequence_cannot_fail(value, pipefail)
    if kind == "if":
        return (not any(exits_early(c) for c in value["conditions"])
                and all(sequence_cannot_fail(b, pipefail) for b in value["bodies"]))
    return False  # `!` and loops: not proved


def sequence_cannot_fail(seq, pipefail):
    """Whether a compound's body always exits 0: nothing in it exits early
    with a failure and its last and-or list cannot fail."""
    if not seq:
        return True  # an empty branch: bash refuses it, so no verdict is lost
    return not exits_early(seq[:-1]) and and_or_cannot_fail(seq[-1], pipefail)


def and_or_cannot_fail(items, pipefail):
    """list_cannot_fail() for parsed nodes."""
    chain = []
    for op, n in items:
        if op == "|" and chain:
            chain[-1][1].append(n)
        else:
            chain.append((op, [n]))
    for i in range(len(chain) - 1, -1, -1):
        op, nodes = chain[i]
        if pipefail:
            ok = all(node_cannot_fail(n, pipefail) for n in nodes)
        else:
            ok = node_cannot_fail(nodes[-1], pipefail)
        if not ok:
            return False
        if op != "&&":
            return True
    return True


def set_flags(lists):
    """(errexit, pipefail) as `set` turns them on anywhere in the check."""
    errexit = pipefail = False
    for pipes in lists:
        for _, words in pipes:
            if not words or words[0] != "set":
                continue
            for n, word in enumerate(words[1:], start=1):
                if re.fullmatch(r"-[a-zA-Z]*e[a-zA-Z]*", word):
                    errexit = True
                if word == "-o" and n + 1 < len(words):
                    errexit |= words[n + 1] == "errexit"
                    pipefail |= words[n + 1] == "pipefail"
    return errexit, pipefail


def vacuous(check):
    """Why this check cannot fail, or None when it can. None also when the
    shell is too unusual to read: this rule refuses only what it can prove."""
    flat, _ = substitutions(" ".join(check.split()))  # plan.py runs it on one line
    try:
        lists = shell_lists(flat)
    except ValueError:
        return None
    if not lists:
        return None
    errexit, pipefail = set_flags(lists)
    depth = 0  # inside a loop or an if, an `exit 0` is one branch, not the end
    for pipes in lists[:-1]:
        if depth == 0 and len(pipes) == 1 and pipes[0][1][:2] == ["exit", "0"]:
            return "it runs `exit 0` before the command that tests anything"
        for _, words in pipes:
            for word in words[:1] + [w for w in words[1:2] if words[0] in KEYWORDS]:
                depth += (word in OPENERS) - (word in CLOSERS)
    if errexit and any(not list_cannot_fail(p, pipefail) for p in lists):
        return None
    try:
        tree = parse_compound(compound_tokens(lists))
    except ValueError:
        return None
    if not tree or not and_or_cannot_fail(tree[-1], pipefail):
        return None
    if len(tree[-1]) == 1 and tree[-1][0][1][0] in ("if", "group"):
        kind = tree[-1][0][1][0]
        if kind == "if":
            return "it ends in an `if ... fi` whose every branch exits 0"
        return "it ends in a `{ ...; }` group whose last command exits 0"
    tail = split_pipelines(lists[-1])
    op, commands = tail[-1]
    last = " ".join(commands[-1][:2]) if commands[-1][0] in ("exit", "return") \
        else commands[-1][0]
    if op == "||":
        return f"it ends in `|| {last}`, which exits 0 when the test fails"
    if op == "&&" and any(n[0] != "simple" for _, n in tree[-1]):
        return f"it ends in `&& {last}` after a compound command that exits 0"
    if op == "|" or len(commands) > 1:
        return f"its pipeline ends in `| {last}`, which exits 0 whatever the test found"
    if len(lists) > 1:
        return f"it ends in `; {last}`, which exits 0 whatever ran before it"
    return f"it is only `{last}`, which tests nothing"


def host_path_known(path, repo):
    """Whether a host path is one the check can know exists."""
    path = path.rstrip("/") or "/"
    if any(path == root or path.startswith(root + "/") for root in HOST_ROOTS):
        return True
    home = HOME.match(path)
    if not home:
        return False
    rest = home.group(1)
    if any(rest == d or rest.startswith(d + "/") for d in HOME_DIRS):
        return True
    if rest == CHECKOUT:
        return True
    if rest.startswith(CHECKOUT + "/"):
        inner = clean_path(rest[len(CHECKOUT) + 1:])
        return bool(inner) and (repo is None or tree_has(repo, inner))
    return False


def host_paths(check):
    """The absolute host paths this check reads, in order, without repeats."""
    flat, bodies = substitutions(" ".join(check.split()))
    try:
        lists = shell_lists(flat)
    except ValueError:
        lists = []
    found = []
    for pipes in lists:
        for _, words in pipes:
            words = command_words(words)
            if not words or words[0].rsplit("/", 1)[-1] in NOT_HOST:
                continue
            name = words[0].rsplit("/", 1)[-1]
            args, pattern = words[1:], name in PATTERN_FIRST
            for n, word in enumerate(args):
                if n and args[n - 1] == "-c" and INLINE_CODE.fullmatch(name):
                    # `python3 -c "...sys.path.insert(0, '/srv/marble/...')"` read a
                    # path only the container has (pass gcg-814771); `sh -c` is a script.
                    found += (host_paths(word) if name in ("sh", "bash") else
                              re.findall(r"(?<![\w.:/-])(/[\w.-]+(?:/[\w.-]+)+)", word))
                    continue
                if word in ("-e", "-f", "--regexp") and name in PATTERN_FIRST:
                    pattern = False
                if word.startswith("-"):
                    word = word.partition("=")[2]
                elif pattern:
                    pattern = False  # the pattern or program, not a file
                    continue
                if n and args[n - 1] in ("-e", "--regexp") and name in PATTERN_FIRST:
                    continue
                if word.startswith("/") and not re.search(r"\s|://", word):
                    found.append(word)
    for body in bodies:
        found += host_paths(body)
    return list(dict.fromkeys(found))


def spelled_or(check):
    """(command, `or true`) when the check writes `or true` in words, or None."""
    flat, _ = substitutions(" ".join(check.split()))
    try:
        return prose_or(shell_lists(flat))
    except ValueError:
        return None


def _inspect_format_templates(check):
    """Every `--format` template a `podman image inspect` run in check carries.

    The flag may be `-f`, `--format`, or `--format=`; the template may be
    single- or double-quoted or bare. Reading the quoted token keeps a pipe
    inside the template from ending the command early.
    """
    templates = []
    runs = list(INSPECT_RUN.finditer(check))
    for n, run in enumerate(runs):
        stop = runs[n + 1].start() if n + 1 < len(runs) else len(check)
        rest = check[run.end():stop]
        flag = INSPECT_FORMAT_FLAG.search(rest)
        if flag is None:
            continue
        tail = rest[flag.end():]
        if tail[:1] in ("'", '"'):
            end = tail.find(tail[0], 1)
            templates.append(tail[1:end] if end >= 0 else tail[1:])
        else:
            bare = re.match(r"\S+", tail)
            if bare:
                templates.append(bare.group(0).strip("'\""))
    return templates


def image_inspect_template_problems(label, check):
    """Why a check cannot use a `podman image inspect --format` template field
    podman image inspect cannot evaluate. Every action in the template is
    read (plain, pipe, `with`, and `index` forms), and a nested `.Config`
    field is checked against the fields podman can evaluate there."""
    problems = []
    top = ", ".join(f"`{f}`" for f in sorted(INSPECT_TEMPLATE_FIELDS))
    nested = ", ".join(f"`{f}`" for f in sorted(INSPECT_CONFIG_FIELDS))
    for template in _inspect_format_templates(check):
        for action in INSPECT_TEMPLATE_ACTION.finditer(template):
            text = INSPECT_TEMPLATE_STRING.sub("", action.group(1))
            for path in INSPECT_TEMPLATE_PATH.finditer(text):
                if path.start() > 0 and text[path.start() - 1] == ")":
                    continue  # `(.Config).WorkingDir`: the inner field was read
                first, second = path.group(1), path.group(2)
                if first not in INSPECT_TEMPLATE_FIELDS:
                    problems.append(f"{label}: the check runs `podman image inspect` with a --format "
                                    f"template field `.{first}`, which podman image inspect "
                                    f"cannot evaluate; the valid --format fields for podman image "
                                    f"inspect are {top}.")
                elif first == "Config" and second and second not in INSPECT_CONFIG_FIELDS:
                    problems.append(f"{label}: the check runs `podman image inspect` with a --format "
                                    f"template field `.Config.{second}`, which podman image inspect "
                                    f"cannot evaluate; the valid nested Config fields are {nested}.")
    return problems


def relative_path_problems(label, check, paths):
    """The check names a file the change edits by its repository path. The check
    runs on loving-kypris from the home directory, not in a clone, so it fails
    whatever the change did: `test -f AGENTS.md` failed the settle step of
    ma-43d030e7 and ma-7hyon2m3 (2026-12-25) after a deploy that worked."""
    named = [x for x in dict.fromkeys(paths)
             if re.search(r"(?<![\w./~$-])" + re.escape(x) + r"(?![\w/.-])", check)]
    # A directory or file under the change's own top-level directories counts too:
    # `python3 -m unittest discover -s marble/city/tests` failed the settle step of
    # ma-2oko67ok (pass gcg-814402) ten times, and the undo reverted a working fix.
    tops = {x.split("/", 1)[0] for x in paths if "/" in x}
    for token in re.findall(r"(?<![\w./~$:-])([\w][\w.-]*/[\w./-]*)", check):
        token = token.rstrip("/.")
        if token.split("/", 1)[0] in tops and token not in named:
            named.append(token)
    problems = []
    for path in named:
        if lanes.lane(path) == lanes.MARBLE:
            problems.append(f"{label}: the check names `{path}` as a path, but it runs in the "
                            "home directory on loving-kypris, which has no clone of Marble's "
                            "repository. Test what the change does instead.")
        else:
            problems.append(f"{label}: the check names `{path}` as a path, but it runs in the "
                            "home directory on loving-kypris, not in a clone. Name it "
                            f"`{STATE_REPO.host_checkout}/{path}`.")
    return problems


def check_problems(label, check, repo):
    """Why this check cannot prove the change works: it cannot fail, it uses a
    `podman image inspect` --format template field podman image inspect cannot
    evaluate, or it reads a host path nothing says exists."""
    problems = []
    problems += image_inspect_template_problems(label, check)
    spelled = spelled_or(check)
    if spelled:
        command, words = spelled
        problems.append(f"{label}: the check `{clip(check, 120)}` writes `{words}`. `or` is "
                        f"not shell syntax: `{words}` becomes arguments to `{command}`, so the "
                        "check tests the wrong thing and fails a working change. Remove it; "
                        "use `||` only to fail (`|| exit 1`).")
    why = None if spelled else vacuous(check)
    if why:
        problems.append(f"{label}: the check `{clip(check, 120)}` cannot fail: {why}. A check "
                        "exits nonzero when the change does not work, so drop the "
                        "unconditional success and let the test's own status be the check's: "
                        "`podman healthcheck run NAME`, or "
                        "`test \"$(podman logs --since 10m NAME 2>&1 | grep -c 'pattern')\" "
                        "-eq 0`.")
    unknown = [p for p in host_paths(check) if not host_path_known(p, repo)]
    if unknown:
        problems.append(f"{label}: the check reads {', '.join(f'`{p}`' for p in unknown)}, a "
                        "host path that nothing in units.json or the repository says exists. "
                        "The check runs on loving-kypris, where a container's paths do not "
                        "exist: read a container's file with `podman exec NAME cat /path`, its "
                        "logs with `podman logs --since 10m NAME`, a unit's journal with "
                        "`journalctl --user -u UNIT --since -10m`, and a repository file under "
                        f"`{STATE_REPO.host_checkout}/`.")
    return problems


def schema_problems(n, change):
    """The problems in one change's shape; other rules run only on a dict."""
    label = f"item {n}"
    problems = []
    for key in ("title", "plan", "check"):
        value = change.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{label} has no {key}; write one")
    for key in ("files", "units"):
        value = change.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            problems.append(f"{label} `{key}` is not a list of names")
    issue = change.get("issue")
    if issue is not None and not (isinstance(issue, int) and not isinstance(issue, bool)):
        problems.append(f"{label} `issue` is not a number")
    return problems


def comment_only_config_problem(label, change):
    """Why a config change is only a comment plus a restart, or None.

    The title and plan describe a comment-only edit, or only note a gap
    with a later rebuild, and name no concrete functional edit: a setting,
    a probe, or a threshold counts as one, so naming one passes. Pass
    gcg-612353 changes c1 and c2 were `Note <unit> 1-commit gap` plans
    (`<unit> is 1 commit behind source ...; rebuild when source is
    updated`); the apply step turned each note into one comment line, and
    deploy restarted the named unit for a change with no functional
    effect. The check reads the title and plan only: a check's own probe
    is not the edit that makes the change functional.
    """
    text = "\n".join(str(change.get(k) or "") for k in ("title", "plan"))
    comment_only = COMMENT_ONLY_EDIT.search(text)
    noted_gap = (NOTED_GAP.search(text) and LATER_REBUILD.search(text))
    if not (comment_only or noted_gap):
        return None
    if FUNCTIONAL_EDIT.search(text):
        return None
    return (f"{label}: `comment_only_config`: its only effect is a comment plus a "
            "restart, so it changes no behaviour. A comment line in a file the "
            "deploy restarts from, or a noted gap with a later rebuild "
            "(`1 commit behind source ...; rebuild when source is updated`), "
            "restarts the named unit for no functional effect. Drop this change "
            "and note the gap in the answer instead, or name a concrete "
            "functional edit: a setting, a probe, or a threshold counts as one.")


def change_problems(n, change, units, repo, claims=(set(), set())):
    """Every problem the policy finds in one change. claims is (files, units)
    another agent holds."""
    label = f"item {n} ({clip(change.get('title') or 'no title', 60)})"
    cls = change.get("class")
    cls = cls.strip() if isinstance(cls, str) else ""
    if not cls:
        return [f"{label} has no class; use one of {', '.join(sorted(CLASSES))}"]
    if cls in RETIRED:
        return [f"{label}: `{cls}` is a retired class: {RETIRED[cls]}"]
    if cls not in CLASSES:
        return [f"{label}: `{cls}` is not a class; use one of {', '.join(sorted(CLASSES))}"]

    problems = []
    files = change.get("files") if isinstance(change.get("files"), list) else []
    named = change.get("units") if isinstance(change.get("units"), list) else []
    text = text_of(change)

    if cls == "hold":
        missing = [] if lifts_only(change, units, repo) else hold_missing(change)
        if missing:
            problems.append(f"{label}: a hold needs {', '.join(missing)}. The comment goes on the "
                            "line above the Image= it holds, and names the reason, the lift "
                            "condition and the issue URL.")
        problems += hold_problems(change, units, repo)
    if cls == "deletion":
        problems.append(f"{label}: a deletion is Tao's decision (ADR-0014): file a marble-self "
                        "bead that asks him, and plan no deletion.")
    if cls == "config":
        comment_only = comment_only_config_problem(label, change)
        if comment_only:
            problems.append(comment_only)
    if cls == "migration":
        database = str(change.get("database") or "").strip()
        if not MIGRATION_STAGES_BUILT:
            problems.append(f"{label}: the marble-migration lane is switched off "
                            "(MIGRATION_STAGES_BUILT), so no migration runs. File a marble-self "
                            "bead naming the migration.")
        elif not database:
            problems.append(f"{label}: a migration names its `database`: the database unit in "
                            "units.json that it moves.")
        elif not is_database(units.get(database) or {}):
            problems.append(f"{label}: `{database}` is not a database unit in units.json; a "
                            "migration moves a database (PostgreSQL, Redis, TimescaleDB).")
        elif not any(kind in str((units.get(database) or {}).get("image") or "").lower()
                     for kind in MIGRATING_DATABASES):
            problems.append(f"{label}: `{database}` is not a PostgreSQL database, and the "
                            "migration lane copies PostgreSQL only. File a marble-self bead "
                            "naming the migration.")

    paths = [clean_path(p) for p in files]
    if FACTORY_IMAGE in paths:
        problems.append(f"{label}: `{FACTORY_IMAGE}` is the factory's image, and no plan "
                        "changes it, whatever its class. The post-update pass's factory steps "
                        "build, rehearse and ship it.")

    claimed_files, claimed_units = claims
    hit = sorted(({p for p in paths if p} - ALWAYS_ALLOWED) & claimed_files)
    if hit:
        problems.append(f"{label}: it touches {', '.join(f'`{p}`' for p in hit)}, and another "
                        "agent's claim holds it. Plan no change to a claimed file; leave it for "
                        "a later pass.")
    busy = sorted({str(u).rsplit(".", 1)[0] for u in named}
                  & {u.rsplit(".", 1)[0] for u in claimed_units})
    if busy:
        problems.append(f"{label}: another agent's claim holds the units "
                        f"{', '.join(f'`{u}`' for u in busy)}. Plan no change to a claimed unit.")

    names = sorted(units)
    for unit in named:
        if not UNIT_NAME.fullmatch(str(unit).strip()):
            problems.append(f"{label}: `{unit}` is not a unit name: spell it as units.json "
                            "does, with its suffix (`.service`, `.timer`, `.container` or "
                            "`.socket`).")
            continue
        if unit in units:
            continue
        close = difflib.get_close_matches(unit, names, n=3, cutoff=0.6)
        real = ", ".join(f"`{u}`" for u in close) if close else \
            ", ".join(f"`{u}`" for u in names[:5]) or "none"
        problems.append(f"{label}: `{unit}` is not in units.json, so it does not exist. "
                        f"Real names are {real}.")
    for raw, path in zip(files, paths):
        if path is None:
            problems.append(f"{label}: `{str(raw).strip() or '(empty)'}` is not a path inside "
                            "the repository.")
        elif repo is not None and not tree_has(repo, path):
            where = ("Marble's repository" if isinstance(repo, LaneTree)
                     and lanes.lane(path) == lanes.MARBLE else "openclaw-config")
            problems.append(f"{label}: `{path}` is not a file in {where}'s {MAIN}. "
                            "Name a path that exists there.")

    check = str(change.get("check") or "")
    if "is-active" in check.lower() and not BEHAVIOUR.search(check):
        problems.append(f"{label}: the check `{clip(check, 120)}` tests only whether a unit is "
                        "running, and the deploy step already restarts and tests it. Test "
                        "behaviour: `podman healthcheck run NAME`, "
                        "`podman logs --since 10m NAME | grep 'pattern'`, or an HTTP or database "
                        "query.")
    problems += check_problems(label, check, repo)
    problems += relative_path_problems(label, check, [x for x in paths if x])

    found = refs(text, units)
    floats = {(unit_of(name, units) or name) for name, tag in found if floating(tag)}
    for name, tag in found:
        unit = unit_of(name, units)
        facts = units.get(unit) or {}
        current = image_base(facts.get("image")).lower()
        if unit and is_database(facts) and cls != "migration":
            if name == current and image_tag(facts.get("image")).lower() == tag:
                continue
            problems.append(f"{label}: `{unit}` is a database, and `{name}:{tag}` moves its image. "
                            "A database image moves only as class `migration`, which names "
                            "its `database` and runs through the marble-migration workflow.")
            continue
        if floating(tag) or cls == "hold":
            continue
        if (unit or name) in floats:
            continue  # the same image also appears floating: this is a move to a float
        base = current or name
        problems.append(f"{label}: `{name}:{tag}` sets an exact tag"
                        + (f" on `{unit}`" if unit else "")
                        + ". A unit's image floats, or the unit carries a hold. Float it "
                        f"(`{base}:latest` with `AutoUpdate=registry`), or plan class hold with a "
                        "`# marble-hold:` comment that gives the reason, the lift condition and "
                        "an issue URL.")

    if AUTOUPDATE.search(text) and re.search(r"\bregistry\b", text, re.I) and not REMOVE.search(text):
        named_units = change.get("units") if isinstance(change.get("units"), list) else []
        for u in named_units:
            img = str((units.get(u) or {}).get("image") or "").strip()
            first = img.split("/", 1)[0] if img else ""
            if img and (first == "localhost" or "/" not in img or ("." not in first and ":" not in first)):
                problems.append(
                    f"{label}: proposes `AutoUpdate=registry` on local image `{img}` ({u}). "
                    "Locally built images have no remote registry and break podman-auto-update.service."
                )

    if AUTOUPDATE.search(text) and REMOVE.search(text) and cls != "hold":
        problems.append(f"{label}: it removes `AutoUpdate=` outside a hold. Only class hold "
                        "removes it, and it writes a `# marble-hold:` comment with the reason, "
                        "the lift condition and an issue URL.")

    for finding in secret_findings(text):
        problems.append(f"{label}: {finding}. Name the secret's file or Podman secret instead, "
                        "and never write the value in the plan.")
    for kept in owner_keep.plan_removals(text, owner_keeps(repo), file=BUNDLE):
        problems.append(f"{label}: {owner_keep.describe(kept)}. A `# owner-keep:` marker is the "
                        "owner's decision: plan no change that removes its setting or the marker; "
                        "the deploy step refuses it.")
    return problems


def owner_keeps(repo):
    """(unit, token, marker) for every `# owner-keep:` token in main's bundle:
    origin/main for a Main, the file on disk for a plain directory (a test's
    checkout), none without a repository."""
    if repo is None:
        return []
    try:
        text = state_tree(repo).read(BUNDLE) or ""
    except (OSError, subprocess.SubprocessError):
        text = ""
    return owner_keep.kept(text, name=BUNDLE)


def recreated_units(change):
    """The units a change would have the deploy create again, as far as a plan
    can tell before any diff exists: its named units when it touches the bundle
    or a systemd user unit (deploy.py's restart_units), and every systemd user
    unit it edits."""
    files = change.get("files") if isinstance(change.get("files"), list) else []
    named = change.get("units") if isinstance(change.get("units"), list) else []
    paths = [p for p in (clean_path(f) for f in files) if p]
    found = set()
    if BUNDLE in paths or any(p.startswith("systemd/user/") for p in paths):
        found |= {str(u).strip() for u in named}
    for path in paths:
        if path.startswith("systemd/user/"):
            name = path.removeprefix("systemd/user/").split("/")[0].removesuffix(".d")
            if "@" not in name and name.endswith((".service", ".timer", ".socket")):
                found.add(name)
    return found


def migrating_units(path=MIGRATING):
    """The units assets/migrating-units.json lists, or none when it cannot be read
    (the deploy's gate then refuses on its own)."""
    try:
        return set(json.loads(Path(path).read_text())["units"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def live_gate(units):
    """`backup_gate.py check` in a subprocess, bounded by GATE_TIMEOUT: the
    verdict for these units, or None when it gives none in time. The deploy
    step's gate stays the authority and fails closed, so a gate that cannot run
    here refuses nothing; it only says so on stderr."""
    try:
        proc = subprocess.run([sys.executable, str(BACKUP_GATE), "check"], capture_output=True,
                              text=True, timeout=GATE_TIMEOUT, stdin=subprocess.DEVNULL)
        report = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"the backup gate was not read at plan time: {clip(e)}", file=sys.stderr)
        return None
    if not isinstance(report, dict):
        return None
    keep = set(units)
    report["units"] = [u for u in report.get("units") or [] if isinstance(u, dict)
                       and u.get("unit") in keep]
    return report


def backup_problems(changes, gate, migrating=None):
    """The backup gate's refusals, at plan time (bead home-manager-832c.8.12).

    A change that has the deploy create a migrate-on-start unit again while no
    receipt is fresh is refused by the deploy before it pushes, a hard failure
    of the change and the pass. Asking the same gate here turns that into
    feedback: the model drops the change from this pass, with the reason, and
    plans it again after the job's next receipt. changes: [(n, change)].
    """
    migrating = migrating_units() if migrating is None else migrating
    wanted = {n: recreated_units(change) & migrating for n, change in changes}
    every = sorted(set().union(*wanted.values())) if wanted else []
    if not every:
        return []
    report = gate(every)
    if not isinstance(report, dict) or report.get("state") != "refused":
        if isinstance(report, dict) and report.get("state") == "unavailable":
            print(f"the backup gate is unavailable at plan time, so the deploy decides: "
                  f"{clip(report.get('message') or '', 300)}", file=sys.stderr)
        return []
    refused = {u["unit"]: [str(p) for p in u.get("problems") or []]
               for u in report.get("units") or [] if not u.get("ok")}
    problems = []
    for n, change in changes:
        label = f"item {n} ({clip(change.get('title') or 'no title', 60)})"
        for unit in sorted(wanted[n] & set(refused)):
            problems.append(f"{label}: it has the deploy create `{unit}` again, and `{unit}` "
                            f"migrates its data on start, but the backup gate refuses that now: "
                            f"{clip('; '.join(refused[unit]), 400)}. Drop this change from this "
                            "pass and name it in the answer as a follow-up for a pass after that "
                            "job's next successful receipt; the deploy step would refuse it before "
                            "pushing (backup_gate_refused).")
    return problems


def tombstone_problems(n, change, tombs):
    """A change that a pass deployed and undid stays out of plans while its
    tombstone lasts (ADR-0009). The prompt said so, but nothing refused it: pass
    gcg-182551 planned the seekarr health check that gcg-174659 had undone,
    under a reworded title (bead home-manager-832c.17). A plan may try it again
    once, when it names the revert commit and says what is different; after a
    second failure the tombstone refuses it until it expires."""
    row = tomblib.repeat_of(change.get("title") or "", change.get("files"), change.get("units"), tombs)
    if row is None:
        return []
    sha = str(row.get("revert_sha") or "").strip()
    # The plan names the revert commit, or the undone pass when no sha was kept.
    ref = sha[:7] if len(sha) >= 7 else str(row.get("pass") or "").strip()
    attempts = tomblib.attempts_of(row)
    if ref and attempts < 2 and ref in str(change.get("plan") or ""):
        return []
    until = str(row.get("expires_at") or "")[:10] or "it expires"
    said = (f"item {n} ({clip(change.get('title'), 80)}): pass {row.get('pass') or '?'} made this "
            f"change and undid it on {str(row.get('recorded_at') or '')[:10] or '?'} "
            f"({clip(row.get('reason') or 'its check failed', 160)}; revert {sha[:9] or 'unknown'})")
    if attempts >= 2 or not ref:
        why = f"It has failed {attempts} times" if attempts >= 2 else "Its tombstone names no revert"
        return [f"{said}. {why}, so no plan makes it again before {until}: drop this item."]
    return [f"{said}. Drop this item, or keep it only with a new approach: name `{ref}` in its "
            f"`plan` and say what is different this time. The tombstone lasts until {until}."]


NO_FRESHNESS = "no freshness data, so no hold is checked against pending updates"


def read_freshness(pass_dir, notes=None):
    """The freshness step's freshness/freshness.json, or {} when there is none.
    Without it the pending-update rule sees no update, so say so on stderr and,
    when notes is a list, append the same line to it for the verdict."""
    path = Path(pass_dir) / FRESHNESS
    try:
        data = json.loads(path.read_text())
        why = None if isinstance(data, dict) else f"{path} is not an object"
    except (OSError, ValueError) as e:
        why = f"{path}: {clip(e)}"
    if why is None:
        return data
    print(f"{NO_FRESHNESS}: {why}", file=sys.stderr)
    if notes is not None:
        notes.append(f"The classify check had {NO_FRESHNESS} ({why}).")
    return {}


def has_hold(plan):
    """True when the plan holds a change of class hold."""
    changes = plan.get("changes") if isinstance(plan, dict) else None
    return any(isinstance(c, dict) and str(c.get("class") or "").strip() == "hold"
               for c in changes or [])


def fresh_entries(fresh):
    """(key, unit, entry) for each unit entry in freshness.json."""
    for key in ("pending_digests", "floating", "failed_checks"):
        for item in (fresh or {}).get(key) or []:
            if isinstance(item, dict):
                unit = str(item.get("Unit") or item.get("unit") or "").strip()
                if unit:
                    yield key, unit, item


def held_units(change, units):
    """The units a hold names: in `units`, and in the `# marble-hold:` lines it writes."""
    held = {u.strip() for u in change.get("units") or [] if isinstance(u, str)}
    for _, hold in hold_lines(text_of(change)):
        if hold.get("unit") in units:
            held.add(hold["unit"])
    return held


def checkout_held(repo, units):
    """The units the checkout already holds (holds.read of the clone)."""
    if repo is None:
        return set()
    return {hold["unit"] for hold in holdlib.read(units, repo_dir(repo))
            if hold.get("unit")}


def lifts_only(change, units, repo):
    """Whether a hold change only lifts holds: it writes no `# marble-hold:`
    line and every unit it names is one the checkout already holds. Lifting
    stays easy, so such a change needs no comment, URL, reason or lift."""
    named = held_units(change, units)
    return (not hold_lines(text_of(change)) and bool(named)
            and named <= checkout_held(repo, units))


def new_held(change, units, repo):
    """The units this hold newly holds: those the checkout holds nowhere. A
    change to a unit that already has a hold lifts, edits or relaxes it, and
    the owner's policy keeps lifting easy, so it is never new."""
    return held_units(change, units) - checkout_held(repo, units)


def states_break(text):
    """Whether this text states a break: a break word that is not part of a
    URL (`#breaking-changes`) and not negated in its clause ("no breaking
    changes", "does not break")."""
    text = URL.sub(" ", str(text or ""))
    for m in BREAK.finditer(text):
        clause = re.split(r"[.;:,!?()\n]", text[:m.start()])[-1]
        if not NEGATION.search(" ".join(clause.split()[-4:])):
            return True
    return False


def break_stated(change, unit):
    """Whether the change states a break for this unit: in the `reason=` of a
    hold line for it first, else in the title or plan without the hold lines
    (so another unit's reason does not count for this one)."""
    found = hold_lines(text_of(change))
    if any(hold.get("unit") == unit and states_break(hold.get("reason"))
           for _, hold in found):
        return True
    prose = f"{change.get('title') or ''}\n{change.get('plan') or ''}"
    for segment, _ in found:
        prose = prose.replace(segment, " ")
    return states_break(prose)


def hold_evidence_problems(n, change, units, repo, fresh):
    """A new hold is for a break the release notes show (owner policy: images
    float). Pass gcg-195194 held three units for their pending digests and a
    locally built image "until the image is available" (bead
    home-manager-832c.27). A unit the checkout already holds is never checked
    here: lifting or relaxing a hold needs no evidence."""
    held = new_held(change, units, repo)
    if not held:
        return []
    label = f"item {n} ({clip(change.get('title') or 'no title', 60)})"
    local = {u for u in held
             if str((units.get(u) or {}).get("auto_update") or "").strip().lower() == "local"}
    local |= {u for _, u, item in fresh_entries(fresh)
              if u in held and str(item.get("Policy") or "").strip().lower() == "local"}
    problems = []
    if local:
        problems.append(f"{label}: {', '.join(f'`{u}`' for u in sorted(local))} runs a locally "
                        "built image (`AutoUpdate=local`). podman auto-update never pulls it "
                        "and the weekly rebuild makes it, so a hold does nothing. Drop this "
                        "change.")
    pending = {u for key, u, _ in fresh_entries(fresh)
               if key in ("pending_digests", "floating") and u in held} - local
    unstated = {u for u in pending if not break_stated(change, u)}
    if unstated:
        problems.append(f"{label}: {', '.join(f'`{u}`' for u in sorted(unstated))} has a "
                        "pending registry digest or floating update in freshness.json, and the "
                        "hold states no break, neither in its `reason=` nor in the plan. The nightly "
                        "`podman auto-update` applies those. Hold only when the release notes "
                        "show a break, and say in the plan what breaks; otherwise drop this "
                        "change.")
    return problems


def plan_problems(plan, units, repo, claims=(set(), set()), gate=None, tombs=None, fresh=None):
    """Every problem in the plan, in a stable order. gate: units -> the backup
    gate's report (live_gate in the city); None asks no gate. tombs: the active
    tombstones (tombstones.active_tombstones in the city); None reads none.
    fresh: the pass's freshness.json; None reads none."""
    if not isinstance(plan, dict):
        return ["the plan is not an object with a `changes` list"]
    changes = plan.get("changes")
    if not isinstance(changes, list):
        return ["the plan has no `changes` list; write {\"changes\": []} when nothing changes"]
    problems, shaped = [], []
    if len(changes) > MAX_CHANGES:
        problems.append(f"the plan has {len(changes)} changes; a pass makes at most "
                        f"{MAX_CHANGES}. Keep the {MAX_CHANGES} most useful and write the rest "
                        "as a follow-up.")
    for n, change in enumerate(changes, start=1):
        if not isinstance(change, dict):
            problems.append(f"item {n} is not an object")
            continue
        shape = schema_problems(n, change)
        problems += shape
        if not shape:
            problems += change_problems(n, change, units, repo, claims)
            problems += tombstone_problems(n, change, tombs or [])
            if str(change.get("class") or "").strip() == "hold":
                problems += hold_evidence_problems(n, change, units, repo, fresh or {})
            shaped.append((n, change))
    if gate is not None:
        problems += backup_problems(shaped, gate)
    problems += answer_problems(plan)
    for finding in secret_findings(plan.get("answer") or ""):
        problems.append(f"the answer {finding}. Name the secret's file or Podman secret instead.")
    return problems


def commission_plan(directory: Path, plan: dict, units: dict, repo: StateTree, fresh: dict) -> tuple[dict, list]:
    """Only called on a well-shaped plan that passed all other guards."""
    origin = intake.provenance(directory)
    decision = {"origin": origin, "items": []}
    if any(secret_findings(c.get("justification")) for c in plan["changes"]):
        return {}, ["never put a secret in justification"]
    if origin in ("forgejo", "telegram"):
        return decision, []
    if not plan["changes"]:
        if origin == "self" and plan.get("decision") == "observe":
            decision["observe"] = True
        return decision, []
    if fresh.get("pass") != directory.name:
        fresh = {}
    try:
        context = json.loads((directory / CONTEXT).read_text())
        first = context.get("consumer_observations")
    except (OSError, ValueError, AttributeError):
        context, first = {}, None
    first = first if isinstance(first, dict) else {}
    last = {}
    problems = []
    for n, change in enumerate(plan["changes"], 1):
        why = change.get("justification")
        hold = change["class"] == "hold"
        if hold and held_units(change, units) != set(change["units"]):
            problems.append(f"item {n}: match the hold to the exact named unit")
            continue
        lifting = hold and lifts_only(change, units, repo)
        if hold and not lifting and not (isinstance(why, dict) and states_break(why.get("quote"))):
            problems.append(f"item {n}: cite an actual upstream breaking line, or observe without a change")
            continue
        if not last and any(isinstance(first.get(key), dict) and first[key].get("outcome") == "impaired"
                            and unit in change["units"] for key, (unit, _) in commission.MEASURES.items()):
            last = commission_probe.observations()
        evidence, problem = commission.assess(change, units, first, last, fresh, datetime.now(timezone.utc),
                                              lifting=lifting, context=context)
        if problem:
            problems.append(f"item {n}: not commissioned: {problem}. Drop the proposal; use changes: [] "
                            "and decision: observe if none qualify. Do not retry the same evidence.")
        elif any(item["unit"] == evidence["unit"] for item in decision["items"]):
            problems.append(f"item {n}: do not commission the same unit twice")
        else:
            decision["items"].append(dict(evidence, change_id=f"c{n}"))
    return decision, problems


def still_commissioned(directory: Path, verdict: dict, size: int) -> bool:
    """A delayed fan-out cannot reuse an old success or a changed request."""
    decision = verdict.get("commission")
    if not isinstance(decision, dict) or verdict.get("pass") != directory.name:
        return False
    origin = intake.provenance(directory)
    if decision.get("origin") != origin:
        return False
    if origin in ("forgejo", "telegram"):
        return True
    items = decision.get("items")
    if not isinstance(items, list) or len(items) != size:
        return False
    now = datetime.now(timezone.utc)
    if not 0 <= commission.age(verdict.get("checked"), now) <= 300:
        return False
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict) or item.get("change_id") != f"c{n}":
            return False
        measure = item.get("measure")
        if measure in ("break", "lift", "monitoring"):
            if not 0 <= commission.age(item.get("baseline"), now) <= 3600:
                return False
        elif not commission_probe.still_impaired(item):
            return False
    return True


def feedback_text(pass_id, problems, config=False):
    if config:
        return "\n".join([
            f"# The classify check could not run (pass {pass_id})", "",
            "This is a fault in the pass's environment, not in your plan:", "",
            *[f"- {p}" for p in problems], "",
            "The plan step fails the pass with this reason. Write `classify.json` as the",
            "step says and close the bead; do not try to fix the environment.", ""])
    lines = [f"# The classify check refused this plan (pass {pass_id})", "",
             "Gas City runs this check again for the next attempt, so fix every item below in",
             "`classify.json` and write it again. Run the check yourself, as the step says,",
             "until it exits 0. Then close the step bead with `gc.outcome=pass`.",
             "", "Only `classify.json` changes here. Do not apply anything.", ""]
    lines += [f"- {p}" for p in problems]
    lines += ["", "The rules: a plan makes at most 3 changes; every class is known; every unit is",
              "a name in `units.json`; every file exists in the repository; nothing another",
              "agent claims in `context.json` is touched; a check tests behaviour and can fail,",
              "reading no host path it cannot know; a config change is not only a",
              "comment plus a restart (`comment_only_config`): note a gap in the",
              "answer instead, unless the plan names a setting, a probe, or a",
              "threshold; an image",
              "floats or the unit has a hold; a hold is only for a break the release notes",
              "show, never for a pending digest or a locally built image; a database moves",
              "only through the migration workflow; `marble/Containerfile` is the factory's;",
              "a change that recreates a unit that migrates on start waits for a fresh",
              "backup; a change a pass undid",
              "(`tombstones` in `context.json`) comes back only once, naming its revert and",
              "its new approach; and a secret is never written out.", ""]
    return "\n".join(lines)


GATE = live_gate
TOMBS = tomblib.active_tombstones


SELF_CHECK_FLAG = "--self-check"


def self_check(argv):
    """Whether this is the model's own run (`--self-check` or MARBLE_SELF_CHECK=1).
    It prints the verdict and writes only the feedback file, never
    classify-check.json: only the native run's verdict may say a plan passed."""
    return SELF_CHECK_FLAG in (argv or ()) or os.environ.get("MARBLE_SELF_CHECK") == "1"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_sha(pass_dir):
    try:
        return plan_digest((pass_dir / "classify.json").read_bytes())
    except OSError:
        return None


def cannot_run(pass_dir, problem, mine):
    """Exit 78 for a broken environment. The native run leaves a verdict with
    `"kind": "config"` and the feedback file, so plan.py fails the step with the
    reason instead of reading a stale verdict or taking it for a refused plan."""
    print(problem, file=sys.stderr)
    if mine:
        print("the check cannot run here: stop and close the bead", file=sys.stderr)
        return EX_CONFIG
    pass_id = pass_dir.name
    try:
        write_json(pass_dir / VERDICT, {
            "ok": False, "kind": "config", "pass": pass_id, "problems": [problem],
            "checked": now(), "plan_sha256": plan_sha(pass_dir)})
        (pass_dir / FEEDBACK).write_text(feedback_text(pass_id, [problem], config=True))
    except OSError as w:
        print(f"cannot write the verdict in {pass_dir}: {clip(w)}", file=sys.stderr)
    return EX_CONFIG


def main(argv=()):
    mine = self_check(argv)
    try:
        pass_dir = resolve_pass_dir()
    except Missing as e:
        print(clip(e), file=sys.stderr)
        return EX_CONFIG
    except Unreachable as e:
        print(clip(e), file=sys.stderr)
        return EX_TEMPFAIL

    pass_id = pass_dir.name
    if not mine:
        # A verdict from an earlier run must not outlive this one: on an early
        # exit plan.py would fan out a plan nobody checked.
        try:
            (pass_dir / VERDICT).unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"cannot remove the old verdict {pass_dir / VERDICT}: {clip(e)}",
                  file=sys.stderr)
            return EX_TEMPFAIL
    try:
        units = json.loads((pass_dir / "units.json").read_text())
    except (OSError, ValueError) as e:
        return cannot_run(pass_dir, f"units.json is missing or unreadable in {pass_dir}: "
                                    f"{clip(e)}", mine)
    if not isinstance(units, dict) or not units:
        return cannot_run(pass_dir, f"units.json in {pass_dir} is empty: the context step "
                                    "did not map the units", mine)
    if not any(isinstance(f, dict) and f.get("image") for f in units.values()):
        return cannot_run(pass_dir, f"units.json in {pass_dir} carries no images: the context "
                                    "step wrote an empty map", mine)
    try:
        repo = open_main(REPO)
        if MARBLE_CLONE is not None and not same_clone(str(REPO), str(MARBLE_CLONE)):
            repo = LaneTree(repo, open_main(MARBLE_CLONE))
    except Missing as e:
        return cannot_run(pass_dir, f"{clip(e)}. The check cannot test the plan's paths, so "
                                    "no plan passes until the clone is back.", mine)

    try:
        claims = read_claims(pass_dir)
    except Missing as e:
        return cannot_run(pass_dir, clip(e), mine)

    digest = None
    decision = {}
    notes = []
    try:
        raw = (pass_dir / "classify.json").read_bytes()
        digest = plan_digest(raw)
        plan = json.loads(raw)
    except (OSError, ValueError) as e:
        plan = None
        problems = [f"classify.json is missing or not JSON in {pass_dir}: {clip(e)}. "
                    "Write {\"changes\": [...]} there."]
    else:
        fresh = read_freshness(pass_dir, notes)
        problems = plan_problems(plan, units, repo, claims, gate=GATE, tombs=TOMBS(), fresh=fresh)
        if not problems:
            decision, problems = commission_plan(pass_dir, plan, units, repo, fresh)
        # A plan that passes is not refused for this, so the Report says it:
        # stderr alone reaches nobody. Only a hold is judged on freshness.
        notes = notes if has_hold(plan) else []
    for note in notes:
        print(note)
    if not mine:
        try:
            write_json(pass_dir / VERDICT, {"ok": not problems, "pass": pass_id,
                                            "checked": now(), "problems": problems,
                                            "plan_sha256": digest, "notes": notes, "commission": decision})
        except OSError as e:
            print(f"cannot write {pass_dir / VERDICT}: {clip(e)}", file=sys.stderr)
            return EX_CONFIG

    if not problems:
        try:
            (pass_dir / FEEDBACK).unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"cannot remove the old feedback file: {clip(e)}", file=sys.stderr)
        print(f"the plan passes: {len(plan['changes'])} changes")
        if mine:
            print("self-check only: the step's own check runs again when you close the bead, "
                  "and it can still refuse the plan")
        return EX_OK

    try:
        (pass_dir / FEEDBACK).write_text(feedback_text(pass_id, problems))
    except OSError as e:
        print(f"cannot write {pass_dir / FEEDBACK}: {clip(e)}", file=sys.stderr)
        return EX_CONFIG
    for problem in problems:
        print(problem)
    print(f"the plan is refused: {len(problems)} problems; the model reads "
          f"{pass_dir / FEEDBACK} on the next attempt")
    return EX_REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
