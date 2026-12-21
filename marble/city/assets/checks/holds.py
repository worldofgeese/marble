#!/usr/bin/env python3
"""Holds: the one pin that carries its own reason and its own lift (ticket
home-manager-832c.6.3, spec section D of the 2026-11-30 plan, AGENTS.md).

An image either floats or is held. A hold is a comment on the line above the
`Image=` it holds, so it survives `city-apply` and `podman quadlet install`:

    # marble-hold: <unit> <N <issue URL> reason="<why>" lift=issue created=2026-11-30 bead=home-manager-832c.6.3
    Image=docker.io/tomsquest/radicale:3.9.2

`<N` is the release the unit is kept below (the same field the Containerfile
form has always carried), `reason` is why it is held, and `lift` says what ends
the hold:

- `lift=issue` (the default, and the whole of the old form): the issue at the
  URL closes;
- `lift=release:X.Y.Z`: a release of the same image at X.Y.Z or newer exists.

`created` and `bead` are the record: when the hold was taken, and the ticket that
owns it. A hold that cannot be evaluated is `unknown`, never met: an API that is
down, a token that is missing or a tag list that failed never lifts a hold.

The Containerfile form that `assets/steps/factory-build.py` parses is unchanged
and still valid, because this module reads it with the same prefix:

    # marble-hold: opencode <2 https://github.com/gastownhall/gascity/issues/8161

It has no fields, so `parse_line` reports it as not structured and freshness
evaluates it as `lift=issue`. A plan may quote that line to lift it; a plan may
not write a new hold without the fields (assets/checks/classify.py enforces it).
"""
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:  # assets/marble_core
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FORGEJO_WEB = "https://paphos.hound-celsius.ts.net"
FORGEJO_API = FORGEJO_WEB + "/api/v1"
FORGEJO_TOKEN = "/run/secrets/marble_forgejo_token"
GITHUB_API = "https://api.github.com"
GITHUB_TOKEN = "/run/secrets/factory_github_token"

BUNDLE = "openclaw.quadlets"
FACTORY = "marble/Containerfile"
QUADLET_SUFFIXES = ("container", "build", "network", "volume", "pod", "kube")
SYSTEMD_SUFFIXES = ("service", "timer", "socket", "path")
SYSTEMD_DIR = "systemd/user"

MARK = "# marble-hold:"
LINE = re.compile(r"^[ \t]*#[ \t]*marble-hold:[ \t]*(?P<rest>\S.*?)[ \t]*$", re.M)
HEAD = re.compile(r"^(?P<unit>\S+)[ \t]+<(?P<cap>\d+)\b[ \t]*(?P<url>https?://\S+)?")
FIELD = re.compile(r"(?P<key>[a-z][a-z0-9_-]*)=(?:\"(?P<quoted>[^\"]*)\"|(?P<bare>\S+))")
IMAGE_LINE = re.compile(r"^[ \t]*(?:Image|ImageTag)=", re.M)
PART_SEP = re.compile(r"^---[ \t]*$", re.M)
FORGEJO_ISSUE = re.compile(re.escape(FORGEJO_WEB)
                           + r"/(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/(?:issues|pulls)/(?P<n>\d+)")
GITHUB_ISSUE = re.compile(r"^https?://(?:www\.)?github\.com/(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)"
                          r"/(?:issues|pull)/(?P<n>\d+)")
FORM = ('`# marble-hold: <unit> <N <issue URL> reason="..." lift=issue|release:X.Y.Z '
        'created=YYYY-MM-DD bead=<id>`')


def numbers(text):
    return tuple(int(n) for n in re.findall(r"\d+", str(text or "")))


def image_base(image):
    """An image reference without its tag or digest."""
    return str(image or "").split("@")[0].rsplit(":", 1)[0]


def clip_line(text, limit=90):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit].rpartition(" ")[0] + " ..."


def parse_line(line, file=None, number=None):
    """One `# marble-hold:` line as a hold, or None when the line is not one.

    The hold is a dict: `unit`, `cap` (int), `url`, `reason`, `lift` (as written),
    `lift_kind` (`issue` or `release`), `release` (the version of a release lift),
    `created`, `bead`, `structured` (every field present and valid), `ok` (the line
    parses at all), `error` (why it does not) and `text`.
    """
    m = LINE.search(str(line or ""))
    if not m:
        return None
    hold = {"text": m.group(0).strip(), "file": file, "number": number, "unit": None,
            "cap": None, "url": None, "reason": "", "lift": "", "lift_kind": "issue",
            "release": "", "created": "", "bead": "", "structured": False, "ok": False,
            "error": ""}
    head = HEAD.match(m.group("rest"))
    if not head:
        hold["error"] = "it does not start with a unit and `<N`: a hold is " + FORM
        return hold
    hold["ok"] = True
    hold["unit"] = head.group("unit")
    hold["cap"] = int(head.group("cap"))
    hold["url"] = (head.group("url") or "").rstrip(".,;:)")
    fields = {f.group("key"): (f.group("quoted") if f.group("quoted") is not None
                               else f.group("bare"))
              for f in FIELD.finditer(m.group("rest")[head.end():])}
    hold["reason"] = (fields.get("reason") or "").strip()
    hold["lift"] = (fields.get("lift") or "").strip()
    hold["created"] = (fields.get("created") or "").strip()
    hold["bead"] = (fields.get("bead") or "").strip()
    if hold["lift"].startswith("release:"):
        hold["lift_kind"] = "release"
        hold["release"] = hold["lift"].split(":", 1)[1].strip()
    hold["structured"] = not problems(hold)
    return hold


def problems(hold, allow_legacy=False):
    """What a hold line lacks, in the words the classify feedback uses.

    `allow_legacy` is for the Containerfile form that predates the fields: it
    carries the unit, the release it is held below and the issue URL, and nothing
    else, and factory-build.py has parsed it since before holds existed.
    """
    missing = []
    if not hold.get("unit"):
        missing.append("the unit it holds")
    if not hold.get("cap") and hold.get("cap") != 0:
        missing.append("the release it is held below (`<N`)")
    if not hold.get("url"):
        missing.append("an issue URL")
    if allow_legacy:
        return missing
    if not hold.get("reason"):
        missing.append('its reason (`reason="..."`)')
    if not hold.get("lift"):
        missing.append("its lift condition (`lift=issue` or `lift=release:X.Y.Z`)")
    elif hold.get("lift_kind") == "release" and not numbers(hold.get("release")):
        missing.append("a version in `lift=release:X.Y.Z`")
    elif hold.get("lift") != "issue" and hold.get("lift_kind") != "release":
        missing.append("`lift=issue` or `lift=release:X.Y.Z`")
    try:
        date.fromisoformat(hold.get("created") or "")
    except ValueError:
        missing.append("its date (`created=YYYY-MM-DD`)")
    if not re.fullmatch(r"[\w][\w.-]{2,}", hold.get("bead") or ""):
        missing.append("the bead that owns it (`bead=<id>`)")
    return missing


def lift_text(hold):
    """The condition in words, for the Report and the step summary."""
    if hold.get("lift_kind") == "release":
        return f"{hold.get('release')} is released"
    if hold.get("url"):
        return f"{hold['url']} closes"
    return "its condition is met"


def render(hold):
    """One Report line: what is held, why, and what would lift it."""
    head = (f"{hold.get('unit') or 'unknown'} held below {hold['cap']}" if hold.get("cap")
            else f"{hold.get('unit') or 'unknown'} held")
    state = {"met": "lift condition met", "open": "still held",
             "unknown": "condition unknown"}.get(hold.get("condition") or "", "condition unknown")
    return (f"{head}: {hold.get('reason') or 'no reason recorded'} "
            f"Lifts when {lift_text(hold)} ({state}).")


def summary(holds):
    """The Report's count line."""
    met = sum(1 for h in holds if h.get("condition") == "met")
    return f"Holds: {len(holds)}, {met} with a met lift condition."


def released(version, tags):
    """Whether a tag at `version` or newer is in the list.

    A tag must carry at least as many numbers as the version, so a `16-alpine`
    style tag never counts as 2.0.0: only a real release lifts a hold.
    """
    want = numbers(version)
    if not want:
        return False
    for tag in tags or []:
        got = numbers(tag)
        if len(got) >= len(want) and got[:len(want)] >= want:
            return True
    return False


def evaluate(hold, issues=None, tags=None):
    """`met`, `open` or `unknown` for one hold. A failure is never `met`."""
    if hold.get("lift_kind") == "release":
        listed = (tags or {}).get(hold.get("repo") or "")
        if listed is None:
            return "unknown"
        return "met" if released(hold.get("release"), listed) else "open"
    state = (issues or {}).get(hold.get("url") or "")
    return {"closed": "met", "open": "open"}.get(state or "", "unknown")


def evaluate_all(holds, issues=None, tags=None):
    """Set each hold's `condition` in place and return the list."""
    for hold in holds:
        hold["condition"] = evaluate(hold, issues=issues, tags=tags)
    return holds


def repos_needed(holds):
    """The image repositories a release lift needs tags for."""
    return sorted({h["repo"] for h in holds
                   if h.get("lift_kind") == "release" and h.get("repo")})


def issue_api(url):
    """(api url, token file) for an issue URL, or None when it is neither forge."""
    url = str(url or "")
    m = FORGEJO_ISSUE.match(url)
    if m:
        return (f"{FORGEJO_API}/repos/{m.group('owner')}/{m.group('repo')}/issues/{m.group('n')}",
                FORGEJO_TOKEN)
    m = GITHUB_ISSUE.match(url)
    if m:
        return (f"{GITHUB_API}/repos/{m.group('owner')}/{m.group('repo')}/issues/{m.group('n')}",
                GITHUB_TOKEN)
    return None


def get_json(url, token_file):
    """One read-only GET, authorised by a token file. Never logs the token."""
    with open(token_file) as f:
        token = f.read().strip()
    req = urllib.request.Request(url, headers={
        "Authorization": f"token {token}", "Accept": "application/json",
        "User-Agent": "marble"})
    with urllib.request.urlopen(req, timeout=30) as res:
        raw = res.read()
    return json.loads(raw) if raw else None


def issue_state(url, get=None):
    """`closed`, `open` or `unknown`. A missing token, a dead API or a rate limit
    is `unknown`, so a failed lookup never lifts a hold."""
    target = issue_api(url)
    if not target:
        return "unknown"
    try:
        data = (get or get_json)(*target)
    except urllib.error.HTTPError as e:
        e.close()
        return "unknown"
    except (urllib.error.URLError, OSError, ValueError):
        return "unknown"
    state = str((data or {}).get("state") or "").lower()
    return state if state in ("closed", "open") else "unknown"


def lookup_issues(holds, get=None):
    """url -> state, one call per distinct issue URL."""
    states = {}
    for url in sorted({h.get("url") for h in holds if h.get("lift_kind") != "release" and h.get("url")}):
        states[url] = issue_state(url, get=get)
    return states


def _holds_in(text, file, kind):
    """Every hold line in one file's text, with whether an Image= follows it.

    The line names the unit it holds; the file only says where the line is. The
    bundle's `# FileName=` part is not consulted for the name, so a line copied
    into the wrong part still reports the unit it claims to hold, and
    `read`'s caller can see the file it was found in.
    """
    found = []
    for m in LINE.finditer(text):
        hold = parse_line(m.group(0), file=file, number=text.count("\n", 0, m.start()) + 1)
        if hold is None:
            continue
        hold["kind"] = kind
        hold["placed"] = bool(IMAGE_LINE.search(text, m.end()))
        found.append(hold)
    return found


def _known_units(units):
    """unit name -> image, from units.json or from an already-loaded map."""
    if isinstance(units, dict):
        return {name: (facts or {}).get("image") for name, facts in units.items()}
    return {}


class MissingContainerfile(RuntimeError):
    """Marble's Containerfile is not where it must be: its holds cannot be read,
    and a hold that is not read is a pin nobody watches."""


def _factory_root(repo):
    """The checkout that holds marble/Containerfile: Marble's own clone
    (MARBLE_SRC_REPO) once it is not the state clone (ADR-0015 step 6), and
    `repo` until then, when one repository holds both."""
    from marble_core.adapters import state_repo
    if state_repo.lanes_split():
        return Path(state_repo.MARBLE_SRC)
    return Path(repo)


def read(units, repo, factory=True, factory_root=None):
    """Every hold in the checkout, mapped to the unit (or tool) it holds.

    `units` is the pass's units.json (a dict, or its path) so a hold names a unit
    that exists; `repo` is the checkout to read. The Quadlet bundle, standalone
    Quadlet files, the systemd user units and, with `factory`, the Containerfile
    are all read. Each hold gains `kind` (`unit` or `factory`), `file` (a path
    from the repo root), `placed` (an Image= or ImageTag= line follows it),
    `known` (the unit is in the map) and, when the map knows it, `image` and
    `repo` for a release lift.

    The Containerfile is read from `factory_root`, by default Marble's own
    clone (_factory_root(repo)). A missing one raises MissingContainerfile.
    """
    if isinstance(units, (str, Path)):
        try:
            units = json.loads(Path(units).read_text())
        except (OSError, ValueError):
            units = {}
    known = _known_units(units)
    root = Path(repo)
    found = []

    def add(part, file, kind="unit"):
        for hold in _holds_in(part, file, kind):
            if kind == "unit":
                image = known.get(hold.get("unit") or "")
                hold["known"] = bool(hold.get("unit")) and hold.get("unit") in known
                if image:
                    hold["image"] = image
                    hold["repo"] = image_base(image)
            else:
                hold["known"] = True
            found.append(hold)

    bundle = root / BUNDLE
    try:
        text = bundle.read_text(errors="replace")
    except OSError:
        text = ""
    for part in PART_SEP.split(text):
        add(part, BUNDLE)
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if not path.is_file() or path.suffix.lstrip(".") not in QUADLET_SUFFIXES:
                continue
            if path.name == BUNDLE:
                continue
            add(path.read_text(errors="replace"), path.name)
        unit_dir = root / SYSTEMD_DIR
        if unit_dir.is_dir():
            for path in sorted(unit_dir.iterdir()):
                if path.is_file() and path.suffix.lstrip(".") in SYSTEMD_SUFFIXES:
                    add(path.read_text(errors="replace"), f"{SYSTEMD_DIR}/{path.name}")
    if factory:
        source = Path(factory_root) if factory_root is not None else _factory_root(root)
        try:
            text = (source / FACTORY).read_text(errors="replace")
        except OSError as e:
            raise MissingContainerfile(
                f"cannot read the factory's holds: {source / FACTORY}: {e.strerror or e}") from e
        add(text, FACTORY, kind="factory")
    return found


def known_lines(repo):
    """The hold lines the checkout already carries, stripped, for a lift's quote."""
    lines = set()
    for hold in read({}, repo):
        lines.add(hold["text"])
    return lines
