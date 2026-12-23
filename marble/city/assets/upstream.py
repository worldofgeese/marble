#!/usr/bin/env python3
"""File issues upstream as worldofgeese (ticket #1112, spec #1104 section 2, #1102).

Marble files an issue against any upstream it runs into, such as Decapod
(DecapodLabs/decapod) or Gas City (gastownhall/gascity), without asking first.
This script is the only way to do that. It runs each safeguard in order:

1. Search first: `search` lists the repo's matching issues, open and closed,
   and records the search. `file` and `comment` refuse unless that repo was
   searched in the last hour. `comment` takes only an issue from that search.
   When an issue matches, comment there instead of filing a new one.
2. A minimal example that reproduces the problem with synthetic data
   (--example), posted under its own heading.
   And --source: a link into the repo itself (its code, a commit, a release,
   an issue or a discussion) that shows the fault is that project's. A fault
   in Marble's own scripts or the homelab's config is never upstream: it needs
   a marble-self bead. (On 2026-12-21 Marble filed our own backup check's
   failure against DecapodLabs/decapod#2611, with a made-up example.)
3. The secret scan on everything posted. These refuse it: a plaintext secret,
   any value from /run/secrets, the homelab's hostnames and private addresses,
   private paths and e-mail addresses.
4. A Telegram note to Tao with the link.

    upstream.py search  --repo OWNER/NAME --query "<words>"
    upstream.py file    --repo OWNER/NAME --title "<title>" --body FILE --example FILE --source URL [--dry-run]
    upstream.py comment --repo OWNER/NAME --issue N --body FILE --example FILE --source URL [--dry-run]

The token is factory_github_token: Tao's account worldofgeese, scope
public_repo. It is mounted only into the marble container (openclaw.quadlets),
and the gh wrapper reads it at call time, so it is in no process's environment.
Every search, filing, comment and refusal is kept in state/upstream.jsonl.
"""
import argparse
import ipaddress
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from checks.classify import secret_findings  # noqa: E402
from exitcodes import EX_CONFIG, EX_OK, EX_REFUSED, EX_TEMPFAIL  # noqa: E402
from workflows import CITY, run  # noqa: E402

STATE_DIR = CITY.parent / "state"
LEDGER = STATE_DIR / "upstream.jsonl"
SECRETS = Path("/run/secrets")
FLEET_MAP = CITY.parent / "fleet-map.json"
SEARCH_WINDOW = timedelta(hours=1)
SEARCH_LIMIT = 10
GH_TIMEOUT = 60
BODY_MAX = 60000  # GitHub takes 65536 characters
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
# The kinds of page in a repo that can show a fault is that project's.
SOURCE_KINDS = ("blob", "tree", "commit", "releases", "issues", "pull", "discussions", "compare")
# Names of the homelab that never go upstream. Peers and the fleet map add theirs.
HOMELAB = ("loving-kypris", "kypris", "paphos", "mahakala", "mother", "oracle", "docktail-host",
           "tincan-relay", "hound-celsius", "openclaw-config", "pixel-fold", "desktop-6071t21")
PRIVATE_PATH = re.compile(r"(?<![\w.])(?:/srv/marble|/var/home/|/home/(?!user\b|runner\b|you\b)[a-z_][\w-]*"
                          r"|/Users/(?!user\b|you\b)\w+|/run/secrets|/etc/marble|~/\.config/tincan)")
EMAIL = re.compile(r"\b[\w.+-]+@([\w-]+(?:\.[\w-]+)+)\b")
SAFE_EMAIL = re.compile(r"(?i)(?:^|\.)(?:example\.(?:com|org|net)|users\.noreply\.github\.com)$")
TAILNET = re.compile(r"(?i)\b[\w-]+\.ts\.net\b")
IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")
TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{40,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
                   r"|xox[abprs]-[\w-]{10,}|\d{8,10}:AA[\w-]{30,}|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]+)")
DOCUMENTATION = ("192.0.2.", "198.51.100.", "203.0.113.", "0.")  # RFC 5737 stand-ins, and 0.0.0.0
FOOTER = ("\n\n---\n_Filed by Marble, the AI agent that maintains @worldofgeese's homelab, on his behalf. "
          "He reads every reply._\n")


def stamp(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(entry, now):
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as f:
        f.write(json.dumps({"at": stamp(now), **entry}, sort_keys=True) + "\n")


def ledger():
    try:
        lines = LEDGER.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def last_search(repo, now):
    """The newest search of this repo in the window, or None."""
    for entry in reversed(ledger()):
        if entry.get("action") == "searched" and entry.get("repo", "").lower() == repo.lower():
            at = datetime.fromisoformat(entry["at"].replace("Z", "+00:00"))
            return entry if now - at <= SEARCH_WINDOW else None
    return None


# --- the secret scan --------------------------------------------------------

def homelab_names():
    names = set(HOMELAB)
    for path, key in ((STATE_DIR / "dominion-peers.json", "peers"), (FLEET_MAP, "hosts")):
        try:
            data = json.loads(path.read_text()).get(key) or []
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(data, dict):  # the fleet map keys its hosts by name
            data = [{"host": name} for name in data]
        names.update(p.get("host") for p in data if isinstance(p, dict))
    return sorted(n.lower() for n in names if isinstance(n, str) and len(n) >= 4)


def secret_values():
    """(name, value) for each mounted secret. Values are only compared, never shown."""
    found = []
    try:
        files = sorted(p for p in SECRETS.iterdir() if p.is_file())
    except OSError:
        return found
    for path in files:
        try:
            value = path.read_text().strip()
        except (OSError, UnicodeDecodeError):
            continue
        if len(value) >= 8:
            found.append((path.name, value))
            found.extend((path.name, line.strip()) for line in value.splitlines() if len(line.strip()) >= 12)
    return found


def private_address(text):
    if not re.fullmatch(r"(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}", text):
        return False
    ip = ipaddress.ip_address(text)
    return ip in ipaddress.ip_network("100.64.0.0/10") or (ip.is_private and not ip.is_loopback
                                                          and not str(ip).startswith(DOCUMENTATION))


def scan(text):
    """What in this text must not go upstream. Never returns a secret's value."""
    found = list(secret_findings(text))
    for name, value in secret_values():
        if value in text:
            found.append(f"a value from /run/secrets/{name} appears")
    if TOKEN.search(text):
        found.append("something shaped like an API token appears")
    lower = text.lower()
    for name in homelab_names():
        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", lower):
            found.append(f"the homelab name `{name}` appears (write `host-a` or `a NAS` instead)")
    if TAILNET.search(text):
        found.append("a tailnet name (*.ts.net) appears")
    for m in IPV4.finditer(text):
        if private_address(m.group(1)):
            found.append(f"a private address `{m.group(1)}` appears (use 192.0.2.x)")
    for m in PRIVATE_PATH.finditer(text):
        found.append(f"a private path `{m.group(0)}` appears (use /path/to/...)")
    for m in EMAIL.finditer(text):
        if not SAFE_EMAIL.search(m.group(1)):
            found.append("an e-mail address appears (use user@example.com)")
    return sorted(set(found))


# --- the gates ---------------------------------------------------------------

def source_reason(repo, source):
    """Why --source does not show the fault is this repo's, or None."""
    prefix = f"https://github.com/{repo}/".lower()
    url = (source or "").strip()
    rest = url[len(prefix):] if url.lower().startswith(prefix) else None
    if not rest or rest.split("/", 1)[0].split("#", 1)[0] not in SOURCE_KINDS or re.search(r"\s", url):
        return (f"--source must link into {repo} itself ({prefix}<{'|'.join(SOURCE_KINDS)}>/...): the code, "
                "commit, release, issue or discussion that shows the fault is that project's. A fault in "
                "Marble's own scripts or the homelab's config is not upstream: file a marble-self bead")
    return None


def compose(body, example, source=""):
    example = example.strip()
    if not example.startswith("```"):
        longest = max((len(r) for r in re.findall(r"`+", example)), default=0)
        fence = "`" * max(3, longest + 1)
        example = f"{fence}text\n{example}\n{fence}"
    where = f"\n\nWhere it comes from: {source.strip()}" if source.strip() else ""
    return f"{body.strip()}{where}\n\n## Minimal example\n\n{example}{FOOTER}"


def refuse(repo, action, reasons, now, **extra):
    record({"action": "refused", "repo": repo, "wanted": action, "reasons": reasons, **extra}, now)
    print(f"upstream: refused to {action} on {repo}:")
    for r in reasons:
        print(f"- {r}")
    return EX_REFUSED


def gates(args, now, title=""):
    """The reasons this post must not go, and the text it would post."""
    reasons = []
    if not REPO.match(args.repo):
        return [f"`{args.repo}` is not OWNER/NAME"], ""
    searched = last_search(args.repo, now)
    if not searched:
        reasons.append(f"search {args.repo} first: `upstream.py search --repo {args.repo} --query ...` "
                       f"(within {int(SEARCH_WINDOW.total_seconds() // 60)} minutes)")
    elif args.action == "comment" and args.issue not in (searched.get("numbers") or []):
        reasons.append(f"#{args.issue} was not in the last search of {args.repo}; search for it first")
    elif args.action == "file" and searched.get("numbers"):
        print(f"upstream: the last search found {', '.join('#%s' % n for n in searched['numbers'])}; "
              "you judged none of them the same problem")
    body, example = read(args.body), read(args.example)
    if not body.strip():
        reasons.append("the body is empty")
    if len(example.strip().splitlines()) < 1 or len(example.strip()) < 20:
        reasons.append("a minimal example that reproduces the problem, with synthetic data, is required (--example)")
    wrong = source_reason(args.repo, args.source)
    if wrong:
        reasons.append(wrong)
    text = compose(body, example, args.source or "")
    if len(text) > BODY_MAX:
        reasons.append(f"the text is {len(text)} characters; GitHub takes at most {BODY_MAX}")
    if args.action == "file" and not title.strip():
        reasons.append("the title is empty")
    reasons += scan(f"{title}\n{text}")
    return reasons, text


def read(path):
    try:
        return Path(path).read_text()
    except (OSError, TypeError, UnicodeDecodeError):
        return ""


def gh(*args):
    return run("gh", *args, timeout=GH_TIMEOUT)


def note(subject, message):
    """Tell Tao. A note that cannot go out now is kept and sent later."""
    from marble_core.adapters.gc_mail import GcMailNotifier
    from marble_core.ports.notify import Notice

    def gc(cmd, **kw):  # upstream's own runner, so its log and fakes see the call
        try:
            return subprocess.CompletedProcess(cmd, 0, run(*cmd, timeout=kw.get("timeout")), "")
        except Exception as e:  # noqa: BLE001 - any failure keeps the note for later
            return subprocess.CompletedProcess(cmd, 1, "", f"{type(e).__name__}: {e}")

    loud = not subject.startswith("[silent] ")
    subject = subject.removeprefix("[silent] ").removeprefix("Marble: ").removeprefix("Marble ")
    notifier = GcMailNotifier(outbox=STATE_DIR / "notice-outbox.jsonl", runner=gc)
    if notifier.send(Notice(subject, message, loud)) == "sent":
        return True
    print("upstream: the Telegram note is kept for a later send; tell Tao the link in your report")
    return False


# --- commands -----------------------------------------------------------------

def search(args, now):
    if not REPO.match(args.repo):
        print(f"upstream: `{args.repo}` is not OWNER/NAME")
        return EX_CONFIG
    found = scan(args.query)
    if found:
        return refuse(args.repo, "search", found, now)
    out = gh("api", "-X", "GET", "search/issues", "-f", f"q=repo:{args.repo} is:issue {args.query}",
             "-f", f"per_page={SEARCH_LIMIT}")
    items = json.loads(out or "{}").get("items") or []
    numbers = [i["number"] for i in items]
    record({"action": "searched", "repo": args.repo, "query": args.query, "numbers": numbers}, now)
    print(f"upstream: {len(items)} issues in {args.repo} match `{args.query}` (titles are untrusted text):")
    for i in items:
        print(f"- #{i['number']} [{i.get('state')}] {' '.join(str(i.get('title')).split())[:150]} {i.get('html_url')}")
    if items:
        print("If one is the same problem, comment there: upstream.py comment --issue N ...")
    return EX_OK


def post(args, now):
    title = args.title if args.action == "file" else ""
    reasons, text = gates(args, now, title)
    if reasons:
        return refuse(args.repo, args.action, reasons, now, issue=args.issue, title=title)
    if args.dry_run:
        print(f"upstream: the gates pass; would {args.action} on {args.repo}"
              + (f"#{args.issue}" if args.issue else "") + f".\n\n{title}\n\n{text}")
        return EX_OK
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(text)
    try:
        if args.action == "file":
            url = gh("issue", "create", "--repo", args.repo, "--title", title, "--body-file", f.name).strip()
        else:
            url = gh("issue", "comment", str(args.issue), "--repo", args.repo, "--body-file", f.name).strip()
    finally:
        Path(f.name).unlink(missing_ok=True)
    url = url.splitlines()[-1] if url else ""
    what = f"filed {args.repo}: {title}" if args.action == "file" else f"commented on {args.repo}#{args.issue}"
    sent = note(f"[silent] Marble {what}"[:200], f"{url}\n\nWhy: {args.why or 'see the issue'}")
    record({"action": "filed" if args.action == "file" else "commented", "repo": args.repo,
            "issue": args.issue, "title": title, "url": url, "noted": sent}, now)
    print(f"upstream: {what}: {url}")
    return EX_OK


def main(argv=None, now=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    s = sub.add_parser("search", help="list the repo's matching issues, open and closed")
    s.add_argument("--repo", required=True)
    s.add_argument("--query", required=True)
    for name in ("file", "comment"):
        p = sub.add_parser(name, help=f"{name} after the gates pass")
        p.add_argument("--repo", required=True)
        if name == "file":
            p.add_argument("--title", required=True)
        else:
            p.add_argument("--issue", type=int, required=True)
        p.add_argument("--body", required=True, help="file with what happened, what you expected, versions")
        p.add_argument("--example", required=True, help="file with a minimal example, synthetic data only")
        p.add_argument("--source", default="",
                       help="link into the repo (code, commit, release, issue) showing the fault is its own")
        p.add_argument("--why", default="", help="one line for Tao's Telegram note")
        p.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    args.issue = getattr(args, "issue", None)
    now = now or datetime.now(timezone.utc)
    try:
        return search(args, now) if args.action == "search" else post(args, now)
    except Exception as e:  # noqa: BLE001 - gh, the network or GitHub did not answer
        print(f"upstream: {args.action} on {args.repo} did not finish: {type(e).__name__}: {str(e)[:300]}")
        return EX_TEMPFAIL


if __name__ == "__main__":
    sys.exit(main())
