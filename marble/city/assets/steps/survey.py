#!/usr/bin/env python3
"""Survey step of a maintenance pass (spec: Forgejo issue #27, "Maintenance
orders and pass formulas"; built in issue #30).

Over SSH, capture the logs of every container on loving-kypris into the pass
directory, from the previous survey's capture time on (capture_since), count
the error, warning, fatal, failure and deprecation lines,
and group them into patterns. A pattern is such a line with its variable
parts stripped: numbers, UUIDs, timestamps, hashes, long tokens, the
factory's bead ids, e-mail addresses, URLs, paths, quoted strings and the
values of key=value fields, the value of a `--tag` option (Zerobyte's random job
tags), and the `<level> [agent] <time>` prefix of the copy that Zerobyte's
agent logs of a line. A counter that reads zero (`errors=0`, `0 failures`), a
file name (`error.html`) and the value of a command-line option
(`-o LogLevel=ERROR`, `--log-level=error`) are not problem lines; a
key=value field that is not an option (`level=warning`) still counts.
A JSON or logfmt record is first reduced to its level and message
(structured()), so it is judged and keyed by what it says, not by its shape.

Each new pattern gets one Forgejo issue labelled log-pattern, which holds
the pattern but never a raw log line; a pattern that already has an issue,
open or closed, gets none. An issue the survey opened is closed after 7
consecutive passes without the pattern, and reopened (never duplicated) when
the pattern returns; only issues whose body carries the pattern marker are
touched. A pass applies at most MAX_STALE_ACTIONS of these, reopens and then
the oldest first, starts none after STALE_DEADLINE seconds and leaves the rest
to the next pass; survey/stale.json records every decision before the first
Forgejo call and after each one, so a killed step still leaves its audit.
Captures older than the newest ten are deleted; every pass keeps its
pattern list (survey/patterns.json). A capture is redacted as it is written
(_redact.py, bead home-manager-832c.11.27): the pass directory is read by the
model and backed up, so bearer tokens, API keys, JWTs, `password=` fields and
URL secrets never reach it raw.

mother, the Synology NAS, is surveyed read-only through its forced command
(mother.py, ADR-0005; bead home-manager-832c.12.3): its health and units go to
survey/mother.json for the Report, its health conditions (findings) and the
patterns of any journal, container log or /var/log/messages it can read get
issues like loving-kypris's patterns (bead home-manager-832c.12.16.1).
Not reaching mother never fails the step; the Report says so, and an issue of a
part of mother this pass did not read is not closed as stale.

loving-kypris's containers outside Quadlet (no PODMAN_SYSTEMD_UNIT label) and
its /boot usage go to survey/host.json for the Report (kypris.py, bead
home-manager-832c.11.21.1); report only, nothing is removed. Their logs are
not surveyed for patterns (managed()), so one stray files no issues.

Paphos, the Forgejo host, is surveyed through the Forgejo API only (paphos.py,
ADR-0005 decision 4; bead home-manager-832c.12.4.4): health, version against
the latest release, repository sizes and the JSONL backup archive go to
survey/paphos.json for the Report, and its findings get issues like mother's.
"""
import collections
import hashlib
import io
import json
import re
import shutil
import sys
import tarfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (DRY_RUN, FORGEJO_WEB, PASS, PASS_DIR, REPO, HTTPError, URLError,  # noqa: E402
                     done, forgejo, forgejo_all, host)
import kypris  # noqa: E402
import mother  # noqa: E402
import paphos  # noqa: E402
import router  # noqa: E402
from _redact import redact, redact_bytes  # noqa: E402
from marble_core.adapters import files  # noqa: E402

LABEL = "log-pattern"
KEEP_CAPTURES = 10
# Consecutive passes that ran the survey without matching a pattern, after
# which the survey closes the issue it opened for that pattern.
STALE_AFTER = 7
# The stale drain's share of the step (bead home-manager-832c.11.10): pass
# ma-c3510 had ~350 issues to close at ~1.8 s each and run-step killed the
# step at 270 s. At most MAX_STALE_ACTIONS close/reopen actions per pass, and
# none started after STALE_DEADLINE seconds of the step; the rest wait for the
# next pass.
MAX_STALE_ACTIONS = 60
STALE_DEADLINE = 170
clock = time.monotonic
START = clock()
# Part of every pattern id. A change to the matching or stripping below gives
# the patterns it affects new ids (and new issues); bumping VERSION would re-key
# every pattern and duplicate every issue.
VERSION = "v1"
MARKER = re.compile(r"<!-- marble-pattern: (v\d+:[0-9a-f]{16}) -->")

# The capture reads each log from the previous survey's capture time on (E1 in
# the log-pattern triage of 2026-12-23). It used to read whole logs, so a line
# logged once when a container started counted as seen on every pass while the
# container lived, and its issue never closed (#1118, #1140, #794 and about 25
# more). The host writes its clock before the first `podman logs`, so a line
# logged during one capture is read again by the next one, never missed.
CAPTURE = r"""
set -eu
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
date -u +%s </dev/null > "$d/capture.time"
podman ps -a --format json </dev/null > "$d/containers.json"
df -P -k /boot </dev/null > "$d/boot.df" 2>/dev/null || rm -f "$d/boot.df"
podman ps -a --format '{{.Names}}' </dev/null | while IFS= read -r n; do
  podman logs --since "$SINCE" "$n" </dev/null > "$d/$n.log" 2>&1 || echo "podman logs failed: $n" >&2
done
tar -C "$d" -cf - .
"""
CAPTURE_TIME = "capture.time"  # the host's clock at the capture, in the capture
CAPTURE_RECORD = "capture.json"  # survey/capture.json, kept beside patterns.json
# With no earlier capture time (the first pass, or one from before E1), read a
# day and an hour: the usual longest gap between passes, plus a margin.
SINCE_FALLBACK = "25h"
# A long gap (Marble stopped for a week) reads at most three days, so the
# capture stays inside its 200 s budget.
SINCE_MAX_HOURS = 72

KEYWORDS = {"err", "error", "errors", "errored", "warn", "warning", "warnings", "fatal",
            "fail", "failed", "failing", "failure", "failures",
            "deprecate", "deprecated", "deprecates", "deprecation", "deprecations"}
TOKEN = re.compile(r"[A-Za-z0-9_]+")
SUBWORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
# A count of zero after the word: `failed=0`, `errors: 0`, `failed 0;`, and
# `Failures during update: 0` (Tdarr, #1196), up to three words before the colon.
# Also `0.0` (openclaw-gateway's `loadFailedCount=0.0`, #399-#402, #456) and a
# JSON key in an escaped string (omniroute's `\"errorClass\":null`, #614). An
# empty value, `-`, `None`, `null` or `nil`, counts only after `=` or a colon
# (blot's `orphanErrors=-`, #45; spacebot's `last_error=None`, #142): after a
# bare space, `ERROR - msg` is Python's log format and `None of` is a sentence.
_ZERO = r"0(?:\.0+)?(?![\w.])"
_EMPTY = r"-(?![\w.-])|(?:None|null|nil)(?![\w.])(?!\s+[a-z])"
ZERO_AFTER = re.compile(rf"(?:\\?[\"']?\s*[=:]\s*|(?:\s+[a-z]+){{1,3}}\s*:\s*)(?:{_ZERO}|{_EMPTY})"
                        rf"|\s+{_ZERO}")
# A word inside a quoted path is part of a file name, not a problem:
# Tdarr's `File detected, adding to queue:"/media/tv/.../Margin.of.Error.mkv"` (#1202).
QUOTED_PATH = re.compile(r"\"[^\"\n]*/[^\"\n]*\"|'[^'\n]*/[^'\n]*'")
FILE_AFTER = re.compile(r"\.(?:html?|log|js|ts|py|json|txt|md|css|ya?ml|toml)\b")
# A zero, `no` or `zero` before the word, also with a `(s)` noun between:
# marble's `adoption barrier: 0 session(s) failed bead creation` (#109).
ZERO_BEFORE = re.compile(r"(?:^|\s)(?:0|no|zero)\s+(?:\w+\(s\)\s+)?$", re.I)
# A word inside a URL is part of an address, not a problem: a scanner's request
# for `https://homunculi.rocks/error_log` (blot #41, #42). The same regex as
# STRIP's <url> rule.
URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://\S+")
# The word is the value of a command-line option: `-o LogLevel=ERROR`, `--log-level=error`,
# also inside another option's value (`-o sftp.args=-o LogLevel=ERROR`).
OPTION_BEFORE = re.compile(r"(?<![^\s='\"])(?:-{1,2}[\w.-]+=|-\w\s+[\w.-]+=)$")

MONTH = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
         r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b")
DAY = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\b"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
STRIP = [(re.compile(p), r) for p, r in [
    (r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "<uuid>"),
    (r"\b0x[0-9a-fA-F]+\b", "<hex>"),  # pointers: [flac @ 0x7f0419add380] (#1128)
    # A name in free text, with its spaces: each show, release or file would
    # otherwise make its own pattern and its own issue (#1120-#1126, #1129, #1134).
    (r"(?<=stopping more season searches for this run: ).+$", "<title>"),  # seekarr
    (r"(?<=Cancelling download and deleting )\S+(?= due to )", "<release>"),  # nzbget
    (r"(?<=Unable to apply permissions to: ).+$", "<path>"),  # radarr, sonarr
    (r"\bma-(?:wisp-)?[0-9a-z]{2,8}(?:\.\d+)*\b", "<bead>"),  # the factory's own bead ids
    (r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?", "<ts>"),
    (rf"\b\d{{1,2}}/{MONTH}/\d{{4}}(?::\d{{2}}:\d{{2}}:\d{{2}})?(?: [+-]\d{{4}})?", "<ts>"),
    (rf"\b{DAY},? \d{{1,2}} {MONTH} \d{{4}}\b", "<ts>"),
    (rf"\b{MONTH} +\d{{1,2}}(?:,? \d{{4}})?\b", "<ts>"),
    (r"\b\d{4}[/-]\d{2}[/-]\d{2}\b", "<ts>"),
    (r"\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b", "<ts>"),
    (r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "<email>"),
    (r"\"(?:[^\"\\\n]|\\.)*\"|(?<!\w)'(?:[^'\\\n]|\\.)*'(?!\w)|`[^`\n]*`", "<q>"),
    (URL.pattern, "<url>"),
    (r"(?<![\w.<>/-])[\w.~-]*(?:/[\w.%@+~-]+)+/?", "<path>"),
    (r"(?<=[\w.-]=)[^\s,;)\]}<]+", "<v>"),
    (r"(?<=--tag )[^\s,;)\]}<]+", "<v>"),  # restic's --tag: a random id per Zerobyte job
    (r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}", "<token>"),
    (r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{7,}\b", "<hex>"),
    (r"\d+", "<n>"),
    # Node's MaxListeners warning names its event: one leak, four issues (#1062 to
    # #1065, `unpipe`, `error`, `close`, `finish`). After <n>, which it follows.
    (r"(?<=<n> )\w+(?= listeners added to )", "<event>"),
    (r"\s+", " "),
    (r"^<ts> \w+ \[agent\] (?=<ts> )", ""),  # Zerobyte's agent copy of a server line
    # gc logs an order failure twice, once with Go's log date and time and once
    # without, so each failing order had two issues (#1182 and #1183).
    (r"^<ts> <ts> (?=gc: )", ""),
]]


# A structured record is judged and keyed by its level and message (E2 and E3
# of the log-pattern triage of 2026-12-23). STRIP's <q> rule replaced every key
# and value of a JSON line, so a pattern kept only the record's shape: different
# messages of one shape shared an issue (plMail's deprecations #843 and #849,
# Mercure's #863 and #879) and an extra field split one message in two. A
# logfmt line kept only `time=<q> level=<v> msg=<q>`, so every Podman warning
# (#1151) and every dockerd message on mother (#695, #696) was one issue. And a
# key name such as `errorClass` made an info record a problem line.
PINO = {10: "trace", 20: "debug", 30: "info", 40: "warn", 50: "error", 60: "fatal"}
LOGFMT = re.compile(r'\blevel=(\w+)\s+msg="((?:[^"\\]|\\.)*)"')


def structured(text):
    """`level message` of a JSON or logfmt record, else the text unchanged.

    The capture is redacted as raw text, so a secret written with JSON escapes
    (`\\u0073k-...`) passes it; decoding gives it back, so the message is
    redacted again."""
    s = text.lstrip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except (ValueError, RecursionError):
            obj = None
        message = (obj.get("message") or obj.get("msg")) if isinstance(obj, dict) else None
        if isinstance(message, str):
            level = obj.get("level_name") or obj.get("level") or ""
            if isinstance(level, int):  # pino's numeric levels
                level = PINO.get(level, level)
            return redact(f"{level} {message}".strip())[0]
    m = LOGFMT.search(text)
    return redact(f"{m.group(1)} {m.group(2)}")[0] if m else text


# A JSON or logfmt record at one of these levels is the app saying all is well,
# whatever words its message holds: omniroute's `info Account ... error cleared`,
# Mercure's `info Authorization error` for an expired browser token.
QUIET_LEVELS = {"trace", "debug", "info", "notice"}


def is_problem(line):
    line = ANSI.sub("", line)  # a coloured level word (`\x1b[31merror`) counts too
    record = structured(line)
    if record != line and record.split(" ", 1)[0].lower() in QUIET_LEVELS:
        return False
    line = record
    line = URL.sub("<url>", line)
    line = QUOTED_PATH.sub('""', line)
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
    text = structured(ANSI.sub("", line))
    for regex, placeholder in STRIP:
        text = regex.sub(placeholder, text)
    return text.strip()[:300]


def pattern_id(container, pattern):
    digest = hashlib.sha256(f"{VERSION}\0{container}\0{pattern}".encode()).hexdigest()
    return f"{VERSION}:{digest[:16]}"


def capture_since(passes_dir, now=None):
    """podman's --since for this pass: the capture time of the previous pass that
    surveyed, or SINCE_FALLBACK.

    The previous pass is the newest patterns.json, the same file pass_history
    reads, so the logs between two passes that left a pattern list are read by
    exactly one of them. A pass that captured but left no pattern list is not
    history, and its time is not used. A time more than SINCE_MAX_HOURS ago, or
    one in the future, gives the cap or the fallback instead."""
    now = time.time() if now is None else now
    newest = None
    for path in passes_dir.glob("*/survey/patterns.json"):
        if path.parent.parent.name == PASS_DIR.name:
            continue
        try:
            at = path.stat().st_mtime
        except OSError:
            continue
        if newest is None or at > newest[0]:
            newest = (at, path)
    if newest is None:
        return SINCE_FALLBACK
    try:
        started = json.loads((newest[1].parent / CAPTURE_RECORD).read_text())["started"]
    except (OSError, ValueError, KeyError, TypeError):
        return SINCE_FALLBACK
    if not isinstance(started, int) or isinstance(started, bool) or started > now:
        return SINCE_FALLBACK
    if started < now - SINCE_MAX_HOURS * 3600:
        return f"{SINCE_MAX_HOURS}h"
    return str(started)


def capture(logs_dir, since=SINCE_FALLBACK):
    if not re.fullmatch(r"\d+h?", since):  # it goes into a shell script
        raise ValueError(f"bad --since value: {since!r}")
    proc = host(f"SINCE={since}\n{CAPTURE}", timeout=200)
    if proc.returncode != 0:
        raise RuntimeError(f"log capture over SSH failed (exit {proc.returncode}): "
                           f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    logs_dir.mkdir(parents=True, exist_ok=True)
    extract_redacted(proc.stdout, logs_dir)
    record_capture(logs_dir, since)
    warnings = proc.stderr.decode(errors="replace").strip().splitlines()
    containers = json.loads((logs_dir / "containers.json").read_text())
    return containers, [w for w in warnings if w.startswith("podman logs failed")]


def record_capture(logs_dir, since):
    """survey/capture.json: the host's clock at this capture, for the next
    pass's capture_since. The logs directory is pruned after KEEP_CAPTURES
    passes; this record stays with the pass's patterns.json. No record when the
    capture carries no time: the next pass then reads SINCE_FALLBACK."""
    try:
        started = int((logs_dir / CAPTURE_TIME).read_text().strip())
    except (OSError, ValueError):
        return
    (logs_dir.parent / CAPTURE_RECORD).write_text(
        json.dumps({"started": started, "since": since}) + "\n")


def extract_redacted(tar_bytes, logs_dir):
    """Write the capture's files into logs_dir, each redacted before it touches
    the disk; the number of values masked. tarfile's data filter still vets
    every member (no absolute paths, links or escapes from logs_dir)."""
    masked = 0
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        for member in tar:
            member = tarfile.data_filter(member, str(logs_dir))
            if not member.isfile():
                continue
            data, n = redact_bytes(tar.extractfile(member).read())
            masked += n
            out = logs_dir / member.name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(data)
    return masked


PLACEHOLDER = re.compile(r"<\w+>")
def wordless(pattern):
    """True when no word of the line is left outside the placeholders: one
    field of a JSON record printed over many lines (`<q>: <q>,`, #1204 and
    #1205) names no service, so no one can triage it."""
    return not re.search(r"[A-Za-z]{2,}", PLACEHOLDER.sub(" ", pattern))
def scan(name, log, patterns, lines):
    """Count the problem lines of one log into patterns and lines."""
    for line in log:
        if not is_problem(line):
            continue
        pattern = pattern_of(line)
        if wordless(pattern):
            continue
        lines[name] += 1
        pid = pattern_id(name, pattern)
        entry = patterns.setdefault(pid, {"id": pid, "container": name,
                                          "pattern": pattern, "lines": 0})
        entry["lines"] += 1


# Known-harmless lines of loving-kypris containers: (container, pattern regex).
# Each retries or falls back on its own; a line here never opens an issue.
BENIGN_HOST_PATTERNS = (
    ("openclaw-tailscale", re.compile(r"logtail: upload: log upload of <n> bytes compressed failed")),  # #1119
    ("openclaw-tailscale", re.compile(r"logtail: upload succeeded after <n> failures and <n>s")),
    ("tracearr", re.compile(r"^error: HttpClientError: github request failed: <n>$")),  # #1127: rate limit
    ("omniroute", re.compile(r"Function id <q>: DEGRADED function cannot be invoked")),  # #1133: falls back
    ("tdarr-node", re.compile(r"Auto update not supported in Docker")),
    # From the log-pattern triage of 2026-12-23 (section C): each regex was
    # checked against the pattern of every open issue and matches only its own
    # container's issues named in its comment.
    # --- blot ---
    # #40: a 404 for a missing CDN asset, the client's problem.
    ("blot", re.compile(r"^Error: Not Found status=<v> statusCode=<v> at httpError \(")),
    # #161: a browser asks for a .map source map Blot does not ship; answered 404.
    ("blot", re.compile(r"^Error: ENOENT: no such file or directory, stat <q> status=<v> statusCode=<v> code=<v>")),
    # #1026: git probed a non-repo folder once during a crawl; no follow-on fault.
    ("blot", re.compile(r"^fatal: not a git repository \(or any of the parent directories\): \.git$")),
    # --- cloudflared ---
    # #53 #55 #60 #1163: edge connection churn; cloudflared redials on its own (WAN blip 2026-12-21 07:04).
    ("cloudflared", re.compile(r"ERR (?:Failed to dial a quic connection|Connection terminated|Serve tunnel error|Register tunnel error from server side) error=")),
    # --- docktail ---
    # #61 #62: Tailscale API timeouts; the next sync succeeds.
    ("docktail", re.compile(r"ERR Failed to sync (?:individual service definition|service definitions to Tailscale API) error=")),
    # #1080: a container vanished between list and inspect (recreate race).
    ("docktail", re.compile(r"WRN Failed to parse container, skipping error=")),
    # --- hermes / hermes-dashboard ---
    # #70 #71 #73 #75 #76 #82 #362 #363 #81: Telegram adapter connect/reconnect chatter, logged at WARNING.
    ("hermes", re.compile(r"\[Telegram\] (?:Discovering Telegram API fallback IPs|Connecting to Telegram \(attempt|Connected to Telegram \(polling mode\)|Telegram polling degraded|Telegram network error|Telegram polling reconnect failed: Timed out)")),
    # #77 #79 #80: python-telegram-bot bootstrap retry loop and its traceback lines.
    ("hermes", re.compile(r"Network Retry Loop \(Bootstrap delete Webhook\): Timed out|^raise TimedOut from err$|^telegram\.error\.TimedOut: Timed out$")),
    # #936: sessions.json housekeeping after an unclean stop.
    ("hermes", re.compile(r"gateway\.session: pruning stale sessions\.json entry")),
    # #1164: the dashboard image runs without s6 as PID 1 and falls back as designed.
    ("hermes-dashboard", re.compile(r"WARNING: container entrypoint is not PID <n>; skipping s<n>-overlay")),
    # --- marble (gc) ---
    # #150 #152 #700 #706 #707: tmux not up yet in the first seconds after the container starts.
    ("marble", re.compile(r"tmux server unreachable: no tmux server running|listing runtime sessions partially failed for closed-bead reap|tmux state cache: refresh (?:failed in .*no tmux|recovered after <n> failed attempts)|tmux liveness: reporting unknown for sessions")),
    # #778: the "(none)" runner agent has no harness that takes MCP servers; by design.
    ("marble", re.compile(r"gc: warning: city <q>: agent <q> starts without MCP servers ")),
    # #752: gc's own deprecation notice says to leave the key set until the next release.
    ("marble", re.compile(r"nudge_poll_interval is deprecated")),
    # --- nogon ---
    # #566 #585 #1189: pages/PDFs nogon has no extractor for (Stripe billing pages, broken PDFs).
    ("nogon", re.compile(r"> (?:Failed to extract content|failed to create index|failed to index pdf) error=<q> ")),
    # --- omniroute (free-tier router: it falls back to the next provider by design) ---
    # #639 #641: per-provider egress status line.
    ("omniroute", re.compile(r"^\[ProxyEgress\] [\w-]+ status=<v>$")),
    # #643 #689 #1008: provider quota / overload / slow-header errors the combo falls back from.
    ("omniroute", re.compile(r"^\[ERROR\] \[<n>\]: (?:You exceeded your current quota|This model is currently experiencing high demand|Upstream request did not return response headers after)")),
    # --- openclaw-gateway ---
    # #478: in a container the gateway cannot see the host unit's cgroup
    # delegation and falls back to shared memory protection; reported upstream
    # (openclaw/openclaw#215292). Delegate= on the host unit does not help.
    ("openclaw-gateway", re.compile(r"\[gateway\] Agent exec isolation unavailable: Error: requires Delegate=<v> "
                                    r"and DelegateSubgroup=<v> \(systemd <n>\+\)\. Continuing with shared")),
    # #770: a second plugins.reload during startup; the caller retries.
    ("openclaw-gateway", re.compile(r"plugins\.reload <n>ms errorCode=<v> errorMessage=<v> plugin or config operation is already running")),
    # --- openclaw-tailscale ---
    # #119 #651 #824 #825: logtail upload retries (the existing #1119 entry only covers "compressed").
    ("openclaw-tailscale", re.compile(r"logtail: upload: log upload of <n> bytes not-compressed failed")),
    # #826: success line after retries, with a minutes part the existing entry misses.
    ("openclaw-tailscale", re.compile(r"logtail: upload succeeded after <n> failures and (?:<n>m)?<n>(?:\.<n>)?m?s$")),
    # #286 #611: control-plane long-poll reset; tailscaled reconnects.
    ("openclaw-tailscale", re.compile(r"(?:Received error: PollNetMap|control: lite map update error after <n>ms): ")),
    # #133 #154 #535 #587: client-side aborts during TLS handshake or proxying.
    ("openclaw-tailscale", re.compile(r"http: TLS handshake error from .*(?:: EOF|connection reset by peer)$|httputil: ReverseProxy read error during body copy: unexpected EOF|http: proxy error: context canceled$")),
    # --- plmail-* ---
    # #1199: folder map refreshes on the next folder sync.
    ("plmail-worker", re.compile(r"GraphFolderResolver: unknown folder id, will map on next folder sync")),
    # #1206: Outlook throttles a mailbox; the folder is read again on the next sync.
    ("plmail-worker", re.compile(r"GraphApiSyncer: Outlook is rate-limiting this mailbox; the folder is read again on the next sync")),
    # #852 #854 #856 #857 #860: Gmail IMAP timeouts; Messenger retries.
    ("plmail-worker", re.compile(r"ImapAccountSyncer: mailbox (?:structure )?sync failed|An IMAP conversation outlasted its deadline|\[messenger\] Error thrown while handling message App\\Infrastructure\\Messaging\\Message\\Sync(?:Account|ImapMailbox)Message")),
    # #1150: Graph delta sync hit an idle timeout; the next sync resumes from the delta link.
    ("plmail-worker", re.compile(r"GraphApiSyncer: delta failed \[")),
    # #1198: Postgres cancels autovacuum when a lock is needed; normal.
    ("plmail-db", re.compile(r"ERROR: canceling autovacuum task$")),
    # #845: Caddy access log; "error" is in the Www-Authenticate header value.
    ("plmail-web", re.compile(r"INFO http\.log\.access\.log<n> handled request ")),
    ("radicale", re.compile(r"\[ERROR\] Logging level set to: <q>$")),
    # --- readeck ---
    # #1161 #1162: a bookmarked page's resource 404s / an extractor payload mismatch.
    ("readeck", re.compile(r"ERR (?:cannot load resource @id=|not matching payloads operation=)")),
    # --- seekarr ---
    # #1153: an info message logged at WARNING.
    ("seekarr", re.compile(r"Smart Sonarr season search expanded into <n> physical download queue items")),
    # --- spacebot ---
    # #138: sqlx slow-statement notice.
    ("spacebot", re.compile(r"WARN sqlx::query: message=<v> statement: execution time exceeded alert threshold")),
    # #139 #140: Discord shard websocket reset, auto-reconnect at INFO.
    ("spacebot", re.compile(r"INFO run:recv_event:handle_event: serenity::gateway::shard: ")),
    # #142 #459: INFO lines; the problem word is inside last_error=None / MCP server instructions.
    ("spacebot", re.compile(r"INFO (?:spacebot: message=<v> warmup pass finished|serve_inner: rmcp::service: message=<v> initialized as client)")),
    # --- tdarr-node ---
    # #419 #420 #596 #597: mother's Tdarr server restarted (2026-12-23 12:08); the node reconnects.
    ("tdarr-node", re.compile(r"Tdarr_Node - (?:Node connection error to: <url>|<q>$|Error: Connection (?:refused|reset by peer))")),
    # --- tracearr ---
    # #146: Plex/Jellyfin image 404, cached-skip for 24h.
    ("tracearr", re.compile(r"^\[ImagePrecache\] <path>\?tag=<v> failed \(HTTP <n> ")),
    # #288 #289 #422 #423: mother unreachable for a few minutes (2026-12-23 07:48); next poll works.
    ("tracearr", re.compile(r"^(?:Error polling server mother: \[TypeError: fetch failed\]|\[Downloads\] Activity log poll failed for mother: \[TypeError: fetch failed\]|\[cause\]: Error: (?:getaddrinfo EAI_AGAIN mother|connect ECONNREFUSED <n>\.<n>\.<n>\.<n>:<n>))")),
    # --- tincan-relay ---
    # #986: ReadOnly=true container; the relay is upgraded by image rebuild, not self-upgrade.
    ("tincan-relay", re.compile(r"tincan relay-upgrade will fail on this relay until this is fixed: the relay cannot replace its own bi")),
    # --- vaultwarden ---
    # #653-#658 #661 #662 #667-#670 #683 #823: website-icon fetches (404, DNS, bad certs, private IPs)
    # and the continuation lines of the multi-line reqwest Debug dump.
    ("vaultwarden", re.compile(r"\[vaultwarden::api::icons\]\[WARN\] (?:Unable to download icon: |IP <n>\.<n>\.<n>\.<n> for domain <q> is not a global IP!|Blocked address: )|\[rustls_platform_verifier::verification::others\]\[ERROR\] failed to verify TLS certificate")),
    ("vaultwarden", re.compile(r"^(?:\[CAUSE\] reqwest::Error \{|source: hyper_util::client::legacy::Error\(|ConnectError\(|<q>,|DnsError \{|error: Custom \{|error: InvalidCertificate\()$")),
    # #774: a wrong master password at login; this is the audit trail, not a fault.
    ("vaultwarden", re.compile(r"\[vaultwarden::api::identity\]\[ERROR\] Username or password is incorrect\. Try again\. IP: ")),
    # --- foundry / home-assistant / joshu ---
    # #242 #243: the preserve-config option we set on purpose.
    ("foundry", re.compile(r"\[warn\] CONTAINER_PRESERVE_CONFIG is set: Not updating (?:admin\.txt|options\.json)")),
    # #83: s6 notes an empty optional source file at boot.
    ("home-assistant", re.compile(r"s<n>-rc-compile: warning: source <path> is empty$")),
    # #84: HA's standard banner for any custom integration.
    ("home-assistant", re.compile(r"We found a custom integration tuya_local which has not been tested by Home Assistant")),
    # #885: OnlyOffice community build has no licence expiry.
    ("joshu", re.compile(r"notifyLicenseExpiration\(\): expiration date is not defined")),
    # Patterns of JSON and logfmt records, in their `level message` form (structured()).
    # #851 #853 #855 #862 #861: Gmail IMAP timeouts and Messenger retries (JSON copies of H22).
    ("plmail-worker", re.compile(r"^(?:WARNING|ERROR) (?:ImapAccountSyncer: mailbox (?:structure )?sync failed|Could not list a folder in full|An IMAP conversation outlasted its deadline|Error thrown while handling message App\\Infrastructure\\Messaging\\Message\\Sync\w+Message|Skipped App\\Infrastructure\\Messaging\\Message\\SyncAccountMessage)")),
    # #1149: JSON copy of #1150 (Graph idle timeout).
    ("plmail-worker", re.compile(r"^ERROR GraphApiSyncer: delta failed$")),
    # #863 #879: a browser tab holds an expired Mercure JWT; Mercure logs it at info.
    ("plmail-worker", re.compile(r"^info Authorization error$")),
    # #844 #877: Caddy cuts a Mercure SSE stream when the browser tab goes away.
    ("plmail-web", re.compile(r"^warn aborting with incomplete response$")),
    # omniroute's routing at work: a slow model, a spent or rate-limited account,
    # a stalled stream it retries once. It falls back to the next by design.
    ("omniroute", re.compile(r"^warn (?:Model <path> exceeded <n>ms timeout — falling back"
                             r"|\w+ \| all <n> (?:active )?accounts (?:cooling down|unavailable|rate limited)"
                             r"|Account <hex>\.\.\. unavailable \(<n>\), trying fallback"
                             r"|<path> retryable pre-output <n> — retrying"
                             r"|\[<path>\] (?:all credentials cooling down|\[<n>\]: You are using a Trial key"
                             r"|All \w+ accounts have exhausted their quota)"
                             r"|<n> on connection <hex> - key primary cooling for"
                             r"|<path> (?:closed the stream early before useful content|produced no readiness event) — retrying once"
                             r"|Stream (?:ended before producing a|produced no) non-ping SSE event)")),
    # #616: the combo falls back to the next model by design (pino level 40).
    ("omniroute", re.compile(r"^warn Model <path> failed, trying next$")),
    # The JSON form of the H15 lines above (#1008, #689, #643): the same messages, now
    # `warn <message>` or `warn [<path>] [<n>]: <message>`.
    ("omniroute", re.compile(r"^warn (?:\[<path>\] \[<n>\]: )?(?:You exceeded your current quota|This model is currently experiencing high demand|Upstream request did not return response headers after)")),
    # #135: the Podman API is on the private network for DOCKER_HOST by design. #1151: IdleTracker noise.
    ("podman-in-podman", re.compile(r"^warning (?:Using the Podman API service with TCP sockets without TLS|IdleTracker: StateClosed transition by connection marked un-managed)")),
)


PLACEHOLDER = re.compile(r"<\w+>")
def readable(pattern):
    """Whether a pattern has a word left besides its placeholders. A line of a
    pretty-printed JSON dump (`"error": "...",` becomes `<q>: <q>,`) names
    nothing to act on; its first line is a pattern of its own (#1204, #1205)."""
    return re.search(r"[A-Za-z]{2}", PLACEHOLDER.sub("", pattern)) is not None
def benign_host(container, pattern):
    return any(container == c and rx.search(pattern) for c, rx in BENIGN_HOST_PATTERNS)


def managed(container):
    """A container Quadlet runs: it carries PODMAN_SYSTEMD_UNIT (kypris.UNIT_LABEL).

    A stray from `podman run` by hand or by a probe is not surveyed for log
    patterns (E9 of the log-pattern triage): one Tdarr image probe that started
    a full server with no network filed ten issues (#1171-#1181) for one
    cause. kypris.unmanaged() already reports such a container once, in
    survey/host.json, as a container outside Quadlet."""
    return bool((container.get("Labels") or {}).get(kypris.UNIT_LABEL))


def survey(logs_dir, containers):
    patterns = {}
    lines = collections.Counter()
    for c in containers:
        if not managed(c):
            continue
        name = c["Names"][0]
        path = logs_dir / f"{name}.log"
        if not path.exists():
            continue
        with path.open(encoding="utf-8", errors="replace") as f:
            scan(name, f, patterns, lines)
    kept = [p for p in patterns.values()
            if readable(p["pattern"]) and not benign_host(p["container"], p["pattern"])]
    return sorted(kept, key=lambda p: (p["container"], -p["lines"])), lines


def finding_title(host):
    return f"Finding on {host}: "


FINDING_TITLE = finding_title(mother.HOST)
PAPHOS_TITLE = finding_title(paphos.HOST)


def survey_paphos(collect=paphos.collect):
    """Paphos's survey record and its findings as patterns."""
    try:
        data = collect()
    except Exception as e:  # Paphos must never cost loving-kypris its survey
        data = {"host": paphos.HOST, "reached": False, "commands": [],
                "error": f"{type(e).__name__}: {e}"}
    found = [{"id": pattern_id(paphos.HOST, text), "container": paphos.HOST, "pattern": text,
              "lines": 1, "kind": "finding"} for text in paphos.findings(data)]
    return data, found


def write_paphos(data, patterns):
    data = dict(data, findings=[{"text": p["pattern"], "id": p["id"], "issue": p.get("issue")}
                                for p in patterns if p.get("kind") == "finding"])
    out = PASS_DIR / "survey" / "paphos.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=1) + "\n")
    return data


BENIGN_MOTHER_PATTERNS = (
    # Synology refuses the chmod; the import still works (#1129-#1131). Tao can
    # turn off Settings > Media Management > Set Permissions in Radarr and Sonarr.
    re.compile(r"Error setting permissions: EPERM|Unable to apply permissions to: <path>"),
    re.compile(r"Restart VPN on healthcheck failure:", re.I),
    re.compile(r"Auto update not supported in Docker", re.I),
    re.compile(r"Cannot do update: Auto update not supported", re.I),
    # From the log-pattern triage of 2026-12-23 (section C), checked like the
    # loving-kypris entries above.
    # #715 #718 #717 #1213: mother's cloudflared edge churn.
    re.compile(r"(?:WRN|ERR) (?:Failed to dial a quic connection|Serve tunnel error|Connection terminated) error=<q> connIndex=<v>"),  # and #716 #719
    # #1207 #1208: Jellyfin falls back to the standard way when an I-frame
    # extraction fails, and skips a thumbnail it cannot grab from odd media.
    re.compile(r"MediaBrowser\.MediaEncoding\.Encoder\.MediaEncoder: I-frame image extraction failed, will attempt standard way"
               r"|MediaBrowser\.Providers\.TV\.EpisodeMetadataService: Error in Screen Grabber for "),
    # #1209: NZBGet's quick check of a good file failed, so it runs the full one.
    re.compile(r"\[WARNING\] Quick verification failed for good file .*, performing full verification instead"),
    # #1210 #1211: dockerd on DSM: an API client hung up; DSM's kernel has no seccomp.
    re.compile(r"^error Handler for [A-Z]+ <path> returned error: context canceled$"
               r"|^warning seccomp is not enabled in your kernel, running container without default profile$"),
    # #722 #724 #1056 #768: Dockhand update checks and Telegram alerts hit timeouts / private images.
    re.compile(r"\[Registry\] Failed to get bearer token: <redacted> operation was aborted due to timeout|\[EnvUpdateCheck\] Error: Registry (?:denied access|unreachable)|\[Notifications\] container_exited -> .*Telegram connection failed: The operation was aborted due to timeout"),
    # #1154 #1155: MusicBrainz rate limiting.
    re.compile(r"MusicBrainz web server is currently busy|AlbumMetadataService: Error in MusicBrainz for "),
    # #1169 #1170: ffmpeg notes on damaged media during probe/transcode.
    re.compile(r"^\[flac @ <hex>\] decode_frame\(\) failed$|UDTA parsing failed retrying raw$"),
    # #1061: Synology DSM's bundled redis; overcommit is a DSM kernel setting.
    re.compile(r"synodrive-redis\[<n>\]: WARNING Memory overcommit must be enabled!"),
    # #743: openspeedtest image's nginx cannot write its PID file; it serves anyway.
    re.compile(r"^failed to open PID file <q>, reason: Permission denied$"),
    # #1157 #1158 #1194 #1201: *arr retry/queue chatter.
    re.compile(r"ProcessDownloadDecisions: Couldn't add release <q> from Indexer|^\[Error\] TaskExtensions: Task Error$|^\[Error\] EventAggregator: TaskManager failed while processing \[CommandExecutedEvent\]$"),
    # #772 #1195: Seerr polls Radarr/Sonarr while they restart.
    re.compile(r"\[error\]\[Download Tracker\]: Unable to get queue from (?:Radarr|Sonarr) server"),
    # #1193: a lab Sonarr without internet cannot fetch Sonarr's news feed.
    re.compile(r"^\[Error\] ServerSideNotificationService: Failed to retrieve notifications$"),
    # #1200: Sonarr deletes in place because no recycle bin is configured (intended).
    re.compile(r"RecycleBinProvider: Recycling Bin has not been configured, deleting permanently"),
    # #1185 #1186: DSM Container Manager UI probe of a missing project file.
    re.compile(r"synoscgi_SYNO\.Docker\.Project_<n>_get\[<n>\]: api_container\.cpp:<n> \[<n>\] Fail "),
    # #769: Synology log analyzer cannot parse one of its own events.
    re.compile(r"synologand\[<n>\]: analyzer\.cpp:<n> Fail to analyze event"),
    # #1196 #1202: Tdarr INFO lines (plugin-update summary; a queued file whose name holds a problem word).
    re.compile(r"\[INFO\] Tdarr_Server - (?:\[Plugin Update\] Failures during update: <n>|tv_lib: File detected, adding to queue:)"),
)
CAUSAL_KYPRIS_PATTERNS = (
    re.compile(r"Node\s+LovingKypris\s+deregistered", re.I),
)
MAX_MOTHER_NEW_PER_SERVICE = 2


def filter_mother_patterns(patterns, host_uptime_s=None, max_per_service=MAX_MOTHER_NEW_PER_SERVICE):
    """Drop benign mother info-noise, correlate kypris reboots, and cap per-service bursts."""
    kept, suppressed = [], []
    per_svc = collections.Counter()
    recent_kypris_boot = host_uptime_s is not None and host_uptime_s < 7200
    for p in patterns:
        if p.get("kind") == "finding":
            kept.append(p)
            continue
        pat = p.get("pattern", "")
        if not readable(pat) or any(rx.search(pat) for rx in BENIGN_MOTHER_PATTERNS):
            suppressed.append({"id": p["id"], "container": p["container"], "reason": "benign-noise"})
            continue
        if recent_kypris_boot and any(rx.search(pat) for rx in CAUSAL_KYPRIS_PATTERNS):
            suppressed.append({"id": p["id"], "container": p["container"], "reason": "causal-kypris-reboot"})
            continue
        svc = p.get("container", "")
        if max_per_service and per_svc[svc] >= max_per_service:
            suppressed.append({"id": p["id"], "container": svc, "reason": "service-burst-cap"})
            continue
        per_svc[svc] += 1
        kept.append(p)
    return kept, suppressed


def _host_uptime_seconds():
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


# Marble's own audit trail in mother's journal: sudo's COMMAND= record and
# marble-ro's log of each command, with the indented lines of a multi-line
# command (an inline Python script). Not a problem of mother's (#1132, #1135,
# #1137). A real sudo error ("authentication failure") has no COMMAND=.
MOTHER_AUDIT = re.compile(r"^\S+ +\d+ [\d:]+ \S+ (?:sudo\[\d+\]: +\S+ : .*\bCOMMAND=|marble-ro\[\d+\]: )")


def without_audit(rows):
    """mother's journal rows without Marble's audit lines and their
    continuation lines."""
    kept, in_audit = [], False
    for row in rows:
        if in_audit and row[:1].isspace():
            continue
        in_audit = bool(MOTHER_AUDIT.match(row))
        if not in_audit:
            kept.append(row)
    return kept


def survey_mother(logs_dir, collect=mother.collect, host_uptime_s=None):
    """mother's survey record and its patterns: findings, then journal patterns."""
    try:
        data, journals = collect()
    except Exception as e:  # mother must never cost loving-kypris its survey
        data, journals = {"host": mother.HOST, "reached": False, "commands": [],
                          "error": f"{type(e).__name__}: {e}"}, {}
    patterns, lines = {}, collections.Counter()
    for unit, text in journals.items():
        out = logs_dir / mother.HOST / f"{unit}.log"
        out.parent.mkdir(parents=True, exist_ok=True)
        text = redact(text)[0]
        out.write_text(text)
        scan(f"{mother.HOST}/{unit}", without_audit(text.splitlines()), patterns, lines)
    data["problem_lines"], data["patterns"] = sum(lines.values()), len(patterns)
    found = []
    for text in mother.findings(data):
        pid = pattern_id(mother.HOST, text)
        found.append({"id": pid, "container": mother.HOST, "pattern": text, "lines": 1,
                      "kind": "finding"})
    journal = sorted(patterns.values(), key=lambda p: (p["container"], -p["lines"]))
    if host_uptime_s is None:
        host_uptime_s = _host_uptime_seconds()
    kept, suppressed = filter_mother_patterns(found + journal, host_uptime_s=host_uptime_s)
    if suppressed:
        data["suppressed_patterns"] = len(suppressed)
    return data, kept


def unsurveyed(data):
    """Title prefixes of mother's issues this pass could not judge."""
    if not data.get("reached"):
        return (FINDING_TITLE, f"Log pattern in {mother.HOST}/")
    parts = {**(data.get("journal") or {}), **(data.get("logs") or {})}
    return tuple(f"Log pattern in {mother.HOST}/{key}:"
                 for key, state in parts.items() if state != "read")


def write_mother(data, patterns):
    data = dict(data, findings=[{"text": p["pattern"], "id": p["id"], "issue": p.get("issue")}
                                for p in patterns if p.get("kind") == "finding"])
    out = PASS_DIR / "survey" / "mother.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=1) + "\n")
    return data




def survey_router(collect=router.collect):
    """Synology router survey record and its findings (never fails loving-kypris)."""
    try:
        data = collect()
    except Exception as e:
        data = {"host": router.HOST, "configured": True, "reached": False,
                "error": f"{type(e).__name__}: {e}"}
    found = []
    for text in router.findings(data):
        pid = pattern_id(router.HOST, text)
        found.append({"id": pid, "container": router.HOST, "pattern": text, "lines": 1,
                      "kind": "finding"})
    return data, found


def write_router(data, patterns):
    data = dict(data, findings=[{"text": p["pattern"], "id": p["id"], "issue": p.get("issue")}
                                for p in patterns if p.get("kind") == "finding"])
    out = PASS_DIR / "survey" / "router.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=1) + "\n")
    return data

def write_host(data):
    out = PASS_DIR / "survey" / "host.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(kypris.dumps(data))
    return data


def reach_metadata(data):
    """marble.reach (ADR-0005 decision 7): host, each command and its exit status."""
    return json.dumps({"host": data.get("host"), "reached": bool(data.get("reached")),
                       "refused": data.get("refused", 0),
                       "commands": [[c["command"], c.get("exit")] for c in data.get("commands", [])]},
                      separators=(",", ":"))


def prune(passes_dir):
    captures = sorted((p for p in passes_dir.glob("*/survey/logs") if p.is_dir()),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    for old in captures[KEEP_CAPTURES:]:
        shutil.rmtree(old, ignore_errors=True)


def pass_history(passes_dir, current):
    """Every pass that ran the survey, newest first, with the pattern ids it saw.

    The first entry is this pass, from the capture in memory, so a rerun does
    not read its own file twice. Earlier passes are ordered by the mtime of
    their patterns.json, which every pass that surveys writes. A pass whose
    file cannot be read is skipped: it is not evidence that a pattern was
    absent.
    """
    history = [{"pass": PASS, "file": str(PASS_DIR / "survey" / "patterns.json"),
                "ids": {p["id"] for p in current}}]
    earlier = []
    for path in passes_dir.glob("*/survey/patterns.json"):
        if path.parent.parent.name == PASS_DIR.name:
            continue
        try:
            ids = {e["id"] for e in json.loads(path.read_text())
                   if isinstance(e, dict) and e.get("id")}
            at = path.stat().st_mtime
        except (OSError, ValueError):
            continue
        earlier.append((at, path, ids))
    earlier.sort(key=lambda item: item[0], reverse=True)
    history += [{"pass": path.parent.parent.name, "file": str(path), "ids": ids}
                for _, path, ids in earlier]
    return history


def silent_since(history, pid):
    """The last pass that saw the pattern, and the passes since (newest first),
    or None when no pass in the kept history saw it."""
    for index, run in enumerate(history):
        if pid in run["ids"]:
            return run, history[:index]
    return None


def stale_actions(issues, patterns, history, unsurveyed=()):
    """Close or reopen the survey's own log-pattern issues.

    The caller lists the issues by the log-pattern label. An issue is the
    survey's own when its body also carries the pattern marker; without the
    marker a person may have labelled it, so it is left alone and reported.
    An open issue whose title starts with one of unsurveyed is about a part of
    mother this pass did not read, so its absence proves nothing: it stays open.
    """
    current = {p["id"]: p for p in patterns}
    actions, skipped = [], []
    for issue in issues:
        if issue.get("pull_request") or not isinstance(issue.get("number"), int):
            continue
        pid = next(iter(MARKER.findall(issue.get("body") or "")), None)
        if pid is None:
            skipped.append({"issue": issue["number"],
                            "reason": "no marble-pattern marker"})
            continue
        if pid in current:
            if issue.get("state") == "closed":
                actions.append({"action": "reopen", "issue": issue["number"], "id": pid,
                                "pass": PASS, "lines": current[pid]["lines"],
                                "file": history[0]["file"]})
            continue
        if issue.get("state") != "open":
            continue
        if unsurveyed and (issue.get("title") or "").startswith(tuple(unsurveyed)):
            continue
        seen = silent_since(history, pid)
        if seen is None:
            skipped.append({"issue": issue["number"],
                            "reason": "no kept pass ever saw this pattern"})
            continue
        last, since = seen
        if len(since) < STALE_AFTER:
            continue
        actions.append({"action": "close", "issue": issue["number"], "id": pid,
                        "last_pass": last["pass"], "last_file": last["file"],
                        "silent": len(since),
                        "passes": [r["pass"] for r in reversed(since)]})
    return actions, skipped


def close_comment(a):
    n = a["silent"]
    passes = ", ".join(f"`{p}`" for p in a["passes"])
    return (f"Marble's survey has not seen this log pattern for {n} "
            f"pass{'' if n == 1 else 'es'}. The last pass that saw it was "
            f"`{a['last_pass']}`, in `{a['last_file']}`. Every pass since then "
            f"scanned the logs and found no match: {passes}. Closing this issue; "
            "the survey reopens it if the pattern returns.")


def reopen_comment(a):
    n = a["lines"]
    return (f"Marble's survey saw this log pattern again in pass `{a['pass']}` "
            f"({n} line{'' if n == 1 else 's'}, `{a['file']}`). Reopening this issue.")


def stale_path():
    return PASS_DIR / "survey" / "stale.json"


def record_of(a):
    record = {"action": a["action"], "issue": a["issue"], "id": a["id"],
              "result": a.get("result", "pending")}
    if a["action"] == "close":
        record.update(last_pass=a["last_pass"], last_file=a["last_file"],
                      silent=a["silent"], passes=a["passes"])
    else:
        record.update({"pass": a["pass"], "lines": a["lines"], "file": a["file"]})
    return record


def write_stale(actions, skipped, errors, deferred=(), state="complete"):
    """The pass's close/reopen decisions, for the report and for a rerun's audit.

    apply_actions writes it before its first Forgejo call (state "running",
    every action "pending") and again after every step of every action, so a
    step killed mid-drain still leaves the record of what it did. Atomic: a
    kill during the write leaves the previous record, never half a file, and a
    write that fails leaves no stale.json.tmp beside it (files.write_text)."""
    files.write_text(stale_path(), json.dumps({
        "pass": PASS, "dry_run": DRY_RUN, "state": state,
        "actions": [record_of(a) for a in actions],
        "deferred": [{"action": a["action"], "issue": a["issue"], "id": a["id"]}
                     for a in deferred],
        "skipped": skipped, "errors": errors}, indent=1) + "\n")


def earlier_results():
    """issue -> (action, result) from this pass's own stale.json: a rerun of the
    step after a kill between an issue's comment and its state change does not
    comment twice."""
    try:
        data = json.loads(stale_path().read_text())
        return {r["issue"]: (r["action"], r["result"]) for r in data.get("actions", [])
                if isinstance(r, dict) and "issue" in r}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def budget(actions):
    """The actions this pass applies, and the ones it defers to the next pass.

    Reopens first (a returned pattern is news), then the oldest issues. At most
    MAX_STALE_ACTIONS per pass: the next pass recomputes the same decisions from
    Forgejo's state and the kept history, so whatever is deferred is picked up
    there, and an issue closed here is no longer open to be acted on again."""
    order = sorted(actions, key=lambda a: (a["action"] != "reopen", a["issue"]))
    return order[:MAX_STALE_ACTIONS], order[MAX_STALE_ACTIONS:]


def apply_actions(actions, skipped=()):
    """Comment, then change the issue state. A dry run only reports the intent.

    Stops starting new actions once STALE_DEADLINE seconds of the step have
    passed (each action is two Forgejo calls of at most 30 s, so the step stays
    inside run-step's STEP_TIMEOUT); the rest are deferred like those over the
    cap. Returns (acted, errors, deferred)."""
    skipped = list(skipped)
    planned, deferred = budget(actions)
    before = earlier_results()
    acted, errors = [], []
    for a in planned:
        a["body"] = close_comment(a) if a["action"] == "close" else reopen_comment(a)
    write_stale(planned, skipped, errors, deferred, state="running")
    for index, a in enumerate(planned):
        if not DRY_RUN and clock() - START > STALE_DEADLINE:
            rest = planned[index:]
            planned = planned[:index]
            deferred = rest + deferred
            break
        if DRY_RUN:
            a["result"] = "dry-run"
            acted.append(a)
            write_stale(planned, skipped, errors, deferred, state="running")
            continue
        issue = f"/repos/{REPO}/issues/{a['issue']}"
        try:
            if before.get(a["issue"]) != (a["action"], "commented"):
                forgejo("POST", f"{issue}/comments", {"body": a["body"]})
            a["result"] = "commented"
            write_stale(planned, skipped, errors, deferred, state="running")
            forgejo("PATCH", issue,
                    {"state": "closed" if a["action"] == "close" else "open"})
        except (HTTPError, URLError, OSError) as e:
            a.setdefault("result", "error")  # "commented" when only the state change failed
            errors.append({"issue": a["issue"], "action": a["action"], "error": str(e)})
            write_stale(planned, skipped, errors, deferred, state="running")
            continue
        a["result"] = "done"
        acted.append(a)
        write_stale(planned, skipped, errors, deferred, state="running")
    write_stale(planned, skipped, errors, deferred)
    return acted, errors, deferred


def fence(text):
    run = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, run + 1)


def issue_for(p):
    if p.get("kind") == "finding":
        body = (
            f"Marble's survey found this condition on `{p['container']}` during maintenance "
            f"pass `{PASS}`: {p['pattern']}.\n\n"
            f"`{p['container']}` is read-only for Marble (ADR-0005), so a person acts on it. "
            "The pass's Report has the numbers. The survey closes this issue after "
            f"{STALE_AFTER} passes without the condition and reopens it if it returns.\n\n"
            f"<!-- marble-pattern: {p['id']} -->\n")
        return {"title": finding_title(p["container"]) + p["pattern"], "body": body}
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
        since = capture_since(PASS_DIR.parent)
        containers, warnings = capture(logs_dir, since)
    except Exception as e:
        done("fail", f"Survey failed: {e}")
    patterns, lines = survey(logs_dir, containers)
    host_data = write_host(kypris.survey_host(logs_dir, containers))
    mother_data, mother_patterns = survey_mother(logs_dir)
    write_mother(mother_data, mother_patterns)
    paphos_data, paphos_patterns = survey_paphos()
    write_paphos(paphos_data, paphos_patterns)
    router_data, router_patterns = survey_router()
    write_router(router_data, router_patterns)
    patterns += mother_patterns + paphos_patterns + router_patterns
    prune(PASS_DIR.parent)

    try:
        labels = forgejo_all(f"/repos/{REPO}/labels")
        label = next((l["id"] for l in labels if l["name"] == LABEL), None)
        if label is None:
            raise RuntimeError(f"the label {LABEL} is missing in {REPO}")
        known = {}
        listed = [i for i in forgejo_all(
            f"/repos/{REPO}/issues?state=all&type=issues&labels={LABEL}")
            if not i.get("pull_request")]
        for issue in listed:
            for pid in MARKER.findall(issue.get("body") or ""):
                if isinstance(issue.get("number"), int):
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
            number = issue["number"]
        except (HTTPError, URLError, OSError) as e:
            failed = e
            break
        except (KeyError, TypeError):
            failed = ValueError(f"Forgejo answered an issue with no number: {str(issue)[:200]}")
            break
        p["issue"] = number
        known[p["id"]] = number
        opened.append(number)
    write(patterns)
    mother_data = write_mother(mother_data, mother_patterns)
    paphos_data = write_paphos(paphos_data, paphos_patterns)
    router_data = write_router(router_data, router_patterns)
    (PASS_DIR / "survey" / "opened.json").write_text(
        json.dumps([n for n in opened if isinstance(n, int)]) + "\n")

    closed, reopened, skipped, errors, deferred = [], [], [], [], []
    try:
        history = pass_history(PASS_DIR.parent, patterns)
        actions, skipped = stale_actions(listed, patterns, history, unsurveyed(mother_data)
                                         + paphos.unsurveyed(paphos_data, PAPHOS_TITLE))
        acted, errors, deferred = apply_actions(actions, skipped)
        closed = [a for a in acted if a["action"] == "close"]
        reopened = [a for a in acted if a["action"] == "reopen"]
    except (HTTPError, URLError, OSError) as e:
        errors = [{"action": "review", "error": str(e)}]
        try:
            write_stale([], [], errors)
        except OSError:
            pass

    size = sum(f.stat().st_size for f in logs_dir.glob("*.log"))
    summary = [
        f"Captured the logs of {len(containers)} containers since {since} "
        f"({size / 1e6:.1f} MB) in {PASS_DIR}/survey.",
        f"{sum(lines.values())} problem lines in {len(lines)} containers, "
        f"{len(patterns)} patterns, {len(opened)} of them new.",
    ]
    if opened:
        summary.append("Opened: " + ", ".join(
            f"{FORGEJO_WEB}/{REPO}/issues/{n}" if isinstance(n, int) else n for n in opened))
    if closed or reopened:
        summary.append(f"Closed {len(closed)} stale pattern issue(s), reopened "
                       f"{len(reopened)} returned pattern issue(s).")
        if DRY_RUN:
            summary += [f"Dry run: would {a['action']} #{a['issue']}: {a['body']}"
                        for a in closed + reopened]
        else:
            for verb, group in (("Closed", closed), ("Reopened", reopened)):
                if group:
                    summary.append(verb + ": " + ", ".join(
                        f"{FORGEJO_WEB}/{REPO}/issues/{a['issue']}" for a in group))
    if deferred:
        summary.append(f"Deferred {len(deferred)} stale pattern action(s) to the next pass "
                       f"(at most {MAX_STALE_ACTIONS} per pass, none after "
                       f"{STALE_DEADLINE}s).")
    summary += [f"Left issue #{s['issue']} open: {s['reason']}." for s in skipped]
    summary += [f"Could not {e['action']} #{e.get('issue', '?')}: {e['error']}" for e in errors]
    summary += [f"Warning: {w}" for w in warnings]
    summary.append(" ".join(kypris.lines(host_data)))
    summary.append(" ".join(mother.lines(mother_data)))
    summary.append(" ".join(paphos.lines(paphos_data)))
    summary.append(" ".join(router.lines(router_data)))
    metadata = {"marble.containers": len(containers), "marble.problem_lines": sum(lines.values()),
                "marble.patterns": len(patterns), "marble.new_patterns": len(opened),
                "marble.closed_patterns": len(closed),
                "marble.reopened_patterns": len(reopened),
                "marble.deferred_patterns": len(deferred),
                "marble.reach": reach_metadata(mother_data),
                "marble.reach_paphos": reach_metadata(paphos_data),
                "marble.unmanaged_containers": len(host_data["unmanaged"]),
                "marble.boot_used_pct": (host_data["boot"] or {}).get("used_pct", -1)}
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
