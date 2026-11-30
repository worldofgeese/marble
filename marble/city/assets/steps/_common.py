"""Helpers for the pass step scripts in assets/steps/ (Forgejo issue #30).

A step script prints one JSON result for assets/run-step.py through done().
The leading underscore keeps this module from being run as a step.
"""
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

PASS = os.environ.get("MARBLE_PASS") or "manual"
PASS_DIR = Path(os.environ.get("MARBLE_PASS_DIR") or f"/srv/marble/passes/{PASS}")
# MARBLE_DRY_RUN=1 runs a step without writing to Forgejo, for tests by hand.
DRY_RUN = os.environ.get("MARBLE_DRY_RUN") == "1"
FORGEJO_API = "https://paphos.hound-celsius.ts.net/api/v1"
FORGEJO_WEB = "https://paphos.hound-celsius.ts.net"
REPO = "kypris/openclaw-config"
FORGEJO_TOKEN = "/run/secrets/factory_forgejo_token"
GITHUB_API = "https://api.github.com"
GITHUB_TOKEN = "/run/secrets/factory_github_token"


def done(outcome, summary, metadata=None, root_metadata=None):
    print(json.dumps({"outcome": outcome, "summary": summary,
                      "metadata": metadata or {}, "root_metadata": root_metadata or {}}))
    sys.exit(0)


def claims(status_lines, ahead=()):
    """The files another agent is working on: every uncommitted path and every
    path in its unpushed commits. An ignored path is build output, not a claim,
    so git's `!!` entries and any path under them are dropped: pass ma-mhcc
    left `marble/city/assets/steps/__pycache__/survey.cpython-314.pyc` alone as
    a claim of an agent nobody ran (Forgejo #249)."""
    ignored = {line[3:].rstrip("/") for line in status_lines if line.startswith("!! ")}
    files = set(ahead)
    for line in status_lines:
        if line.startswith("!! ") or len(line) < 4:
            continue
        path = line[3:].split(" -> ")[-1].strip('"')
        if path and not any(path == d or path.startswith(d + "/") for d in ignored):
            files.add(path)
    return sorted(files)


def clip(text, limit, tail=False):
    """text on one line, cut at a word boundary to at most limit characters. The cut
    side gets "...": the start with tail=True (the end of an error is its news)."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    if tail:
        return "... " + text[len(text) - limit:].partition(" ")[2]
    return text[:limit].rpartition(" ")[0] + " ..."


def sentences(items):
    """Items as sentences, for a text a person reads (no semicolon lists)."""
    return " ".join(i if i.endswith(".") else i + "." for i in (str(i).strip() for i in items) if i)


def host(script, timeout=180):
    """Run a bash script on loving-kypris as worldofgeese (marble/ssh_config,
    Host host); its forced command records it in the host journal. Returns
    the completed process with bytes output."""
    return subprocess.run(["ssh", "host", script], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=timeout)


def _request(url, token_file, method="GET", body=None, accept="application/json"):
    with open(token_file) as f:
        token = f.read().strip()
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"token {token}",
        "Accept": accept,
        "User-Agent": "marble",
        **({} if body is None else {"Content-Type": "application/json"}),
    })
    with urllib.request.urlopen(req, timeout=30) as res:
        raw = res.read()
        return json.loads(raw) if raw else None, res.headers


def forgejo(method, path, body=None):
    return _request(FORGEJO_API + path, FORGEJO_TOKEN, method, body)[0]


def forgejo_all(path):
    """Every item of a paged Forgejo list."""
    items, page = [], 1
    sep = "&" if "?" in path else "?"
    while True:
        batch = forgejo("GET", f"{path}{sep}limit=50&page={page}") or []
        items += batch
        if len(batch) < 50:
            return items
        page += 1


def github(path):
    return _request(GITHUB_API + path, GITHUB_TOKEN, accept="application/vnd.github+json")[0]


HTTPError = urllib.error.HTTPError
URLError = urllib.error.URLError
