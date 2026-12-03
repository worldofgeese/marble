#!/usr/bin/env python3
"""Redact token-shaped strings from captured logs (bead home-manager-832c.11.27).

The survey keeps every container's raw log in the pass directory, which the
model reads and Zerobyte backs up ('Marble Passes - Daily'). Logs carry what
services print: bearer tokens, API keys, signed URLs, `password=` fields, and
nogon's browsing-history URLs with secrets in their query strings. redact()
replaces each such value with `<redacted>` (keeping a known prefix such as
`sk-` or `nvapi-`, which names the kind of key, never any of the value), so
the survey writes only redacted text to disk.

A value is token-shaped when it has a digit: a real key of 16+ random
characters without one is vanishingly rare, while hyphenated words that happen
to start with `sk-` (a URL slug) are not keys. Named fields (`password=`,
`"api_key": "…"`, `secret=` in a query string) are redacted whatever their
value looks like.

As a script, `--scrub DIR…` redacts every file under DIR in place and prints
only counts, never a match: the clean-up of captures taken before this module.
The leading underscore keeps it from being run as a step.
"""
import os
import re
import sys
import tempfile
from pathlib import Path

MASK = "<redacted>"

# Token values: base64url-ish runs, at least 16 characters.
VALUE = r"[A-Za-z0-9_\-]{16,}"
PREFIXES = (r"sk-ant-|sk-proj-|sk-or-v1-|sk-|sk_live_|sk_test_|rk_live_|pk_live_|nvapi-"
            r"|github_pat_|gh[pousr]_|glpat-|xox[abprs]-|hf_|AIza|npm_|dop_v1_|tskey-[a-z]+-")
NAMES = (r"password|passwd|passphrase|secret|client[_-]?secret|secret[_-]?key"
         r"|api[_-]?key|apikey|x-api-key|access[_-]?key|private[_-]?key"
         r"|access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token"
         r"|x-access-token|session[_-]?token|token|aws_secret_access_key|key")
NOT_SECRET = {"", "null", "none", "true", "false", "required", "redacted", MASK}

PEM = re.compile(r"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?(?:-----END \1PRIVATE KEY-----|\Z)",
                 re.S)
JWT = re.compile(r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")
URL_USERINFO = re.compile(r"(://[^/\s:@'\"]+:)(?!<redacted>@)[^/\s@'\"]+(@)")
AUTH = re.compile(r"(?i)(\b(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=\-]{16,})")
PREFIXED = re.compile(rf"(?<![A-Za-z0-9])({PREFIXES})({VALUE})")
AWS_KEY_ID = re.compile(r"\b((?:AKIA|ASIA))([A-Z0-9]{16})\b")
# A named field: the key (any prefix such as POSTGRES_ or db. is left out of the
# match, which keeps the scan linear), an optional closing quote, `=` or `:`,
# then a quoted or bare value. Matched case-sensitively against an ASCII-lowered
# copy of the text (same length, so the spans carry over): ten times faster than
# (?i) on a 27 MB log.
LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
FIELD = re.compile(
    rf"((?:{NAMES})(?![A-Za-z0-9])[\"']?\s*[=:]\s*)"
    r"(\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|[^\s\"',;&<>)\]}]+)")


def _shaped(value):
    return any(c.isdigit() for c in value)


def redact(text):
    """text with every secret-shaped value masked, and the number masked."""
    count = 0

    def sub(regex, repl, s):
        nonlocal count
        s, n = regex.subn(repl, s)
        count += n
        return s

    def token(m):
        nonlocal count
        if not _shaped(m.group(2)):
            return m.group(0)
        count += 1
        return m.group(1) + MASK

    def fields(s):
        nonlocal count
        out, at = [], 0
        for m in FIELD.finditer(s.translate(LOWER)):
            start, end = m.span(2)
            value = s[start:end]
            quote = value[0] if value[:1] in "\"'" else ""
            inner = value[1:-1] if quote else value
            if (inner.lower() in NOT_SECRET or inner.startswith("<")
                    or s.startswith(MASK, end)):  # already masked: `key=sk-<redacted>`
                continue
            count += 1
            out += [s[at:start], quote, MASK, quote]
            at = end
        return "".join(out) + s[at:]

    text = sub(PEM, f"{MASK} (private key)", text)
    text = sub(JWT, MASK, text)
    text = sub(URL_USERINFO, rf"\g<1>{MASK}\g<2>", text)
    text = AUTH.sub(token, text)
    text = PREFIXED.sub(token, text)
    text = sub(AWS_KEY_ID, rf"\g<1>{MASK}", text)
    text = fields(text)
    return text, count


def redact_bytes(data):
    """redact() for raw bytes; undecodable bytes survive unchanged."""
    text, count = redact(data.decode("utf-8", errors="surrogateescape"))
    return text.encode("utf-8", errors="surrogateescape"), count


def redact_file(path):
    """Redact path in place (atomically, same mode); the number masked."""
    path = Path(path)
    data = path.read_bytes()
    clean, count = redact_bytes(data)
    if count:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(clean)
            os.chmod(tmp, path.stat().st_mode & 0o7777)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return count


def scrub(roots):
    """Redact every regular file under roots; (files scanned, files changed, masks)."""
    scanned = changed = masked = 0
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            scanned += 1
            n = redact_file(path)
            if n:
                changed += 1
                masked += n
    return scanned, changed, masked


def main(argv):
    if len(argv) < 2 or argv[0] != "--scrub":
        print("usage: _redact.py --scrub DIR...", file=sys.stderr)
        return 2
    scanned, changed, masked = scrub(argv[1:])
    print(f"scanned {scanned} files, redacted {masked} values in {changed} files")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
