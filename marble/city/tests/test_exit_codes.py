#!/usr/bin/env python3
"""The 0/1/75/78 exit-code contract (bead home-manager-832c.11.16).

assets/exitcodes.py names the codes. These tests pin where the contract changes
behaviour: a failed step says whether Gas City may retry it (gc.failure_class,
read by [steps.retry]), a broken condition check is a visible gc event instead
of a silent "not due", and no program spells 75 or 78 as a bare number.
"""
import ast
import contextlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CITY = Path(__file__).resolve().parents[1]
ASSETS = CITY / "assets"
STEPS = ASSETS / "steps"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import exitcodes  # noqa: E402
import omniroute_admin  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def gc_retries(metadata):
    """Gas City 1.5.1's rule for a failed attempt under [steps.retry]
    (internal/dispatch/retry.go classifyRetryAttempt): only an explicit
    transient class is retried; no class, or hard, fails the step at once."""
    return metadata.get("gc.failure_class", "").strip() not in ("", "hard")


def step_result(module, *patches):
    """Run a step module's main(); return the JSON it hands run-step.py."""
    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        stack.enter_context(contextlib.redirect_stdout(out))
        try:
            module.main()
        except SystemExit:
            pass
    return json.loads(out.getvalue().strip().splitlines()[-1])


class NoBareCodes(unittest.TestCase):
    def test_no_program_spells_75_or_78(self):
        found = []
        for path in sorted(ASSETS.rglob("*.py")):
            if path.name == "exitcodes.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.Constant) and type(node.value) is int \
                        and node.value in (75, 78):
                    found.append(f"{path.relative_to(ASSETS)}:{node.lineno}")
        self.assertEqual(found, [])

    def test_the_contract(self):
        self.assertEqual((exitcodes.EX_OK, exitcodes.EX_REFUSED, exitcodes.EX_TEMPFAIL,
                          exitcodes.EX_CONFIG), (0, 1, 75, 78))
        self.assertEqual(exitcodes.failure_class(75), "transient")
        for code in (1, 2, 78, None):
            self.assertEqual(exitcodes.failure_class(code), "hard")


class CheckDocsTellTheTruth(unittest.TestCase):
    """home-manager-af4k: Gas City 1.5.1 re-runs a [steps.check] attempt-free
    only on 75 (internal/convergence/gate_infra.go ClassifyInfraBlind, v1.5.1
    4f698fe). A 78 is a GateFail like 1 and spends an attempt, so no check or
    formula may say a 78 spends none."""

    # Up to the end of the sentence: a period that is not "units.json" or "1.5.1".
    CLAIM = re.compile(r"78(?:[^.]|\.(?!\s))*?(no attempts?\b|spends? no)", re.I)

    def texts(self):
        for path in sorted((ASSETS / "checks").glob("*.py")):
            tree = ast.parse(path.read_text(), str(path))
            yield path, ast.get_docstring(tree) or ""
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name == "Missing":
                    # The exception a check turns into its 78.
                    yield path, "78 " + (ast.get_docstring(node) or "")
        for path in sorted((CITY / "formulas").glob("*.toml")):
            comments = [line.strip().lstrip("#") for line in path.read_text().splitlines()
                        if line.strip().startswith("#")]
            yield path, " ".join(comments)

    def test_no_check_claims_78_spends_no_attempt(self):
        found = []
        for path, text in self.texts():
            for match in self.CLAIM.finditer(" ".join(text.split())):
                found.append(f"{path.relative_to(CITY)}: {match.group(0)[:80]}")
        self.assertEqual(found, [])


class Done(unittest.TestCase):
    def test_a_failure_carries_its_class(self):
        import _common
        for transient, want in ((True, "transient"), (False, "hard")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                _common.done("fail", "x", {"a": 1}, transient=transient, reason="why")
            meta = json.loads(out.getvalue())["metadata"]
            self.assertEqual(meta, {"a": 1, "gc.failure_class": want, "gc.failure_reason": "why"})

    def test_a_pass_never_carries_one(self):
        import _common
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            _common.done("pass", "x", transient=True)
        # gc reads failure metadata on a pass as a transient failure.
        self.assertEqual(json.loads(out.getvalue())["metadata"], {})


class Steps(unittest.TestCase):
    def setUp(self):
        self.catalog = load("model_catalog_step_test", STEPS / "model-catalog.py")
        self.apply = load("apply_ranking_step_test", STEPS / "apply-ranking.py")
        self.rank = load("model_rank_step_test", STEPS / "model-rank.py")

    def catalog_answers(self, code):
        return step_result(self.catalog, mock.patch.object(
            self.catalog.omniroute_admin, "request", return_value=(code, None, ["boom"])))

    def test_a_permanent_78_is_not_retried(self):
        result = self.catalog_answers(exitcodes.EX_CONFIG)
        self.assertEqual(result["outcome"], "fail")
        self.assertEqual(result["metadata"]["gc.failure_class"], "hard")
        self.assertFalse(gc_retries(result["metadata"]))

    def test_a_gateway_that_does_not_answer_is_retried(self):
        for code in (exitcodes.EX_TEMPFAIL, omniroute_admin.NO_ANSWER):
            with self.subTest(code=code):
                result = self.catalog_answers(code)
                self.assertEqual(result["metadata"]["gc.failure_class"], "transient")
                self.assertTrue(gc_retries(result["metadata"]))

    def test_an_unknown_exit_is_hard(self):
        self.assertFalse(gc_retries(self.catalog_answers(2)["metadata"]))

    def test_unusable_ranking_inputs_are_not_retried(self):
        result = step_result(self.rank, mock.patch.object(
            self.rank.model_rank, "render", side_effect=self.rank.model_rank.Bad("tiers: bad")))
        self.assertFalse(gc_retries(result["metadata"]))
        self.assertEqual(result["metadata"]["gc.failure_class"], "hard")

    def test_an_unwritable_ranking_is_retried(self):
        result = step_result(
            self.rank,
            mock.patch.object(self.rank.model_rank, "render", return_value={}),
            mock.patch.object(self.rank.model_rank, "inputs", return_value=({}, {}, {})),
            mock.patch.object(self.rank.model_rank, "candidates", return_value=[]),
            mock.patch.object(self.rank.model_rank, "write", side_effect=OSError("read-only")))
        self.assertTrue(gc_retries(result["metadata"]))

    def test_the_apply_is_retried_only_when_the_gateway_did_not_answer(self):
        with tempfile.NamedTemporaryFile() as ranking:
            for code, retried in ((exitcodes.EX_TEMPFAIL, True), (exitcodes.EX_REFUSED, False),
                                  (exitcodes.EX_CONFIG, False)):
                with self.subTest(code=code):
                    result = step_result(
                        self.apply,
                        mock.patch.object(self.apply, "RANKING", Path(ranking.name)),
                        mock.patch.object(self.apply, "admin", return_value=(code, None, ["x"])))
                    self.assertEqual(gc_retries(result["metadata"]), retried)


class OmnirouteCodes(unittest.TestCase):
    def test_an_unreachable_gateway_is_75_and_usage_is_78(self):
        free = load("omniroute_free_codes_test", ASSETS / "omniroute-free.py")
        with contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(sys, "argv", ["omniroute-free.py", "--bogus"]):
                self.assertEqual(free.main(), exitcodes.EX_CONFIG)
            with mock.patch.object(sys, "argv", ["omniroute-free.py", "--apply"]), \
                    mock.patch.object(free, "read_secret", side_effect=free.Unreachable("no")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(free.main(), exitcodes.EX_TEMPFAIL)
        self.assertEqual(omniroute_admin.NO_ANSWER, exitcodes.EX_TEMPFAIL)


class BrokenChecks(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.stamps = Path(self._tmp.name)
        self.events = []
        patches = [mock.patch.object(exitcodes, "EVENTS", True),
                   mock.patch.object(exitcodes, "BROKEN_STAMPS", self.stamps),
                   mock.patch.object(exitcodes.subprocess, "run",
                                     side_effect=lambda args, **kw: self.events.append(args))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_model_rank_status_78_is_a_visible_event(self):
        model_rank = load("model_rank_broken_test", ASSETS / "model_rank.py")
        state = Path(self._tmp.name) / "state"
        state.mkdir()
        evidence = Path(self._tmp.name) / "model-rank.json"
        evidence.write_text("{not json")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = model_rank.main(["--status", "--state-dir", str(state),
                                    "--evidence", str(evidence)])
        self.assertEqual(code, exitcodes.EX_CONFIG)
        self.assertEqual(len(self.events), 1)
        args = self.events[0]
        self.assertEqual(args[:4], ["gc", "event", "emit", exitcodes.BROKEN_EVENT])
        self.assertEqual(args[args.index("--subject") + 1], "model-rank")
        self.assertIn("evidence table", args[args.index("--message") + 1])

    def test_a_render_that_is_not_the_order_check_emits_nothing(self):
        model_rank = load("model_rank_broken_render_test", ASSETS / "model_rank.py")
        evidence = Path(self._tmp.name) / "model-rank.json"
        evidence.write_text("{not json")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(model_rank.main(["--state-dir", self._tmp.name,
                                              "--evidence", str(evidence)]), exitcodes.EX_CONFIG)
        self.assertEqual(self.events, [])

    def test_one_event_an_hour_for_the_same_breakage(self):
        self.assertTrue(exitcodes.report_broken("model-rank", "bad", now=1000))
        self.assertFalse(exitcodes.report_broken("model-rank", "bad", now=1000 + 60))
        self.assertTrue(exitcodes.report_broken("model-rank", "worse", now=1000 + 120))
        self.assertTrue(exitcodes.report_broken("model-rank", "worse", now=1000 + 120 + 3600))
        self.assertEqual(len(self.events), 3)

    def test_off_outside_the_order(self):
        with mock.patch.object(exitcodes, "EVENTS", False):
            self.assertFalse(exitcodes.report_broken("model-rank", "bad"))
        self.assertEqual(self.events, [])

    def test_order_check_usage_is_78_with_an_event(self):
        oc = load("order_check_codes_test", ASSETS / "order-check.py")
        with mock.patch.object(oc, "workflows", lambda **kw: iter([])), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(oc.main(["pass", "pre-update-pass"]), exitcodes.EX_CONFIG)
        self.assertEqual(self.events[0][self.events[0].index("--subject") + 1], "pre-update-pass")

    def test_order_check_bd_not_answering_is_75_without_an_event(self):
        oc = load("order_check_codes_bd_test", ASSETS / "order-check.py")

        def hung(**kw):
            raise subprocess.TimeoutExpired(["bd"], 50)
        with mock.patch.object(oc, "workflows", hung), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(oc.main(["request"]), exitcodes.EX_TEMPFAIL)
        self.assertEqual(self.events, [])

    def test_order_check_without_a_token_is_78(self):
        oc = load("order_check_codes_token_test", ASSETS / "order-check.py")
        with mock.patch.object(oc, "workflows", lambda **kw: iter([])), \
                mock.patch.object(oc, "TOKEN", Path(self._tmp.name) / "missing"), \
                mock.patch.object(oc, "scheduled_passes", lambda: iter([])), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(oc.main(["request"]), exitcodes.EX_CONFIG)
        self.assertEqual(len(self.events), 1)


if __name__ == "__main__":
    unittest.main()
