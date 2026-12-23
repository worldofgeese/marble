#!/usr/bin/env python3
"""steps/_common._request: a POST is never sent twice when the server may
have acted on it, and no retry outlives the step's deadline."""
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True
import _common  # noqa: E402


class Answer:
    def __init__(self, raw=b"{}"):
        self.raw, self.headers = raw, {}
    def read(self):
        return self.raw
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False


class RequestRetry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = Path(tmp.name) / "token"
        self.token.write_text("t\n")
        for p in (patch.object(_common.time, "sleep"), patch.object(_common, "DEADLINE", None)):
            p.start()
            self.addCleanup(p.stop)
    def call(self, method, failures):
        calls = []
        def urlopen(req, timeout=None):
            calls.append(timeout)
            if len(calls) <= len(failures):
                raise failures[len(calls) - 1]
            return Answer()
        with patch.object(_common.urllib.request, "urlopen", urlopen):
            try:
                _common._request("https://forge.example/api", self.token, method, {"a": 1})
                return len(calls), None
            except urllib.error.URLError as e:
                return len(calls), e
    def http(self, code):
        return urllib.error.HTTPError("https://forge.example/api", code, "x", {}, None)
    def test_a_get_is_retried_on_a_bad_gateway(self):
        self.assertEqual(self.call("GET", [self.http(502)]), (2, None))
    def test_a_post_is_not_retried_after_a_bad_gateway_or_a_timeout(self):
        calls, error = self.call("POST", [self.http(502)])
        self.assertEqual((calls, error.code), (1, 502))
        calls, error = self.call("POST", [urllib.error.URLError(TimeoutError("timed out"))])
        self.assertEqual(calls, 1)
    def test_a_post_is_retried_when_the_server_cannot_have_acted(self):
        self.assertEqual(self.call("POST", [self.http(429)]), (2, None))
        self.assertEqual(self.call("POST", [urllib.error.URLError(ConnectionRefusedError())]), (2, None))
    def test_no_retry_past_the_deadline(self):
        with patch.object(_common, "DEADLINE", time.time() + 3):
            calls, error = self.call("GET", [self.http(503)])
        self.assertEqual((calls, error.code), (1, 503))
    def test_the_call_timeout_is_cut_to_the_deadline(self):
        timeouts = []
        def urlopen(req, timeout=None):
            timeouts.append(timeout)
            return Answer()
        with patch.object(_common, "DEADLINE", time.time() + 10), \
                patch.object(_common.urllib.request, "urlopen", urlopen):
            _common._request("https://forge.example/api", self.token)
        self.assertLessEqual(timeouts[0], 10)


if __name__ == "__main__":
    unittest.main()
