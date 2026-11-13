#!/usr/bin/env python3
"""Survey step of a maintenance pass (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #30).

Over SSH, capture the logs of every container on loving-kypris into the pass
directory, count the error, warning, fatal, failure and deprecation lines,
and group them into patterns. A pattern is such a line with its variable
parts stripped: numbers, UUIDs, timestamps, hashes, long tokens, the
factory's bead ids, e-mail addresses, URLs, paths, quoted strings and the
values of key=value fields, the value of a `--tag` option (Zerobyte's random job
tags), and the `<level> [agent] <time>` prefix of the copy that Zerobyte's
agent logs of a line. A counter that reads zero (`errors=0`, `0 failures`), a
file name (`error.html`) and the value of a command-line option
(`-o LogLevel=ERROR`, `--log-level=error`) are not problem lines; a
key=value field that is not an option (`level=warning`) still counts.

Each new pattern gets one Forgejo issue labelled log-pattern, which holds
the pattern but never a raw log line; a pattern that already has an issue,
open or closed, gets none. Captures older than the newest ten are deleted;
every pass keeps its pattern list (survey/patterns.json).
"""
import collections
import hashlib
import io
import json
import re
import shutil
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (DRY_RUN, FORGEJO_WEB, PASS, PASS_DIR, REPO, HTTPError, URLError,  # noqa: E402
                     done, forgejo, forgejo_all, host)

LABEL = "log-pattern"
KEEP_CAPTURES = 10
# Part of every pattern id. A change to the matching or stripping below gives
# the patterns it affects new ids (and new issues); bumping VERSION would re-key
# every pattern and duplicate every issue.
VERSION = "v1"
MARKER = re.compile(r"<!-- marble-pattern: (v\d+:[0-9a-f]{16}) -->")

CAPTURE = r"""
set -eu
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
podman ps -a --format json </dev/null > "$d/containers.json"
podman ps -a --format '{{.Names}}' </dev/null | while IFS= read -r n; do
  podman logs "$n" </dev/null > "$d/$n.log" 2>&1 || echo "podman logs failed: $n" >&2
done
tar -C "$d" -cf - .
"""

KEYWORDS = {"err", "error", "errors", "errored", "warn", "warning", "warnings", "fatal",
            "fail", "failed", "failing", "failure", "failures",
            "deprecate", "deprecated", "deprecates", "deprecation", "deprecations"}
TOKEN = re.compile(r"[A-Za-z0-9_]+")
SUBWORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
ZERO_AFTER = re.compile(r"\s*[=:]\s*0(?![0-9.])")
FILE_AFTER = re.compile(r"\.(?:html?|log|js|ts|py|json|txt|md|css|ya?ml|toml)\b")
ZERO_BEFORE = re.compile(r"(?:^|\s)(?:0|no|zero)\s+$", re.I)
# The word is the value of a command-line option: `-o LogLevel=ERROR`, `--log-level=error`,
# also inside another option's value (`-o sftp.args=-o LogLevel=ERROR`).
OPTION_BEFORE = re.compile(r"(?<![^\s='\"])(?:-{1,2}[\w.-]+=|-\w\s+[\w.-]+=)$")

MONTH = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
         r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b")
DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\b"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
STRIP = [(re.compile(p), r) for p, r in [
    (r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<uuid>"),
    (r"\bma-(?:wisp-)?[0-9a-z]{2,8}(?:\.\d+)*\b", "<bead>"),  # the factory's own bead ids
    (r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?", "<ts>"),
    (rf"\b\d{{1,2}}/{MONTH}/\d{{4}}(?::\d{{2}}:\d{{2}}:\d{{2}})?(?: [+-]\d{{4}})?", "<ts>"),
    (rf"\b{DAY},? \d{{1,2}} {MONTH} \d{{4}}\b", "<ts>"),
    (rf"\b{MONTH} +\d{{1,2}}(?:,? \d{{4}})?\b", "<ts>"),
    (r"\b\d{4}[/-]\d{2}[/-]\d{2}\b", "<ts>"),
    (r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b", "<ts>"),
    (r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "<email>"),
    (r"\"(?:[^\"\\\n]|\\.)*\"|(?<!\w)'(?:[^'\\\n]|\\.)*'(?!\w)|`[^`\n]*`", "<q>"),
    (r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+", "<url>"),
    (r"(?<![\w.<>/-])[\w.~-]*(?:/[\w.%@+~-]+)+/?", "<path>"),
    (r"(?<=[\w.-]=)[^\s,;)\]}<]+", "<v>"),
    (r"(?<=--tag )[^\s,;)\]}<]+", "<v>"),  # restic's --tag: a random id per Zerobyte job
    (r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}", "<token>"),
    (r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{7,}\b", "<hex>"),
    (r"\d+", "<n>"),
    (r"\s+", " "),
    (r"^<ts> \w+ \[agent\] (?=<ts> )", ""),  # Zerobyte's agent copy of a server line
]]


def is_problem(line):
    line = ANSI.sub("", line)  # a coloured level word (`\x1b[31merror`) counts too
    for m in TOKEN.finditer(line):
        words = {w.lower() for part in m.group().split("_") for w in SUBWORD.findall(part)}
        if not KEYWORDS & words:
            continue
        if (ZERO_AFTER.match(line, m.end()) or FILE_AFTER.match(line, m.end())
                or ZERO_BEFORE.search(line, 0, m.start())
                or OPTION_BEFORE.search(line, 0, m.start())):
            continue
        return True
    return False


def pattern_of(line):
    text = ANSI.sub("", line)
    for regex, placeholder in STRIP:
        text = regex.sub(placeholder, text)
    return text.strip()[:300]


def pattern_id(container, pattern):
    digest = hashlib.sha256(f"{VERSION}\0{container}\0{pattern}".encode()).hexdigest()
    return f"{VERSION}:{digest[:16]}"


def capture(logs_dir):
    proc = host(CAPTURE, timeout=200)
    if proc.returncode != 0:
        raise RuntimeError(f"log capture over SSH failed (exit {proc.returncode}): "
                           f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    logs_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(logs_dir, filter="data")
    warnings = proc.stderr.decode(errors="replace").strip().splitlines()
    containers = json.loads((logs_dir / "containers.json").read_text())
    return containers, [w for w in warnings if w.startswith("podman logs failed")]


def survey(logs_dir, containers):
    patterns = {}
    lines = collections.Counter()
    for c in containers:
        name = c["Names"][0]
        path = logs_dir / f"{name}.log"
        if not path.exists():
            continue
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if not is_problem(line):
                    continue
                lines[name] += 1
                pattern = pattern_of(line)
                pid = pattern_id(name, pattern)
                entry = patterns.setdefault(pid, {"id": pid, "container": name,
                                                  "pattern": pattern, "lines": 0})
                entry["lines"] += 1
    return sorted(patterns.values(), key=lambda p: (p["container"], -p["lines"])), lines


def prune(passes_dir):
    captures = sorted((p for p in passes_dir.glob("*/survey/logs") if p.is_dir()),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    for old in captures[KEEP_CAPTURES:]:
        shutil.rmtree(old, ignore_errors=True)


def fence(text):
    run = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, run + 1)


def issue_for(p):
    short = p["pattern"] if len(p["pattern"]) <= 80 else p["pattern"][:79] + "…"
    f = fence(p["pattern"])
    body = (
        f"Marble's survey found a new log pattern in `{p['container']}` during maintenance "
        f"pass `{PASS}`. The capture has {p['lines']} line{'' if p['lines'] == 1 else 's'} "
        "with this pattern.\n\n"
        "A log pattern is a log line without its variable parts. The survey removes numbers, "
        "UUIDs, timestamps, hashes, long tokens, bead ids, e-mail addresses, URLs, paths, "
        "quoted strings, and the values of key=value pairs:\n\n"
        f"{f}text\n{p['pattern']}\n{f}\n\n"
        f"<!-- marble-pattern: {p['id']} -->\n")
    return {"title": f"Log pattern in {p['container']}: {short}", "body": body}


def main():
    logs_dir = PASS_DIR / "survey" / "logs"
    try:
        containers, warnings = capture(logs_dir)
    except Exception as e:
        done("fail", f"Survey failed: {e}")
    patterns, lines = survey(logs_dir, containers)
    prune(PASS_DIR.parent)

    try:
        labels = forgejo_all(f"/repos/{REPO}/labels")
        label = next((l["id"] for l in labels if l["name"] == LABEL), None)
        if label is None:
            raise RuntimeError(f"the label {LABEL} is missing in {REPO}")
        known = {}
        for issue in forgejo_all(f"/repos/{REPO}/issues?state=all&type=issues&labels={LABEL}"):
            for pid in MARKER.findall(issue.get("body") or ""):
                known.setdefault(pid, issue["number"])
    except (HTTPError, URLError, RuntimeError, OSError) as e:
        write(patterns)
        done("fail", f"Survey captured {len(containers)} containers but cannot read "
                     f"the log-pattern issues: {e}")

    opened, failed = [], None
    for p in patterns:
        if p["id"] in known:
            p["issue"] = known[p["id"]]
            continue
        if DRY_RUN:
            p["issue"] = "dry-run"
            opened.append("dry-run")
            continue
        try:
            issue = forgejo("POST", f"/repos/{REPO}/issues", {**issue_for(p), "labels": [label]})
        except (HTTPError, URLError, OSError) as e:
            failed = e
            break
        p["issue"] = issue["number"]
        known[p["id"]] = issue["number"]
        opened.append(issue["number"])
    write(patterns)
    (PASS_DIR / "survey" / "opened.json").write_text(
        json.dumps([n for n in opened if isinstance(n, int)]) + "\n")

    size = sum(f.stat().st_size for f in logs_dir.glob("*.log"))
    summary = [
        f"Captured the logs of {len(containers)} containers ({size / 1e6:.1f} MB) "
        f"in {PASS_DIR}/survey.",
        f"{sum(lines.values())} problem lines in {len(lines)} containers, "
        f"{len(patterns)} patterns, {len(opened)} of them new.",
    ]
    if opened:
        summary.append("Opened: " + ", ".join(
            f"{FORGEJO_WEB}/{REPO}/issues/{n}" if isinstance(n, int) else n for n in opened))
    summary += [f"Warning: {w}" for w in warnings]
    metadata = {"marble.containers": len(containers), "marble.problem_lines": sum(lines.values()),
                "marble.patterns": len(patterns), "marble.new_patterns": len(opened)}
    if failed is not None:
        summary.append(f"Stopped opening issues after {len(opened)}: {failed}")
        done("fail", "\n".join(summary), metadata)
    done("pass", "\n".join(summary), metadata)


def write(patterns):
    out = PASS_DIR / "survey" / "patterns.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(patterns, indent=1) + "\n")


if __name__ == "__main__":
    main()
