"""assets/steps/apply-ranking.py: the model-rank pass writes the ranked order
into the combo and proves the next apply has nothing to change (beads
home-manager-832c.10.11, 10.12, 11.15).

832c.10.12: an apply without --ranking rebuilt the combo in PROVIDERS order and
nothing in the city noticed. These tests pin both halves: the step's apply and
plan always name the stored ranking, and a plan that would still reorder the
combo fails the step instead of passing it. No gateway, no host shell:
omniroute_admin.request and the --check run are fixtures.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ASSETS = Path(__file__).resolve().parents[1] / "assets"
STEPS = ASSETS / "steps"
sys.path.insert(0, str(ASSETS))
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

import omniroute_admin  # noqa: E402

spec = importlib.util.spec_from_file_location("apply_ranking_test", STEPS / "apply-ranking.py")
apply_ranking = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apply_ranking)

RANKED = ["nvidia/minimaxai/minimax-m3.1-flash", "gemini/gemini-3-flash-preview",
          "groq/qwen/qwen3.8-27b"]
PROVIDERS_ORDER = list(reversed(RANKED))


def gateway(live, ranking):
    """A fake omniroute-admin@ unit holding the combo order `live`.

    apply with --ranking writes the ranking's order; without, PROVIDERS order
    (the applier before 832c.10.12). plan reports the combo `update` while
    the live order differs from what it would write."""
    state = {"combo": list(live)}

    def wanted(argv):
        return list(ranking) if "--ranking" in argv else list(PROVIDERS_ORDER)

    def request(action, timeout=None):
        argv = omniroute_admin.ACTIONS[action]
        if action == "apply":
            state["combo"] = wanted(argv)
            return 0, {"failed": [], "comboModels": list(state["combo"]), "repaired": [],
                       "plan": {"combo": {"name": "marble-free"}}}, []
        if action == "plan":
            act = "unchanged" if state["combo"] == wanted(argv) else "update"
            return 0, {"plan": {"create": [], "update": [], "key": {"action": "unchanged"},
                                "combo": {"action": act}}}, []
        raise AssertionError(action)
    return state, request


class ApplyRanking(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ranking = Path(tmp.name) / "model-ranking.json"
        self.ranking.write_text(json.dumps({"combo": RANKED}))

    def step(self, request, check=(0, {}, [])):
        out = io.StringIO()
        with mock.patch.object(apply_ranking, "RANKING", self.ranking), \
                mock.patch.object(apply_ranking.omniroute_admin, "request", request), \
                mock.patch.object(apply_ranking, "run", lambda args, timeout: check), \
                contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
            apply_ranking.main()
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def test_the_apply_and_the_plan_name_the_stored_ranking(self):
        for action in ("apply", "plan", "verify"):
            with self.subTest(action=action):
                argv = omniroute_admin.ACTIONS[action]
                self.assertIn("--ranking", argv)
                self.assertEqual(argv[argv.index("--ranking") + 1], str(omniroute_admin.RANKING))
                self.assertNotIn("--no-ranking", argv)

    def test_with_the_ranking_the_combo_leads_with_the_ranked_head(self):
        state, request = gateway(PROVIDERS_ORDER, RANKED)
        result = self.step(request)
        self.assertEqual(result["outcome"], "pass", result["summary"])
        self.assertEqual(state["combo"], RANKED)
        self.assertEqual(result["metadata"]["marble.combo.head"], RANKED[0])
        self.assertEqual(result["metadata"]["marble.combo.models"], len(RANKED))
        self.assertIn("nothing to change", result["summary"])

    def test_without_the_ranking_the_step_fails_on_the_reverted_order(self):
        # The applier as it was before 832c.10.12: its apply ignores the
        # ranking, so the plan with --ranking still wants to reorder the combo.
        state, request = gateway(RANKED, RANKED)
        no_ranking = {a: [x for x in argv if x != "--ranking" and x != str(omniroute_admin.RANKING)]
                      for a, argv in omniroute_admin.ACTIONS.items()}
        no_ranking["plan"] = omniroute_admin.ACTIONS["plan"]
        with mock.patch.dict(omniroute_admin.ACTIONS, no_ranking):
            result = self.step(request)
        self.assertEqual(state["combo"], PROVIDERS_ORDER)
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("combo update", result["summary"])

    def test_no_ranking_on_disk_fails_before_any_apply(self):
        self.ranking.unlink()
        result = self.step(lambda *a, **k: self.fail("applied without a ranking"))
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("No ranking", result["summary"])

    def test_a_refused_provider_fails_the_step(self):
        def request(action, timeout=None):
            return 0, {"failed": [{"provider": "groq"}], "comboModels": RANKED[:2]}, []
        result = self.step(request)
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("refused groq", result["summary"])

    def test_an_apply_that_does_not_answer_is_transient(self):
        result = self.step(lambda action, timeout=None: (apply_ranking.EX_TEMPFAIL, None, ["x"]))
        self.assertEqual(result["outcome"], "fail")
        self.assertEqual(result["metadata"]["gc.failure_class"], "transient")

    def test_a_stale_ranking_file_fails_the_step(self):
        _state, request = gateway(PROVIDERS_ORDER, RANKED)
        result = self.step(request, check=(1, None, ["ranking is stale"]))
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("ranking is stale", result["summary"])


class Run(unittest.TestCase):
    def test_run_reads_the_last_json_line(self):
        proc = mock.Mock(returncode=0, stdout='noise\n{"a": 1}\nnot json\n', stderr="e1\ne2\n")
        with mock.patch.object(apply_ranking.subprocess, "run", return_value=proc):
            self.assertEqual(apply_ranking.run(["x"], 5), (0, {"a": 1}, ["e2"]))


if __name__ == "__main__":
    unittest.main()
