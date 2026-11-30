#!/usr/bin/env python3
"""Tests for the survey's close/reopen of log-pattern issues (bead
home-manager-832c.11.5). Fake pass directories supply the history; a stubbed
Forgejo client records every write. Nothing touches a host or the network.
"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
STEPS = CITY / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("survey_stale", STEPS / "survey.py")
survey = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survey)

CURRENT = "ma-cur"
PID = "v1:aaaaaaaaaaaaaaaa"
CLOSED_PID = "v1:bbbbbbbbbbbbbbbb"
HUMAN = 900
MARK = "<!-- marble-pattern: {} -->"


class DoneCalled(BaseException):
    def __init__(self, outcome, summary, metadata):
        super().__init__(summary)
        self.outcome = outcome
        self.summary = summary
        self.metadata = metadata


def issue(number, pid=None, state="open", title="Log pattern", labels=("log-pattern",)):
    body = f"Marble's survey found a new log pattern.\n\n{MARK.format(pid)}\n" if pid else \
        "A person opened this.\n"
    return {"number": number, "state": state, "title": title, "body": body,
            "labels": [{"name": n} for n in labels], "user": {"login": "kypris"}}


class ForgejoStub:
    """Answers reads from its issues dict and records every write."""

    def __init__(self, issues):
        self.issues = {i["number"]: dict(i) for i in issues}
        self.calls = []
        self.comments = []
        self.next_number = 1000

    def forgejo(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST" and path.endswith("/comments"):
            number = int(path.split("/")[-2])
            self.comments.append((number, body["body"]))
            return {"id": len(self.comments)}
        if method == "POST" and path.endswith("/issues"):
            self.issues[self.next_number] = {"number": self.next_number, "state": "open",
                                             "body": body["body"]}
            return {"number": self.next_number}
        if method == "PATCH":
            number = int(path.rsplit("/", 1)[-1])
            self.issues[number]["state"] = body["state"]
            return self.issues[number]
        raise AssertionError(f"unexpected write {method} {path}")

    def forgejo_all(self, path):
        if "/labels" in path:
            return [{"id": 7, "name": "log-pattern"}]
        return [dict(i) for i in self.issues.values()]

    def writes(self):
        return [(method, path) for method, path, _ in self.calls if method != "GET"]

    def patches(self):
        return [(int(path.rsplit("/", 1)[-1]), body["state"])
                for method, path, body in self.calls if method == "PATCH"]


def make_history(root, seen_pid, silent):
    """passes/<id>/survey/patterns.json: the pass that saw the pattern, then
    `silent` passes without it. The current pass is never on disk: it is the
    capture in memory. Mtimes order the fake passes oldest first."""
    passes = [("ma-old", [seen_pid] if seen_pid else [])]
    passes += [(f"ma-s{i}", []) for i in range(1, silent + 1)]
    base = 1_700_000_000
    for index, (name, ids) in enumerate(passes):
        path = root / name / "survey" / "patterns.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(
            [{"id": pid, "container": "c1", "pattern": "p", "lines": 1} for pid in ids]))
        at = base + index * 3600
        os.utime(path, (at, at))


def run_main(root, client, current_ids, dry_run=False):
    def stop(outcome, summary, metadata=None, root_metadata=None):
        raise DoneCalled(outcome, summary, metadata)

    with mock.patch.object(survey, "PASS", CURRENT), \
         mock.patch.object(survey, "PASS_DIR", root / CURRENT), \
         mock.patch.object(survey, "DRY_RUN", dry_run), \
         mock.patch.object(survey, "capture",
                           lambda logs_dir: ([{"Names": ["c1"]}], [])), \
         mock.patch.object(survey, "survey",
                           lambda logs_dir, containers: (list(current_ids), {})), \
         mock.patch.object(survey, "forgejo", client.forgejo), \
         mock.patch.object(survey, "forgejo_all", client.forgejo_all), \
         mock.patch.object(survey, "done", stop):
        try:
            survey.main()
        except DoneCalled as result:
            return result


class StaleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "passes"
        make_history(self.root, PID, 6)  # ma-old saw it, then 6 silent passes
        (self.root / CURRENT / "survey").mkdir(parents=True)
        self.current = [{"id": PID, "container": "c1", "pattern": "p", "lines": 1}]

    def tearDown(self):
        self.tmp.cleanup()

    def test_closes_at_seven_silent_passes(self):
        client = ForgejoStub([issue(10, PID, "open")])
        result = run_main(self.root, client, [])
        f = self.root / "ma-old" / "survey" / "patterns.json"
        expected = (
            "Marble's survey has not seen this log pattern for 7 passes. The last "
            f"pass that saw it was `ma-old`, in `{f}`. Every pass since then scanned "
            "the logs and found no match: `ma-s1`, `ma-s2`, `ma-s3`, `ma-s4`, `ma-s5`, "
            "`ma-s6`, `ma-cur`. Closing this issue; the survey reopens it if the "
            "pattern returns.")
        self.assertEqual(client.comments, [(10, expected)])
        self.assertEqual(client.patches(), [(10, "closed")])
        self.assertEqual(client.writes(), [("POST", "/repos/kypris/openclaw-config/"
                                            "issues/10/comments"),
                                           ("PATCH", "/repos/kypris/openclaw-config/"
                                            "issues/10")])
        self.assertEqual(result.metadata["marble.closed_patterns"], 1)
        self.assertEqual(result.metadata["marble.reopened_patterns"], 0)
        store = json.loads((self.root / CURRENT / "survey" / "stale.json").read_text())
        self.assertEqual(store["actions"][0]["last_pass"], "ma-old")
        self.assertEqual(store["actions"][0]["silent"], 7)

    def test_keeps_at_six_silent_passes(self):
        root = Path(self.tmp.name) / "six"
        make_history(root, PID, 5)  # ma-old plus 5 silent, then the current one
        (root / CURRENT / "survey").mkdir(parents=True)
        client = ForgejoStub([issue(10, PID, "open")])
        run_main(root, client, [])
        self.assertEqual(client.writes(), [])
        self.assertEqual(client.comments, [])

    def test_current_pass_match_keeps_issue(self):
        client = ForgejoStub([issue(10, PID, "open")])
        run_main(self.root, client, self.current)
        self.assertEqual(client.writes(), [])

    def test_reopens_instead_of_creating_a_duplicate(self):
        client = ForgejoStub([issue(11, PID, "closed")])
        result = run_main(self.root, client, self.current)
        f = self.root / CURRENT / "survey" / "patterns.json"
        expected = (f"Marble's survey saw this log pattern again in pass `{CURRENT}` "
                    f"(1 line, `{f}`). Reopening this issue.")
        self.assertEqual(client.comments, [(11, expected)])
        self.assertEqual(client.patches(), [(11, "open")])
        self.assertFalse([w for w in client.writes() if w[1].endswith("/issues")],
                         "a returning pattern must not create a new issue")
        self.assertEqual(result.metadata["marble.reopened_patterns"], 1)

    def test_refuses_issue_without_the_marker(self):
        client = ForgejoStub([issue(HUMAN, None, "open", title="Human issue")])
        result = run_main(self.root, client, [])
        self.assertEqual(client.writes(), [])
        self.assertEqual(client.comments, [])
        self.assertIn(f"Left issue #{HUMAN} open: no marble-pattern marker.",
                      result.summary)
        store = json.loads((self.root / CURRENT / "survey" / "stale.json").read_text())
        self.assertEqual(store["skipped"],
                         [{"issue": HUMAN, "reason": "no marble-pattern marker"}])

    def test_skips_a_pattern_no_kept_pass_saw(self):
        client = ForgejoStub([issue(12, "v1:cccccccccccccccc", "open")])
        result = run_main(self.root, client, [])
        self.assertEqual(client.writes(), [])
        self.assertIn("Left issue #12 open: no kept pass ever saw this pattern.",
                      result.summary)

    def test_rerun_is_idempotent(self):
        client = ForgejoStub([issue(10, PID, "open")])
        run_main(self.root, client, [])
        run_main(self.root, client, [])
        self.assertEqual(len(client.comments), 1)
        self.assertEqual(client.patches(), [(10, "closed")])

    def test_store_wipe_still_closes_by_recomputation(self):
        self.assertFalse((self.root / CURRENT / "survey" / "stale.json").exists())
        client = ForgejoStub([issue(10, PID, "open")])
        run_main(self.root, client, [])
        self.assertEqual(client.patches(), [(10, "closed")])
        (self.root / CURRENT / "survey" / "stale.json").unlink()
        client.issues[10]["state"] = "open"  # as if the close never stuck
        run_main(self.root, client, [])
        self.assertEqual(client.patches(), [(10, "closed"), (10, "closed")])

    def test_dry_run_prints_intent_without_http_writes(self):
        client = ForgejoStub([issue(10, PID, "open"), issue(11, CLOSED_PID, "closed")])
        current = [{"id": CLOSED_PID, "container": "c1", "pattern": "q", "lines": 1}]
        result = run_main(self.root, client, current, dry_run=True)
        self.assertEqual(client.writes(), [])
        self.assertEqual(client.comments, [])
        self.assertIn("Dry run: would close #10: Marble's survey has not seen this log "
                      "pattern for 7 passes.", result.summary)
        self.assertIn("Dry run: would reopen #11: Marble's survey saw this log pattern "
                      f"again in pass `{CURRENT}`", result.summary)
        store = json.loads((self.root / CURRENT / "survey" / "stale.json").read_text())
        self.assertEqual({a["result"] for a in store["actions"]}, {"dry-run"})


if __name__ == "__main__":
    unittest.main()
