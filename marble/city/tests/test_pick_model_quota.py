#!/usr/bin/env python3
"""Tests for pick-model.py quota state. Every bd, gc and OpenCode call is mocked."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

STEPS = Path(__file__).resolve().parents[1] / "assets" / "steps"
sys.path.insert(0, str(STEPS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("pick_model_quota", STEPS / "pick-model.py")
pick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pick)
ledger = pick.model_ledger  # assets/model_ledger.py: the ledger the pick reads

DEEPSEEK = pick.PREFERRED
ZEN_OTHER = "opencode/qwen3.6-plus-free"

def _allowed(provider):
    return next(models for name, _label, _shared, models in pick.PROVIDERS
                if name == provider)


NVIDIA = _allowed("nvidia")[0]
# Most cases here exercise a provider whose one limit covers all its free
# models, with Zen in that part. providers.json no longer says Zen is shared
# (each Zen model has its own limit, 2026-12-23), so those cases pin the rows.
REAL_ROWS = list(pick.PROVIDERS)
SHARED_ZEN = [(name, label, True if name == "opencode" else shared, models)
              for name, label, shared, models in REAL_ROWS]


def pin_rows(case, rows=SHARED_ZEN):
    for patch in (mock.patch.dict(ledger._ROWS, {"rows": rows}),
                  mock.patch.object(pick, "PROVIDERS", rows)):
        patch.start()
        case.addCleanup(patch.stop)
NVIDIA_OTHER = _allowed("nvidia")[1]
# The pass reaches NVIDIA through the gateway (bead home-manager-832c.10.23):
# the probe and the model file name the route, the quota blocks the plain id.
NVIDIA_ROUTE = pick.route("nvidia", NVIDIA)
NVIDIA_OTHER_ROUTE = pick.route("nvidia", NVIDIA_OTHER)
GATEWAY_PROVIDER = "omniroute"
GATEWAY = _allowed(GATEWAY_PROVIDER)[0]
SERVED = "nvidia/nemotron-3-ultra-550b-a55b"
QUOTA_TEXT = "Free usage limit reached. Your free usage will reset in 5 hours."
# Supplied from OpenCode's production log; replayed here, never read from it.
OBSERVED_QUOTA_TEXT = "AI_APICallError: Free usage limit reached..."


class DoneCalled(BaseException):
    """Stop main() when done() would exit, keeping every argument it got."""

    def __init__(self, outcome, summary, metadata, root_metadata):
        super().__init__(summary)
        self.outcome = outcome
        self.summary = summary
        self.metadata = metadata
        self.root_metadata = root_metadata


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def iso(when):
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def later(hours):
    return iso(datetime.now(timezone.utc) + timedelta(hours=hours))


def entry(until, session="ses_quota_1", error_class="AI_APICallError",
          text=QUOTA_TEXT, pass_name="ma-old"):
    return {"until": until, "error_class": error_class, "error_text": text,
            "source_session": session, "pass": pass_name}


def bead(entries, bead_id="ma-old", created_at="2026-11-28T10:00:00Z"):
    meta = {}
    if entries is not None:
        meta[pick.QUOTA_META_KEY] = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return {"id": bead_id, "created_at": created_at, "metadata": meta}


def free(*ids):
    return {mid: {"name": mid, "release_date": "2026-11-28T00:00:00Z",
                  "cost": {"input": 0, "output": 0}} for mid in ids}


def listing(models, provider):
    """What `opencode models <provider>` prints when each upstream's models are
    gateway routes: a test names them per provider, OpenCode lists them under
    the gateway."""
    out = dict(models.get(provider, {}))
    if provider == pick.GATEWAY:
        for name, ids in models.items():
            if pick.opencode_provider(name) == pick.GATEWAY and name != pick.GATEWAY:
                out.update({pick.route(name, mid): meta for mid, meta in ids.items()})
    return out


def quota_event(session_id="ses_quota_1"):
    event = {
        "type": "error",
        "error": {"name": "AI_APICallError",
                  "data": {"statusCode": 429, "message": QUOTA_TEXT,
                           "isRetryable": False}},
    }
    if session_id is not None:
        event["sessionID"] = session_id
    return json.dumps(event)


class ProbeTest(unittest.TestCase):
    """probe() reads the error and its session from the same JSONL event."""

    def test_exact_free_usage_limit_is_quota_with_session(self):
        def fake_run(*args, timeout=60, cwd=None):
            self.assertEqual(args[0:2], ("opencode", "run"))
            self.assertEqual(args[args.index("--title") + 1], pick.PROBE_TITLE)
            return completed(stdout=quota_event() + "\n")

        with mock.patch.object(pick, "run", side_effect=fake_run):
            kind, detail, session = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "quota")
        self.assertIn("Free usage limit reached", detail)
        self.assertEqual(session, "ses_quota_1")

    def test_observed_production_text_is_quota(self):
        event = {"type": "error", "sessionID": "ses_observed",
                 "error": {"name": "AI_APICallError",
                           "data": {"statusCode": 429, "message": OBSERVED_QUOTA_TEXT}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, detail, session = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "quota")
        self.assertIn(OBSERVED_QUOTA_TEXT, detail)
        self.assertEqual(session, "ses_observed")

    def test_session_id_may_be_on_properties(self):
        event = {"type": "error", "properties": {"sessionId": "ses_from_properties"},
                 "error": {"name": "AI_APICallError",
                           "data": {"message": QUOTA_TEXT}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, _, session = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "quota")
        self.assertEqual(session, "ses_from_properties")

    def test_openai_quota_shape_is_a_long_quota(self):
        event = {"type": "error", "sessionID": "ses_openai",
                 "error": {"name": "AI_APICallError",
                           "data": {"statusCode": 429,
                                    "message": "insufficient_quota: you exceeded your current quota"}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, _, session = pick.probe(NVIDIA)
        self.assertEqual(kind, "quota")
        self.assertEqual(session, "ses_openai")

    def test_gateway_dry_answer_is_temporary_not_rejected(self):
        event = {"type": "error", "sessionID": "ses_dry",
                 "error": {"name": "APIError",
                           "data": {"statusCode": 402,
                                    "message": "no free model available: every upstream is out"}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, detail, session = pick.probe(GATEWAY)
        self.assertEqual(kind, "temporary")
        self.assertIn("no free model available", detail)
        self.assertEqual(session, "ses_dry")

    def test_free_usage_exceeded_is_a_long_quota(self):
        event = {"type": "error", "sessionID": "ses_exceeded",
                 "error": {"name": "AI_APICallError",
                           "data": {"statusCode": 429,
                                    "message": "Free usage exceeded. Try again later."}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, detail, session = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "quota")
        self.assertIn("Free usage exceeded", detail)
        self.assertEqual(session, "ses_exceeded")

    def test_a_retry_counted_in_hours_is_a_long_quota(self):
        event = {"type": "error", "sessionID": "ses_hours",
                 "error": {"name": "APIError",
                           "data": {"statusCode": 429,
                                    "message": "Rate limit reached. Retrying in 22h."}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, _, _ = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "quota")

    def test_a_retry_counted_in_seconds_is_not_a_long_quota(self):
        event = {"type": "error", "sessionID": "ses_seconds",
                 "error": {"name": "APIError",
                           "data": {"statusCode": 429,
                                    "message": "Rate limit reached. Retrying in 5s."}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, _, _ = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "temporary")

    def test_generic_503_is_temporary_not_quota(self):
        event = {"type": "error", "sessionID": "ses_503",
                 "error": {"name": "APIError",
                           "data": {"statusCode": 503, "message": "service unavailable"}}}
        with mock.patch.object(pick, "run", return_value=completed(stdout=json.dumps(event))):
            kind, _, session = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "temporary")
        self.assertEqual(session, "ses_503")

    def test_missing_session_id_is_none(self):
        with mock.patch.object(pick, "run", return_value=completed(stdout=quota_event(None))):
            kind, _, session = pick.probe(DEEPSEEK)
        self.assertEqual(kind, "quota")
        self.assertIsNone(session)


class QuotaStateTest(unittest.TestCase):
    """The root-bead map loads from prior passes and prunes expired entries."""

    def test_load_merges_unexpired_entries_newest_wins(self):
        old = {DEEPSEEK: entry(later(2), session="ses_old", pass_name="ma-old")}
        new = {DEEPSEEK: entry(later(8), session="ses_new", pass_name="ma-new"),
               NVIDIA: entry(later(3), session="ses_nvidia", pass_name="ma-new")}
        beads = [bead(old, "ma-old", "2026-11-28T10:00:00Z"),
                 bead(new, "ma-new", "2026-11-28T11:00:00Z"),
                 bead({DEEPSEEK: entry(later(-1))}, "ma-expired", "2026-11-28T12:00:00Z")]
        state = ledger.load_quotas(lambda *_args: beads)
        self.assertEqual(set(state), {DEEPSEEK, NVIDIA})
        self.assertEqual(state[DEEPSEEK], new[DEEPSEEK])
        self.assertEqual(state[NVIDIA]["source_session"], "ses_nvidia")


class MainCase(unittest.TestCase):
    """run_step() drives main() with all external calls replaced."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.model_file = self.tmp / "model"
        self.model_file.write_text(DEEPSEEK + "\n")
        pin_rows(self)

    def record_done(self, outcome, summary, metadata=None, root_metadata=None):
        self.result = DoneCalled(outcome, summary, metadata or {}, root_metadata or {})
        raise self.result

    def run_step(self, probes=None, models=None, beads=None, run_effect=None, env=None,
                 base=None, served=None):
        self.result = None
        self.probed = []
        self.runs = []
        self.events = []
        self.notices = []
        self.used = None
        probes = probes or {}
        models = models or {}
        beads = beads or []

        def fake_bd_json(*args):
            return list(beads)

        def fake_free_models(provider):
            return listing(models, provider)

        def fake_probe(model):
            self.probed.append(model)
            if model not in probes:
                raise AssertionError(f"unexpected probe of {model}")
            return probes[model]

        def fake_use(model):
            self.used = model

        def fake_notice(subject, body):
            self.notices.append((subject, body))

        def fake_run(*args, timeout=60, cwd=None):
            self.runs.append(args)
            if args[:3] == ("gc", "event", "emit"):
                self.events.append(args)
            if run_effect:
                return run_effect(args)
            return completed()

        environ = {"GC_SCRIPT_BEAD_METADATA_MARBLE_GONE": ""}
        environ.update(env or {})
        patches = [
            mock.patch.object(pick, "MODEL_FILE", self.model_file),
            mock.patch.object(pick, "PASS_DIR", self.tmp / "pass"),
            mock.patch.object(pick, "gateway_base",
                              side_effect=lambda provider: base
                              if provider == GATEWAY_PROVIDER else None),
            mock.patch.object(pick, "served_upstream", return_value=served),
            mock.patch.object(pick.time, "monotonic", return_value=pick.START),
            mock.patch.object(pick, "bd_json", side_effect=fake_bd_json),
            mock.patch.object(pick, "free_models", side_effect=fake_free_models),
            mock.patch.object(pick, "probe", side_effect=fake_probe),
            mock.patch.object(pick, "use", side_effect=fake_use),
            mock.patch.object(pick, "notice", side_effect=fake_notice),
            mock.patch.object(pick, "run", side_effect=fake_run),
            mock.patch.object(pick, "done", side_effect=self.record_done),
            mock.patch.dict(os.environ, environ, clear=False),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        try:
            pick.main()
        except DoneCalled as result:
            return result
        self.fail("main() did not call done()")

    def quota_map(self, result):
        raw = result.root_metadata.get(pick.QUOTA_META_KEY)
        self.assertIsInstance(raw, str)
        return json.loads(raw)

    def event_payload(self, args):
        self.assertEqual(args[3], pick.QUOTA_EVENT_TYPE)
        self.assertEqual(args[args.index("--subject") + 1], pick.PASS)
        return json.loads(args[args.index("--payload") + 1])

    def test_quota_is_persisted_and_emitted_then_nvidia_success_keeps_it(self):
        detail = f"AI_APICallError 429: {clip_text(QUOTA_TEXT)}"
        result = self.run_step(
            probes={DEEPSEEK: ("quota", detail, "ses_quota_1"),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "nvidia": free(NVIDIA)})
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, NVIDIA_ROUTE)
        self.assertEqual(self.probed, [DEEPSEEK, NVIDIA_ROUTE])
        state = self.quota_map(result)
        self.assertEqual(set(state), {DEEPSEEK})
        self.assertEqual(state[DEEPSEEK],
                         entry(state[DEEPSEEK]["until"], "ses_quota_1", pass_name=pick.PASS))
        self.assertLessEqual(
            datetime.strptime(state[DEEPSEEK]["until"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc),
            datetime.now(timezone.utc) + timedelta(seconds=pick.QUOTA_TTL_SECONDS, minutes=1))
        self.assertEqual(len(self.events), 1)
        payload = self.event_payload(self.events[0])
        self.assertEqual(set(payload), {"provider", "model", "error_class", "error_text",
                                        "until", "source_session", "pass"})
        self.assertEqual(payload["provider"], "opencode")
        self.assertEqual(payload["model"], DEEPSEEK)
        self.assertEqual(payload["error_class"], "AI_APICallError")
        self.assertEqual(payload["error_text"], clip_text(QUOTA_TEXT))
        self.assertEqual(payload["source_session"], "ses_quota_1")
        self.assertEqual(payload["pass"], pick.PASS)
        self.assertEqual(payload["until"], state[DEEPSEEK]["until"])
        self.assertEqual(self.notices, [])

    def test_observed_text_reaches_the_quota_audit_payload(self):
        detail = f"AI_APICallError 429: {OBSERVED_QUOTA_TEXT}"
        self.run_step(
            probes={DEEPSEEK: ("quota", detail, "ses_observed"),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK), "nvidia": free(NVIDIA)})
        payload = self.event_payload(self.events[0])
        self.assertEqual(payload["error_class"], "AI_APICallError")
        self.assertEqual(payload["error_text"], OBSERVED_QUOTA_TEXT)
        self.assertEqual(payload["source_session"], "ses_observed")

    def test_every_provider_exhausted_ends_no_free_model_without_probing(self):
        blocked = {DEEPSEEK: entry(later(6)), GATEWAY: entry(later(6)),
                   NVIDIA: entry(later(6)), NVIDIA_OTHER: entry(later(6))}
        result = self.run_step(
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "omniroute": free(GATEWAY),
                    "nvidia": free(NVIDIA, NVIDIA_OTHER)},
            beads=[bead(blocked, "ma-old")])
        self.assertEqual(result.outcome, "fail")
        self.assertEqual(result.root_metadata["marble.failure"], "no-free-model")
        self.assertEqual(result.root_metadata["marble.model"], "none")
        self.assertEqual(self.probed, [])
        self.assertIsNone(self.used)
        self.assertEqual(self.quota_map(result), blocked)
        self.assertEqual([subject for subject, _ in self.notices], ["no free model is left"])

    def test_a_prior_deepseek_block_skips_all_opencode_and_picks_nvidia(self):
        prior = {DEEPSEEK: entry(later(6))}
        result = self.run_step(
            probes={NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "nvidia": free(NVIDIA)},
            beads=[bead(prior, "ma-old")])
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, NVIDIA_ROUTE)
        self.assertEqual(self.probed, [NVIDIA_ROUTE])  # no paid or other Zen model probed
        self.assertEqual(self.quota_map(result), prior)  # NVIDIA success keeps the block
        self.assertEqual(self.events, [])

    def test_expired_block_is_pruned_and_deepseek_picked(self):
        stale = {DEEPSEEK: entry(later(-1))}
        result = self.run_step(
            probes={DEEPSEEK: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "nvidia": free(NVIDIA)},
            beads=[bead(stale, "ma-old")])
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, DEEPSEEK)
        self.assertEqual(self.probed[0], DEEPSEEK)
        self.assertEqual(result.root_metadata[pick.QUOTA_META_KEY], "{}")
        self.assertEqual(self.events, [])

    def test_generic_503_writes_no_quota_state_and_no_event(self):
        result = self.run_step(
            probes={DEEPSEEK: ("temporary", "APIError 503: service unavailable", None),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "nvidia": free(NVIDIA)})
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.root_metadata[pick.QUOTA_META_KEY], "{}")
        self.assertEqual(self.events, [])

    def test_shared_provider_skip_still_works_for_ordinary_temporary(self):
        result = self.run_step(
            probes={DEEPSEEK: ("temporary", "APIError 429: rate limit exceeded", None),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "nvidia": free(NVIDIA)})
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, NVIDIA_ROUTE)
        self.assertEqual(self.probed, [DEEPSEEK, NVIDIA_ROUTE])  # ZEN_OTHER was skipped
        self.assertIn("One limit covers every free model", result.summary)
        self.assertEqual(result.root_metadata[pick.QUOTA_META_KEY], "{}")
        self.assertEqual(self.events, [])

    def test_missing_session_id_is_stored_as_null(self):
        detail = f"AI_APICallError 429: {clip_text(QUOTA_TEXT)}"
        result = self.run_step(
            probes={DEEPSEEK: ("quota", detail, None),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK), "nvidia": free(NVIDIA)})
        self.assertEqual(result.outcome, "pass")
        state = self.quota_map(result)
        self.assertIsNone(state[DEEPSEEK]["source_session"])
        self.assertIsNone(self.event_payload(self.events[0])["source_session"])

    def test_failed_event_emission_does_not_fail_the_step(self):
        def fail_event(args):
            if args[:3] == ("gc", "event", "emit"):
                raise RuntimeError("event bus unavailable")
            return completed()

        detail = f"AI_APICallError 429: {clip_text(QUOTA_TEXT)}"
        result = self.run_step(
            probes={DEEPSEEK: ("quota", detail, "ses_quota_1"),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK), "nvidia": free(NVIDIA)},
            run_effect=fail_event)
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(set(self.quota_map(result)), {DEEPSEEK})

    def test_zen_quota_falls_through_the_gateway_before_nvidia(self):
        detail = f"AI_APICallError 429: {clip_text(QUOTA_TEXT)}"
        result = self.run_step(
            probes={DEEPSEEK: ("quota", detail, "ses_quota_1"),
                    GATEWAY: ("ok", "answered the probe", None)},
            models={"opencode": free(DEEPSEEK, ZEN_OTHER), "omniroute": free(GATEWAY),
                    "nvidia": free(NVIDIA)})
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, GATEWAY)
        self.assertEqual(self.probed, [DEEPSEEK, GATEWAY])
        self.assertEqual(set(self.quota_map(result)), {DEEPSEEK})

    def test_a_gateway_model_outside_the_allowlist_is_never_probed(self):
        result = self.run_step(
            probes={GATEWAY: ("ok", "answered the probe", None)},
            models={"opencode": free(),
                    "omniroute": free("omniroute/gpt-4o", GATEWAY),
                    "nvidia": free(NVIDIA)},
            beads=[bead({DEEPSEEK: entry(later(6))}, "ma-old")])
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, GATEWAY)
        self.assertEqual(self.probed, [GATEWAY])

    def test_a_dry_gateway_is_temporary_and_falls_to_nvidia(self):
        until = later(6)
        result = self.run_step(
            probes={GATEWAY: ("temporary",
                              "APIError 503: no free model available", None),
                    NVIDIA_ROUTE: ("ok", "answered the probe", None)},
            models={"opencode": free(), "omniroute": free(GATEWAY),
                    "nvidia": free(NVIDIA)},
            beads=[bead({DEEPSEEK: entry(until)}, "ma-old")])
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(self.used, NVIDIA_ROUTE)
        self.assertEqual(self.quota_map(result), {DEEPSEEK: entry(until)})
        self.assertEqual(self.events, [])

    def test_a_gateway_pick_records_the_served_upstream(self):
        result = self.run_step(
            probes={GATEWAY: ("ok", "answered the probe", None)},
            models={"opencode": free(), "omniroute": free(GATEWAY),
                    "nvidia": free(NVIDIA)},
            base="http://omniroute:20129/v1", served=SERVED)
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.root_metadata[pick.GATEWAY_META_KEY], SERVED)
        self.assertIn(f"Served by {SERVED}", result.summary)
        proof = json.loads((self.tmp / "pass" / pick.PROOF_FILE).read_text())
        self.assertEqual(proof["requested"], GATEWAY)
        self.assertEqual(proof["served"], SERVED)
        self.assertNotIn("api_key", json.dumps(proof))

    def test_a_failed_proof_call_never_fails_the_pick(self):
        result = self.run_step(
            probes={GATEWAY: ("ok", "answered the probe", None)},
            models={"opencode": free(), "omniroute": free(GATEWAY),
                    "nvidia": free(NVIDIA)},
            base="http://omniroute:20129/v1", served=None)
        self.assertEqual(result.outcome, "pass")
        self.assertEqual(result.root_metadata, {pick.QUOTA_META_KEY: "{}",
                                                "marble.model": GATEWAY})
        self.assertFalse((self.tmp / "pass" / pick.PROOF_FILE).exists())


def clip_text(text):
    return pick.clip(text, 160)


class NextFreeModelTest(unittest.TestCase):
    """The stall order's choice comes from the ledger's provider rows and quota blocks."""

    def setUp(self):
        pin_rows(self)
        self.models = {"opencode": free(DEEPSEEK, ZEN_OTHER),
                       "omniroute": free(GATEWAY),
                       "nvidia": free(NVIDIA, NVIDIA_OTHER)}

    def pick_next(self, quotas, gone=()):
        return ledger.next_free_model(quotas, gone,
                                      lister=lambda provider: listing(self.models, provider))

    def test_a_blocked_zen_model_moves_to_the_next_zen_model(self):
        # Pass gcg-602113: DeepSeek on Zen was out of free usage while
        # nemotron on Zen answered; Zen's free models have their own limits.
        pin_rows(self, REAL_ROWS)
        self.assertFalse(next(shared for name, _, shared, _ in REAL_ROWS if name == "opencode"))
        model, provider, _ = self.pick_next({DEEPSEEK: entry(later(6))})
        self.assertEqual((model, provider), (ZEN_OTHER, "opencode"))

    def test_a_blocked_shared_provider_moves_to_the_gateway(self):
        model, provider, _ = self.pick_next({DEEPSEEK: entry(later(6))})
        self.assertEqual((model, provider), (GATEWAY, GATEWAY_PROVIDER))

    def test_a_blocked_gateway_is_skipped(self):
        model, provider, _ = self.pick_next({DEEPSEEK: entry(later(6)),
                                             GATEWAY: entry(later(6))})
        self.assertEqual((model, provider), (NVIDIA_ROUTE, "nvidia"))

    def test_a_blocked_nvidia_id_moves_to_its_next_id(self):
        model, _, _ = self.pick_next({DEEPSEEK: entry(later(6)), GATEWAY: entry(later(6)),
                                      NVIDIA: entry(later(6))})
        self.assertEqual(model, NVIDIA_OTHER_ROUTE)

    def test_every_provider_exhausted_is_none_never_a_paid_id(self):
        blocked = {DEEPSEEK: entry(later(6)), GATEWAY: entry(later(6)),
                   NVIDIA: entry(later(6)), NVIDIA_OTHER: entry(later(6))}
        model, provider, tried = self.pick_next(blocked)
        self.assertIsNone(model)
        self.assertIsNone(provider)
        self.assertNotIn("openai/", json.dumps(tried))

    def test_a_gone_id_is_never_the_answer(self):
        model, _, _ = self.pick_next({}, gone={DEEPSEEK})
        self.assertEqual(model, ZEN_OTHER)

    def test_a_model_whose_limits_cannot_take_a_session_is_never_the_answer(self):
        # Beads home-manager-832c.10.22/.10.24: Groq's free tier takes 7-8k
        # tokens a minute and OpenCode's smallest prompt is ~15k, Cohere caps
        # output under the max_tokens 32000 OpenCode sends, Workers AI holds
        # 24-32k. The checked-in limits rule them out; Kilo can take a session.
        groq, cohere = _allowed("groq"), _allowed("cohere")
        cloudflare, kilo = _allowed("cloudflare-ai"), _allowed("kilo-gateway")
        self.models.update({"groq": free(*groq), "cohere": free(*cohere),
                            "cloudflare-ai": free(*cloudflare), "kilo-gateway": free(*kilo)})
        blocked = {DEEPSEEK: entry(later(6)), GATEWAY: entry(later(6)),
                   NVIDIA: entry(later(6)), NVIDIA_OTHER: entry(later(6))}
        model, provider, tried = self.pick_next(blocked)
        self.assertEqual((model, provider), (pick.route("kilo-gateway", kilo[0]), "kilo-gateway"))
        for ref in groq + cohere + cloudflare:
            self.assertTrue(any(line.startswith(f"{pick.route(ref.split('/')[0], ref)}: "
                                                "cannot serve a session") for line in tried), ref)
        unfit = pick.session_unfit()
        self.assertEqual(sorted(unfit), sorted(groq + cohere + cloudflare))


if __name__ == "__main__":
    unittest.main()
