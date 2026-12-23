"""The catalog and ranking-report steps, and model_catalog.py's refresh and
main beyond parse_gateway/merge/due (bead home-manager-832c.11.15).

No gateway, no upstream, no bd: the dashboard client, the host-shell request and
workflows.run are fixtures; the catalog lives in a temporary state directory.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
STEPS = ASSETS / "steps"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import model_catalog  # noqa: E402
from exitcodes import EX_CONFIG, EX_TEMPFAIL  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def result_of(module, *patches):
    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.suppress(SystemExit))
        module.main()
    return json.loads(out.getvalue().strip().splitlines()[-1])


MOMENT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def catalog(**providers):
    return {"schema": 1, "updated": "2026-12-01T09:00:00Z", "retired": {},
            "providers": {name: dict(block, checked="2026-12-01T09:00:00Z")
                          for name, block in providers.items()}}


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


class CatalogStep(Temp):
    def setUp(self):
        super().setUp()
        self.step = load("model_catalog_step_test2", STEPS / "model-catalog.py")
        self.state = self.dir / "state"
        self.state.mkdir()
        self.pass_dir = self.dir / "pass"

    def run_step(self, code, document=None):
        target = self.state / "catalog.json"
        if document is not None:
            target.write_text(json.dumps(document))
        return result_of(self.step,
                         mock.patch.object(self.step.omniroute_admin, "request",
                                           return_value=(code, None, ["why"])),
                         mock.patch.object(self.step.model_catalog, "CATALOG_FILE", target),
                         mock.patch.object(self.step, "PASS_DIR", self.pass_dir))

    def test_a_written_catalog_is_reported_and_copied_into_the_pass(self):
        doc = catalog(groq={"ok": True, "models": ["a", "b"]},
                      nvidia={"ok": True, "models": ["c"]})
        doc["retired"] = {"groq/old": "2026-12-01", "groq/older": "2026-11-20"}
        result = self.run_step(0, doc)
        self.assertEqual(result["outcome"], "pass", result["summary"])
        self.assertEqual(result["metadata"], {"marble.catalog.models": 3,
                                              "marble.catalog.retired": 1})
        self.assertIn("3 models over 2 providers", result["summary"])
        self.assertIn("retired groq/old", result["summary"])
        self.assertNotIn("groq/older", result["summary"])
        copied = json.loads((self.pass_dir / "models" / "catalog.json").read_text())
        self.assertEqual(copied, doc)

    def test_a_provider_that_failed_still_passes_and_is_named(self):
        doc = catalog(groq={"ok": False, "models": ["a"]}, nvidia={"ok": True, "models": ["c"]})
        result = self.run_step(1, doc)
        self.assertEqual(result["outcome"], "pass")
        self.assertIn("no answer from groq (kept their models)", result["summary"])

    def test_a_catalog_that_cannot_be_read_back_is_hard(self):
        (self.state / "catalog.json").write_text("{not json")
        result = self.run_step(0)
        self.assertEqual(result["outcome"], "fail")
        self.assertEqual(result["metadata"]["gc.failure_reason"], "catalog_unreadable")
        self.assertFalse((self.pass_dir / "models" / "catalog.json").exists())


class RankReport(Temp):
    def setUp(self):
        super().setUp()
        self.step = load("rank_report_step_test", STEPS / "rank-summary.py")
        self.calls = []

    def run_step(self, line):
        def run(*args, timeout=None):
            self.calls.append(args)
            return ""
        return result_of(self.step,
                         mock.patch.object(self.step.report, "ranking_line", lambda d: line),
                         mock.patch.object(self.step.workflows, "run", run),
                         mock.patch.object(self.step, "PASS", "ma-pass"))

    def test_the_sentence_goes_on_the_root_bead(self):
        result = self.run_step("The combo leads with x.")
        self.assertEqual(result["outcome"], "pass")
        self.assertEqual(result["summary"], "The combo leads with x.")
        self.assertEqual(self.calls, [("gc", "bd", "update", "ma-pass", "--set-metadata",
                                       "marble.notes=The combo leads with x.")])

    def test_no_ranking_skips_and_writes_nothing(self):
        result = self.run_step(None)
        self.assertEqual(result["outcome"], "skipped")
        self.assertEqual(self.calls, [])

    def test_the_real_sentence_is_read_from_the_pass_dir(self):
        seen = []
        with mock.patch.object(self.step, "PASS_DIR", self.dir), \
                mock.patch.object(self.step.report, "ranking_line",
                                  lambda d: seen.append(d)):
            result_of(self.step, mock.patch.object(self.step.workflows, "run",
                                                   lambda *a, **k: ""))
        self.assertEqual(seen, [self.dir])


class FakeDashboard:
    """The dashboard client and definitions reader refresh() uses, as fixtures."""

    def __init__(self, providers, login_error=None, defs_error=None):
        self.providers = providers
        self.login_error, self.defs_error = login_error, defs_error

    def read_defs(self, path):
        if self.defs_error:
            raise self.defs_error
        return {"gateway": "http://gw", "gateway_provider": "omniroute",
                "connections": [{"provider": p, "secret": f"{p}_key"} for p, _ in self.providers]}

    def patches(self):
        dashboard = self

        class Api:
            def __init__(self, url, password):
                self.url = url

            def login(self):
                if dashboard.login_error:
                    raise dashboard.login_error
        return [mock.patch.object(model_catalog, "read_defs", self.read_defs),
                mock.patch.object(model_catalog, "read_providers",
                                  lambda: list(self.providers)),
                mock.patch.object(model_catalog, "read_secret",
                                  lambda name, secrets: "not-a-real-password"),
                mock.patch.object(model_catalog, "Api", Api)]


class Refresh(Temp):
    def refresh(self, dashboard, gateway_answer, upstream=lambda p: (None, "down"), stored=None):
        if stored is not None:
            (self.dir / "catalog.json").write_text(json.dumps(stored))
        with contextlib.ExitStack() as stack:
            for patch in dashboard.patches() + [
                    mock.patch.object(model_catalog, "fetch_gateway", lambda api: gateway_answer),
                    mock.patch.object(model_catalog, "fetch_upstream",
                                      lambda provider, secret, secrets: upstream(provider))]:
                stack.enter_context(patch)
            return model_catalog.refresh(self.dir, moment=MOMENT)

    def test_the_gateway_answer_fills_the_catalog(self):
        of = FakeDashboard([("groq", ["a"]), ("nvidia", ["c"])])
        answer = ("/api/pricing/models", {"groq": ["a", "b"], "nvidia": ["c"]}, False)
        doc = self.refresh(of, answer)
        self.assertEqual(doc["providers"]["groq"]["models"], ["a", "b"])
        self.assertFalse(doc["stale"])
        self.assertEqual(doc["retry"], [])

    def test_an_upstream_that_does_not_answer_keeps_its_models(self):
        of = FakeDashboard([("groq", ["a"])])
        stored = catalog(groq={"ok": True, "models": ["a", "z"], "source": "upstream"})
        stored["providers"]["groq"]["checked"] = "2026-11-20T00:00:00Z"  # due again
        doc = self.refresh(of, None, stored=stored)
        block = doc["providers"]["groq"]
        self.assertFalse(block["ok"])
        self.assertEqual(block["models"], ["a", "z"])
        self.assertEqual(doc["retry"], ["groq"])
        self.assertTrue(doc["stale"])
        self.assertIn("groq: no answer", doc["stale_reasons"])

    def test_a_provider_the_definitions_dropped_leaves_the_catalog(self):
        of = FakeDashboard([("groq", ["a"])])
        stored = catalog(groq={"ok": True, "models": ["a"]}, gone={"ok": True, "models": ["q"]})
        doc = self.refresh(of, ("/api/pricing/models", {"groq": ["a"]}, False), stored=stored)
        self.assertNotIn("gone", doc["providers"])

    def test_a_refused_login_is_an_oserror_not_a_crash(self):
        of = FakeDashboard([("groq", ["a"])], login_error=model_catalog.Rejected("401"))
        with self.assertRaisesRegex(OSError, "dashboard login failed"):
            self.refresh(of, None)

    def test_unusable_definitions_are_unusable(self):
        of = FakeDashboard([], defs_error=model_catalog.Drift("bad defs"))
        with self.assertRaises(model_catalog.Unusable):
            self.refresh(of, None)


class Main(Temp):
    def main(self, argv, refresh=None):
        out, err = io.StringIO(), io.StringIO()
        patches = [contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)]
        if refresh is not None:
            patches.append(mock.patch.object(model_catalog, "refresh", refresh))
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            code = model_catalog.main(argv + ["--state-dir", str(self.dir)])
        return code, out.getvalue(), err.getvalue()

    def doc(self, ok=True):
        return catalog(groq={"ok": ok, "models": ["a", "b"]})

    def test_apply_writes_the_catalog(self):
        code, out, _ = self.main(["--apply"], lambda *a: self.doc())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.dir / "catalog.json").read_text()), self.doc())
        self.assertEqual(json.loads(out)["models"], 2)

    def test_apply_with_a_failed_provider_writes_and_exits_1(self):
        code, _, _ = self.main([], lambda *a: self.doc(ok=False))
        self.assertEqual(code, 1)
        self.assertTrue((self.dir / "catalog.json").exists())

    def test_check_writes_nothing_and_says_whether_it_is_current(self):
        (self.dir / "catalog.json").write_text(json.dumps(self.doc()))
        before = (self.dir / "catalog.json").read_text()
        self.assertEqual(self.main(["--check"], lambda *a: self.doc())[0], 0)
        changed = catalog(groq={"ok": True, "models": ["a"]})
        code, out, _ = self.main(["--check"], lambda *a: changed)
        self.assertEqual(code, 1)
        self.assertIn("groq 2 -> 1 models", out)
        self.assertEqual((self.dir / "catalog.json").read_text(), before)

    def test_status_reads_only_the_stored_catalog(self):
        def refresh(*a):
            raise AssertionError("status must not ask the gateway")
        self.assertEqual(self.main(["--status"], refresh)[0], 1)  # no catalog yet
        doc = dict(self.doc(), stale=False)
        (self.dir / "catalog.json").write_text(json.dumps(doc))
        code, out, _ = self.main(["--status"], refresh)
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["stale"])
        (self.dir / "catalog.json").write_text(json.dumps(dict(doc, stale=True)))
        self.assertEqual(self.main(["--status"], refresh)[0], 1)

    def test_the_exit_codes_keep_the_contract(self):
        def unusable(*a):
            raise model_catalog.Unusable("bad")

        def unreachable(*a):
            raise OSError("gateway unreachable")
        self.assertEqual(self.main([], unusable)[0], EX_CONFIG)
        self.assertEqual(self.main([], unreachable)[0], EX_TEMPFAIL)
        self.assertEqual(self.main(["--bogus"])[0], EX_CONFIG)


if __name__ == "__main__":
    unittest.main()
