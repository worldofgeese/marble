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
    <pass>/classify-check.json       the verdict, for plan.py

Exit codes: 0 pass, 1 refused (a verdict, costs an attempt), 75 the city or bd
did not answer (no verdict, no attempt), 78 the check cannot run here: no pass
directory, no units.json, no repository clone. Gas City 1.5.1 re-runs only a 75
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
  wrote, and every file is a path inside the repository that exists in the
  checkout;
- no change touches a file or unit another agent claims (context.json's
  `claims`, written by the same context step); AGENTS.md and GLOSSARY.md are
  shared and never count as claimed;
- a check tests real behaviour (health, logs, an HTTP or database query), not
  only whether a unit is running;
- no exact non-database image tag is introduced: the unit floats (a floating
  tag for the same image in the same plan is a float), or the change is class
  hold with a `# marble-hold:` comment carrying the reason, the lift condition
  and an issue URL;
- a database image (PostgreSQL, Redis, TimescaleDB) moves only through the
  marble-migration workflow, which is not built yet;
- migration and deletion need that workflow too, so they are refused until it
  lands;
- `marble/Containerfile` is the factory's image: no plan touches it, whatever
  its class; the post-update pass's factory steps build, rehearse and ship it;
- AutoUpdate= is removed only by class hold, with its `# marble-hold:` comment
  and an issue URL;
- a hold's `# marble-hold:` line is the form assets/checks/holds.py parses: the
  unit it holds, `<N`, the issue URL, `reason="..."`, `lift=issue` or
  `lift=release:X.Y.Z`, `created=YYYY-MM-DD` and `bead=<id>`. A line without the
  fields is accepted only when the checkout already carries it;
- the unit a hold names is a key in units.json;
- no secret is written in plaintext into the plan, title or check: name the
  secret's file or Podman secret, never its value.

"Every pending floating update needs a decision" belongs to the freshness and
decision work (ticket home-manager-832c.7.2) and is dormant until that writes
its decisions; this check has no artifact to read for it yet.
"""
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(Path(__file__).resolve().parents[1]) not in sys.path:  # assets/exitcodes.py
    sys.path.append(str(Path(__file__).resolve().parents[1]))
import holds as holdlib  # noqa: E402

from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402
MAX_CHANGES = 3
CLASSES = {"docs", "config", "security", "secret", "suppression", "restart", "hold",
           "migration", "deletion", "factory", "log-noise"}
RETIRED = {"version-bump":
           "no class bumps an image version: a unit's image floats, or the unit carries a "
           "hold, and the factory steps own marble/Containerfile and the tool versions it pins"}
DATABASES = ("postgres", "redis", "timescale", "pgvector", "mysql", "mariadb")
FLOATING = {"latest", "main", "master", "stable", "lts", "current", "edge", "rolling",
            "nightly", "dev"}
FACTORY_IMAGE = "marble/Containerfile"
# Shared files every change may touch even while another agent claims them.
ALWAYS_ALLOWED = {"AGENTS.md", "GLOSSARY.md"}
PASSES = Path(os.environ.get("MARBLE_PASSES") or "/srv/marble/passes")
CITY = Path(os.environ.get("GC_CITY") or "/srv/marble/city")
REPO = Path(os.environ.get("MARBLE_REPO") or "/srv/marble/openclaw-config")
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


class Missing(Exception):
    """The check cannot run here: no verdict, but it spends an attempt (exit 78)."""


class Unreachable(Exception):
    """The city or bd did not answer: no verdict, no attempt spent."""


def clip(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit].rpartition(" ")[0] + " ..."


def plan_digest(raw):
    """The digest of classify.json's bytes that a verdict is for (plan.py compares)."""
    return hashlib.sha256(raw).hexdigest()


def clean_path(path):
    """A path as the change names it, without a leading `./`; None when it is
    not inside the repository (absolute, empty, or climbing out with `..`)."""
    path = str(path).strip()
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or ".." in Path(path).parts:
        return None
    return path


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
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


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
        proc = subprocess.run(["bd", "show", bead, "--json"], cwd=str(CITY),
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


def image_base(image):
    """An image reference without its tag or digest."""
    return str(image or "").split("@")[0].rsplit(":", 1)[0]


def image_tag(image):
    image = str(image or "").split("@")[0]
    return image.rsplit(":", 1)[1] if ":" in image.rsplit("/", 1)[-1] else ""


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


def unit_of(name, units):
    """The unit a named image reference belongs to, or None."""
    for unit, facts in units.items():
        base = image_base((facts or {}).get("image"))
        if not base:
            continue
        base = base.lower()
        if name == base or name == base.rsplit("/", 1)[-1] or base.endswith("/" + name):
            return unit
    return None


def is_database(facts):
    image = str((facts or {}).get("image") or "").lower()
    return any(name in image for name in DATABASES)


def floating(tag):
    return tag in FLOATING or "{" in tag or "$" in tag


def text_of(change):
    return "\n".join(str(change.get(k) or "") for k in ("title", "plan", "check"))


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


def hold_problems(change, units, repo):
    """The problems in the `# marble-hold:` lines a hold's plan writes.

    A lift removes a line, and the checkout may already carry it in the older
    Containerfile form, so a line the repository already has passes without the
    fields. A new line must have them: that is what makes a hold a record and
    not a pin someone forgot.
    """
    text = text_of(change)
    problems_found = []
    existing = holdlib.known_lines(repo) if repo is not None else set()
    for line in text.splitlines():
        if holdlib.MARK not in line:
            continue
        hold = holdlib.parse_line(line)
        if hold is None:
            continue
        label = f"`{holdlib.clip_line(hold['text'])}" + "`"
        if not hold["ok"]:
            problems_found.append(f"{label} is not a hold line: {hold['error']}")
            continue
        if hold["unit"] not in units:
            problems_found.append(
                f"{label} names `{hold['unit']}`, which is not a unit in units.json. A hold "
                "names the unit it holds, so its name is in that map.")
        missing = holdlib.problems(hold, allow_legacy=hold["text"] in existing)
        if missing:
            problems_found.append(
                f"{label} needs {', '.join(missing)}. A hold line is " + holdlib.FORM
                + ", on the line above the Image= it holds.")
    return problems_found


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
    low = text.lower()

    if cls == "hold":
        missing = hold_missing(change)
        if missing:
            problems.append(f"{label}: a hold needs {', '.join(missing)}. The comment goes on the "
                            "line above the Image= it holds, and names the reason, the lift "
                            "condition and the issue URL.")
        problems += hold_problems(change, units, repo)
    if cls in ("migration", "deletion"):
        problems.append(f"{label}: a {cls} needs the marble-migration workflow (Phase 4), which "
                        "is not built yet. Plan no migration and no deletion.")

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
        elif repo is not None and not (Path(repo) / path).exists():
            problems.append(f"{label}: `{path}` is not a file in openclaw-config. Name a path "
                            "that exists there.")

    check = str(change.get("check") or "")
    if "is-active" in check.lower() and not BEHAVIOUR.search(check):
        problems.append(f"{label}: the check `{clip(check, 120)}` tests only whether a unit is "
                        "running, and the deploy step already restarts and tests it. Test "
                        "behaviour: `podman healthcheck run NAME`, "
                        "`podman logs --since 10m NAME | grep 'pattern'`, or an HTTP or database "
                        "query.")

    found = refs(text, units)
    floats = {(unit_of(name, units) or name) for name, tag in found if floating(tag)}
    for name, tag in found:
        unit = unit_of(name, units)
        facts = units.get(unit) or {}
        current = image_base(facts.get("image")).lower()
        if unit and is_database(facts):
            if name == current and image_tag(facts.get("image")).lower() == tag:
                continue
            problems.append(f"{label}: `{unit}` is a database, and `{name}:{tag}` moves its image. "
                            "A database image needs the marble-migration workflow (Phase 4), which "
                            "is not built yet, so plan no such change.")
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

    if AUTOUPDATE.search(text) and REMOVE.search(text) and cls != "hold":
        problems.append(f"{label}: it removes `AutoUpdate=` outside a hold. Only class hold "
                        "removes it, and it writes a `# marble-hold:` comment with the reason, "
                        "the lift condition and an issue URL.")

    for finding in secret_findings(text):
        problems.append(f"{label}: {finding}. Name the secret's file or Podman secret instead, "
                        "and never write the value in the plan.")
    return problems


def plan_problems(plan, units, repo, claims=(set(), set())):
    """Every problem in the plan, in a stable order."""
    if not isinstance(plan, dict):
        return ["the plan is not an object with a `changes` list"]
    changes = plan.get("changes")
    if not isinstance(changes, list):
        return ["the plan has no `changes` list; write {\"changes\": []} when nothing changes"]
    problems = []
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
    for finding in secret_findings(plan.get("answer") or ""):
        problems.append(f"the answer {finding}. Name the secret's file or Podman secret instead.")
    return problems


def feedback_text(pass_id, problems):
    lines = [f"# The classify check refused this plan (pass {pass_id})", "",
             "Gas City runs this check again for the next attempt, so fix every item below in",
             "`classify.json` and write it again. Then close the step bead with `gc.outcome=pass`.",
             "", "Only `classify.json` changes here. Do not apply anything.", ""]
    lines += [f"- {p}" for p in problems]
    lines += ["", "The rules: a plan makes at most 3 changes; every class is known; every unit is",
              "a name in `units.json`; every file exists in the repository; nothing another",
              "agent claims in `context.json` is touched; a check tests behaviour; an image",
              "floats or the unit has a hold; a database moves only through the migration",
              "workflow; `marble/Containerfile` is the factory's; and a secret is never",
              "written out.", ""]
    return "\n".join(lines)


def main():
    try:
        pass_dir = resolve_pass_dir()
    except Missing as e:
        print(clip(e), file=sys.stderr)
        return EX_CONFIG
    except Unreachable as e:
        print(clip(e), file=sys.stderr)
        return EX_TEMPFAIL

    pass_id = pass_dir.name
    try:
        units = json.loads((pass_dir / "units.json").read_text())
    except (OSError, ValueError) as e:
        print(f"units.json is missing or unreadable in {pass_dir}: {clip(e)}", file=sys.stderr)
        return EX_CONFIG
    if not isinstance(units, dict) or not units:
        print(f"units.json in {pass_dir} is empty: the context step did not map the units",
              file=sys.stderr)
        return EX_CONFIG
    if not any(isinstance(f, dict) and f.get("image") for f in units.values()):
        print(f"units.json in {pass_dir} carries no images: the context step wrote an empty map",
              file=sys.stderr)
        return EX_CONFIG
    repo = REPO if REPO.is_dir() else None
    if repo is None:
        print(f"the repository clone {REPO} is not a directory", file=sys.stderr)
        return EX_CONFIG

    try:
        claims = read_claims(pass_dir)
    except Missing as e:
        print(clip(e), file=sys.stderr)
        return EX_CONFIG

    digest = None
    try:
        raw = (pass_dir / "classify.json").read_bytes()
        digest = plan_digest(raw)
        plan = json.loads(raw)
    except (OSError, ValueError) as e:
        plan = None
        problems = [f"classify.json is missing or not JSON in {pass_dir}: {clip(e)}. "
                    "Write {\"changes\": [...]} there."]
    else:
        problems = plan_problems(plan, units, repo, claims)

    checked = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        write_json(pass_dir / VERDICT, {"ok": not problems, "pass": pass_id,
                                        "checked": checked, "problems": problems,
                                        "plan_sha256": digest})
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
    sys.exit(main())
