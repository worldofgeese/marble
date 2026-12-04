"""One request intake: a `marble-self` bead Marble filed is a request like the
owner's Forgejo issue (ADR-0006 §3 and its 2026-12-01 amendment, bead
home-manager-832c.13.3).

Before this, order-check.py and request.py read only Forgejo, so a self-filed
bead (ma-gikj4) was never worked. These tests pin the one intake end to end:
the order comes due, the request step takes the oldest of both sources and
writes request.json, and the report step answers and closes the bead in the
city store. No bd, no Forgejo: every call is a fixture.
"""
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(ASSETS / "steps"))
sys.dont_write_bytecode = True  # no __pycache__ in the city


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


order_check = load("order_check_intake", ASSETS / "order-check.py")
request = load("request_intake", ASSETS / "steps" / "request.py")
report = load("report_intake", ASSETS / "steps" / "report.py")
report.CLONE = "/nonexistent/openclaw-config"

ISSUE = {"number": 664, "title": "Owner asks", "body": "please", "created_at": "2026-12-01T03:00:00+01:00",
         "user": {"login": "kypris"}}
BEAD = {"id": "ma-gikj4", "title": "Ralph controller reran a classify step that already closed pass",
        "description": "Pass: ma-vy8xn (model-rank). Step: classify.", "status": "open",
        "labels": ["marble-self"], "created_at": "2026-11-30T21:04:00Z"}


class OrderComesDue(unittest.TestCase):

    def check(self, issues, beads, now=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now
        out = io.StringIO()
        with mock.patch.object(order_check, "workflows", lambda **kw: []), \
                mock.patch.object(order_check, "datetime", Clock), \
                mock.patch.object(order_check, "open_requests", lambda: issues), \
                mock.patch.object(order_check, "self_filed", lambda: beads, create=True), \
                redirect_stdout(out):
            return order_check.main(["request"]), out.getvalue()

    def test_a_self_filed_bead_alone_makes_the_request_order_due(self):
        code, said = self.check([], [BEAD])
        self.assertEqual(code, 0)
        self.assertIn("due: request ma-gikj4", said)

    def test_nothing_waiting_is_not_due(self):
        self.assertEqual(self.check([], [])[0], 1)

    def test_an_owner_issue_still_makes_it_due(self):
        code, said = self.check([ISSUE], [])
        self.assertEqual(code, 0)
        self.assertIn("due: request #664", said)

    def test_self_filed_is_read_from_the_city_store_by_label(self):
        with mock.patch.object(order_check, "run", return_value=json.dumps([BEAD])) as run:
            self.assertEqual(order_check.self_filed(), [BEAD])
        self.assertEqual(run.call_args.args[:3], ("gc", "bd", "list"))
        self.assertIn("marble-self", run.call_args.args)
        self.assertIn("open", run.call_args.args)


class Intake(unittest.TestCase):

    def setUp(self):
        import intake
        self.intake = intake

    def test_oldest_first_across_both_sources(self):
        keys = [k for k, _, _ in self.intake.requests([ISSUE], [BEAD])]
        self.assertEqual(keys, ["ma-gikj4", 664])

    def test_never_a_pass_root_a_closed_bead_or_an_unlabelled_one(self):
        root = dict(BEAD, id="ma-73d6k", metadata={"gc.kind": "workflow"})
        taken = dict(BEAD, id="ma-taken", status="in_progress")
        other = dict(BEAD, id="ma-other", labels=[])
        self.assertEqual(self.intake.requests([], [root, taken, other]), [])

    def test_never_an_issue_someone_else_opened(self):
        theirs = dict(ISSUE, user={"login": "marble"})
        self.assertEqual(self.intake.requests([theirs, dict(ISSUE, pull_request={"merged": False})], []), [])

    def test_keys_name_their_tracker(self):
        self.assertTrue(self.intake.is_bead("ma-gikj4"))
        self.assertFalse(self.intake.is_bead(664))
        self.assertFalse(self.intake.is_bead("664"))  # metadata reads back as text
        self.assertEqual(self.intake.name("664"), "#664")


class RequestStepTakesTheBead(unittest.TestCase):

    def test_request_json_and_the_root_name_the_bead(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def bd(*args):
                calls.append(args)
                return json.dumps([BEAD]) if args[:1] == ("list",) else ""
            out = io.StringIO()
            with mock.patch.object(request, "PASS_DIR", Path(tmp)), \
                    mock.patch.object(request, "DRY_RUN", False), \
                    mock.patch.object(request, "forgejo_all", lambda path: [ISSUE]), \
                    mock.patch.object(request, "forgejo", side_effect=AssertionError("no Forgejo write")), \
                    mock.patch.object(request, "earlier_runs", lambda key: []), \
                    mock.patch.object(request, "bd", bd, create=True), \
                    redirect_stdout(out), self.assertRaises(SystemExit):
                request.main()
            result = json.loads(out.getvalue())
            written = json.loads((Path(tmp) / "request.json").read_text())
        self.assertEqual(result["outcome"], "pass")
        self.assertEqual(result["root_metadata"], {"marble.request": "ma-gikj4"})
        self.assertEqual(written["bead"], "ma-gikj4")
        self.assertEqual(written["title"], BEAD["title"])
        self.assertIn("ma-vy8xn", written["body"])
        self.assertTrue(any(c[:3] == ("comments", "add", "ma-gikj4") for c in calls))


class ReportAnswersTheBead(unittest.TestCase):

    def answer(self, fails):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "classify.json").write_text(json.dumps({"answer": "Found it.", "changes": []}))
            calls = []
            with mock.patch.object(report, "PASS_DIR", Path(tmp)), \
                    mock.patch.object(report, "DRY_RUN", False), \
                    mock.patch.object(report, "forgejo", side_effect=AssertionError("no Forgejo write")):
                note = report.answer_request("ma-gikj4", [], fails, bd=lambda *a: calls.append(a))
        return note, calls

    def test_a_carried_out_bead_is_commented_and_closed_in_the_city_store(self):
        note, calls = self.answer([])
        self.assertIsNone(note)
        self.assertEqual([c[:2] for c in calls], [("comments", "add"), ("close", "ma-gikj4")])

    def test_an_unfinished_bead_stays_open_for_the_next_run(self):
        note, calls = self.answer(["plan did not pass"])
        self.assertEqual(note, "request remains open: the pass did not finish")
        self.assertEqual([c[:2] for c in calls], [("comments", "add")])


if __name__ == "__main__":
    unittest.main()
