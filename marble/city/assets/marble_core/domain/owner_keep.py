"""Owner-keep markers: settings the owner has decided stay, whatever a pass thinks.

A unit section of `openclaw.quadlets` (or any other file) may carry a comment

    # owner-keep: <TOKEN> [<TOKEN> ...] reason="<why>" decided=YYYY-MM-DD

The line starts with `#`. Each TOKEN is a literal string, such as `CONTAINER_PRESERVE_CONFIG=true`, that
must stay in that unit section. A token counts as present when a line of the
section that is not a comment holds it as a whole word, so a token that is
commented out is gone. A token with spaces is written in double quotes.

The owner adds, edits and removes markers by hand on main. A Marble change does
none of that: problems() compares main's text with the change's text and
reports every marker the change drops or edits, every kept token it removes
and every marked section it deletes. deploy.py refuses such a change before it
pushes (failure reason owner_keep_refused), and checks/classify.py refuses a
plan that says it removes a kept token.

Pure: no I/O imports (test_hex_boundaries.py).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

PREFIX = "owner-keep:"
# A marker starts its line, as a Quadlet comment does: an indented or quoted
# `# owner-keep:` (the runbook's example, this docstring) is not one.
MARKER = re.compile(r"^#[ \t]*owner-keep:[ \t]*(.*?)[ \t]*\r?$", re.M)
REASON = re.compile(r'(?:^|\s)reason="([^"]*)"')
DECIDED = re.compile(r"(?:^|\s)decided=(\S+)")
WORD = re.compile(r'"([^"]*)"|(\S+)')
SECTION_BREAK = re.compile(r"^---[ \t]*\r?$", re.M)
FILENAME = re.compile(r"^# FileName=(\S+?)\r?$", re.M)
KIND = re.compile(r"^\[(\w+)\]", re.M)
# The sections that make a part a Quadlet unit, as deploy.QUADLET_UNITS.
KINDS = frozenset({"container", "volume", "network", "build", "image", "pod", "kube", "timer"})
REFUSED = "owner_keep_refused"
# Words a plan uses when it takes a setting out. Narrower than classify's
# REMOVE: "without" and "no longer" also describe keeping something.
REMOVING = re.compile(r"(?i)\b(remove[sd]?|removing|drop(?:s|ped|ping)?|delete[sd]?|deleting|"
                      r"take[sn]? out|taking out|unset(?:s|ting)?|comment(?:s|ed|ing)? out|"
                      r"strip(?:s|ped|ping)?)\b")
SENTENCE = re.compile(r"(?<=[.;!?])\s+|\n+")


@dataclass(frozen=True)
class Marker:
    """One `# owner-keep:` line: the tokens it keeps, why, and when."""

    tokens: tuple[str, ...]
    reason: str
    decided: str
    line: str  # the marker's text after the prefix, whitespace collapsed


def parse(body: str) -> Marker:
    """The marker for the text after `# owner-keep:`."""
    reason = REASON.search(body)
    decided = DECIDED.search(body)
    rest = DECIDED.sub(" ", REASON.sub(" ", body))
    words = (m.group(1) if m.group(1) is not None else m.group(2) for m in WORD.finditer(rest))
    tokens = tuple(w for w in words if w)
    return Marker(tokens=tokens, reason=reason.group(1).strip() if reason else "",
                  decided=decided.group(1) if decided else "", line=" ".join(body.split()))


def markers(text: str) -> list[Marker]:
    """Every owner-keep marker in a section's text, in order."""
    return [parse(body) for body in MARKER.findall(text or "")]


def sections(text: str, *, bundle: bool = True, name: str = "") -> dict[str, str]:
    """Section name -> its text.

    In the Quadlet bundle a section is a part between `---` lines, named by its
    `# FileName=` line and its first Quadlet section ([Container], [Build], ...), as the file
    podman quadlet install writes (`foundryvtt.container`), so a .container and a
    .build that share a FileName stay apart. A part with no FileName is named
    `name`. Any other file is one section named `name`.
    """
    if not bundle:
        return {name: text or ""}
    found: dict[str, str] = {}
    for part in SECTION_BREAK.split(text or ""):
        file_name = FILENAME.search(part)
        kind = next((k.lower() for k in KIND.findall(part) if k.lower() in KINDS), None)
        key = name
        if file_name:
            key = file_name.group(1) + (f".{kind}" if kind else "")
        found[key] = found[key] + "\n" + part if key in found else part
    return found


def _settings(text: str) -> list[str]:
    """The lines of a section that are not comments."""
    return [line for line in (text or "").splitlines()
            if line.strip() and not line.lstrip().startswith(("#", ";"))]


def holds(text: str, token: str) -> bool:
    """Whether a line of the section that is not a comment holds the token as a
    whole word: `X=true` is not held by `X=trueish` or `MY_X=true`."""
    if not token:
        return True
    left = r"(?<![\w])" if re.match(r"\w", token) else ""
    right = r"(?![\w])" if re.search(r"\w$", token) else ""
    pattern = re.compile(left + re.escape(token) + right)
    return any(pattern.search(line) for line in _settings(text))


def problems(old: str, new: str, *, file: str = "openclaw.quadlets",
             bundle: bool = True) -> list[dict]:
    """What a change from old to new does to the owner's kept settings, or [].

    old is main's text, new the change's ("" when the change deletes the file).
    One problem per marker the change drops or edits (`marker`), per kept token
    that was present and is gone (`token`), and per marked section that is
    gone (`section`). Each names the file, the section, the tokens, the reason
    and the date of the marker.
    """
    before = sections(old, bundle=bundle, name=file)
    after = sections(new, bundle=bundle, name=file)
    found: list[dict] = []
    for unit, text in before.items():
        kept = markers(text)
        if not kept:
            continue
        now = after.get(unit)
        for marker in kept:
            base = {"file": file, "unit": unit, "reason": marker.reason,
                    "decided": marker.decided, "marker": marker.line}
            if now is None:
                found.append(dict(base, what="section", tokens=list(marker.tokens)))
                continue
            if marker.line not in {m.line for m in markers(now)}:
                found.append(dict(base, what="marker", tokens=list(marker.tokens)))
            for token in marker.tokens:
                if holds(text, token) and not holds(now, token):
                    found.append(dict(base, what="token", tokens=[token]))
    return found


def kept(text: str, *, bundle: bool = True, name: str = "") -> list[tuple[str, str, Marker]]:
    """(section, token, marker) for every token a marker in the text keeps."""
    return [(unit, token, marker)
            for unit, part in sections(text, bundle=bundle, name=name).items()
            for marker in markers(part) for token in marker.tokens]


def plan_removals(plan: str, keeps: list[tuple[str, str, Marker]], *,
                  file: str = "openclaw.quadlets") -> list[dict]:
    """The kept tokens a plan's text says it removes, as problems().

    A plan cannot be diffed, so this reads its words: a sentence that names a
    kept token, or the key before its `=`, beside a word for taking a setting
    out (REMOVING). The deploy step's diff gate is the authority; this only
    stops the plan earlier, with the marker's reason.
    """
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for sentence in SENTENCE.split(plan or ""):
        if not REMOVING.search(sentence):
            continue
        for unit, token, marker in keeps:
            key = token.split("=", 1)[0] if "=" in token else token
            if (unit, token) in seen or not key or not holds(sentence, key):
                continue
            seen.add((unit, token))
            found.append({"file": file, "unit": unit, "reason": marker.reason,
                          "decided": marker.decided, "marker": marker.line,
                          "what": "plan", "tokens": [token]})
    return found


def describe(problem: dict) -> str:
    """One sentence for a person: what the change does to which kept setting."""
    tokens = ", ".join(f"`{t}`" for t in problem["tokens"]) or "nothing"
    where = (f"{problem['unit']} in {problem['file']}" if problem["unit"] != problem["file"]
             else problem["file"])
    why = f'reason="{problem["reason"]}"' if problem["reason"] else "no reason given"
    when = f", decided {problem['decided']}" if problem["decided"] else ""
    if problem["what"] == "section":
        did = f"removes the section {where}, whose owner-keep marker keeps {tokens}"
    elif problem["what"] == "plan":
        did = f"plans to remove {tokens} from {where}, which the owner keeps"
    elif problem["what"] == "marker":
        did = f"drops or edits the owner-keep marker for {tokens} in {where}"
    else:
        did = f"removes {tokens} from {where}, which the owner keeps"
    return f"it {did} ({why}{when})"


def report(found: list[dict]) -> dict:
    """The gate's verdict as JSON-safe data: refused with every problem, or allowed."""
    if not found:
        return {"state": "allowed", "reason": "", "problems": [],
                "message": "Owner-keep: no kept setting is touched."}
    lines = [describe(p) for p in found]
    return {"state": "refused", "reason": REFUSED, "problems": found,
            "message": ("Owner-keep gate refused the change: " + "; ".join(lines)
                        + ". The owner keeps these by hand on main; Marble may not remove them.")}
