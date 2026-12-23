"""The OmniRoute dashboard client: one HTTP call shape and a cookie session.

The dashboard API (connections, combos, keys, the model map) sits on the
gateway's dashboard port behind a password login. omniroute-free.py applies the
marble-free combo through it and model_catalog.py reads the gateway's model map
through it; both import this module instead of one loading the other by path
(architecture review candidate 12). Inference goes through
marble_core.adapters.omniroute, not here.

A credential is read from the mounted secrets, sent once as a request field or
header, and never printed: an error carries the status code and a short excerpt
of the gateway's answer, never the value (docs/adr/0003).
"""
import json
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

SECRETS = Path("/run/secrets")
PASSWORD_SECRET = "omniroute_initial_password"
READ_TIMEOUT = 60
SHORT_TIMEOUT = 20


class Unreachable(Exception):
    """The gateway could not be reached."""


class Rejected(Exception):
    """The gateway answered with an error status."""


def read_secret(name, root=SECRETS):
    """Read one credential the deployment mounted. The value is never printed."""
    path = Path(root) / name
    try:
        value = path.read_text().strip()
    except OSError as e:
        raise Unreachable(f"no credential in {path}: {e}") from e
    if not value:
        raise Unreachable(f"credential in {path} is empty")
    return value


def request(url, method="GET", body=None, headers=None, timeout=READ_TIMEOUT,
            opener=None):
    """One HTTP call that returns (status, payload) instead of raising on 4xx/5xx."""
    data = None if body is None else json.dumps(body).encode()
    merged = {"Content-Type": "application/json", "Accept": "application/json"}
    merged.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=merged)
    send = opener.open if opener is not None else urllib.request.urlopen
    try:
        with send(req, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Unreachable(f"{method} {url} failed: {e}") from e
    text = raw.decode("utf-8", "replace") if raw else ""
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = {"raw": text[:200]}
    return status, payload


class Api:
    """The dashboard API on the dashboard port, authenticated with a session cookie."""

    def __init__(self, base, password, timeout=READ_TIMEOUT):
        self.base = base.rstrip("/")
        self.password = password
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def login(self):
        status, payload = request(f"{self.base}/api/auth/login", "POST",
                                  {"password": self.password},
                                  timeout=SHORT_TIMEOUT, opener=self.opener)
        if status != 200:
            raise Rejected(f"login answered {status}: {str(payload)[:200]}")

    def call(self, method, path, body=None, timeout=None):
        status, payload = request(f"{self.base}{path}", method, body,
                                  timeout=timeout or self.timeout, opener=self.opener)
        if status < 200 or status >= 300:
            raise Rejected(f"{method} {path} answered {status}: {str(payload)[:200]}")
        return payload
