#!/usr/bin/env python3
"""Tests for stall-watch.py's quota recovery (bead home-manager-832c.10.6).

A model stuck on a long quota retry writes no assistant part, so it is visible
only in its session's pane: every gc and bd call is mocked with fake peek
output, and the model ledger is a fake so nothing reaches a provider. The tests make no
writes outside their temporary directories.
"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True  # no __pycache__ in the city

spec = importlib.util.spec_from_file_location("stall_watch", ASSETS / "stall-watch.py")
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)
import model_ledger  # noqa: E402

NOW = datetime(2026, 11, 28, 2, 45, tzinfo=timezone.utc)
STUCK = "opencode/deepseek-v4.1-flash-free"
BLOCKED_UNTIL = "2026-11-29T02:45:00Z"
REPLACEMENT = "omniroute/marble-free"
LINE = "Free usage exceeded. Retrying in 22h."
ROOT = "ma-pass"
STEP = {"id": "ma-step1", "metadata": {"gc.root_bead_id": ROOT}}
PANE = f"""\
  Working
  ···
  {LINE}
  esc interrupt
"""


class FakeLedger:
    """model_ledger.py as stall-watch uses it, with no provider call."""

    def __init__(self, model_file, replacement=REPLACEMENT, raise_on_use=None):
        self.model_file = model_file
        self.quotas = {}
        self.recorded = []
        self.used = None
        self.replacement = replacement
        self.tried = ["opencode/qwen3.6-plus-free: one limit covers the provider"]
        self.raise_on_use = raise_on_use

    def model_in_use(self):
        try:
            return self.model_file.read_text().strip()
        except OSError:
            return ""

    def load_quotas(self):
        return dict(self.quotas)

    def quota_key(self, provider, model):
        return model

    def ref_of(self, model):
        return model

    def record_quota(self, provider, model, detail, session_id, pass_id):
        entry = {"until": BLOCKED_UNTIL, "error_class": "QuotaRetry",
                 "error_text": detail[:160], "source_session": session_id,
                 "pass": pass_id}
        self.recorded.append((provider, model, detail, session_id, entry))
        return entry

    def next_free_model(self, quotas, gone=()):
        provider = self.replacement.split("/", 1)[0] if self.replacement else None
        return self.replacement, provider, self.tried

    def use(self, model):
        if self.raise_on_use:
            raise OSError(self.raise_on_use)
        self.used = model


class PaneTest(unittest.TestCase):
    """The ledger's peek reads the shapes a provider's pane shows, and only long ones."""

    def peek(self, text, returncode=0):
        def fake_run(*args, timeout=60):
            self.assertEqual(args[:3], ("gc", "session", "peek"))
            return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=text,
                                               stderr="")

        with patch.object(model_ledger, "run", side_effect=fake_run):
            return model_ledger.peek_quota("ses_stuck")

    def test_free_usage_exceeded_is_a_long_quota(self):
        self.assertEqual(self.peek(PANE), LINE)

    def test_a_retry_counted_in_hours_is_a_long_quota(self):
        self.assertIn("Retrying in 22h", self.peek("  Rate limit reached. Retrying in 22h."))

    def test_a_retry_counted_in_seconds_is_not_a_long_quota(self):
        self.assertIsNone(self.peek("  Rate limit reached. Retrying in 5s."))

    def test_ordinary_output_is_not_a_quota(self):
        self.assertIsNone(self.peek("  Thinking …\n  ·"))

    def test_a_failed_peek_is_not_a_quota(self):
        self.assertIsNone(self.peek("", returncode=1))


class RecoveryCase(unittest.TestCase):
    """recover_quota() with the model ledger, the model file and the city mocked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.model_file = self.tmp / "model"
        self.model_file.write_text(STUCK + "\n")
        self.pass_dir = self.tmp / "passes" / ROOT
        self.pass_dir.mkdir(parents=True)
        self.ledger = FakeLedger(self.model_file)
        self.sessions = ["ses_stuck"]
        self.calls = []
        self.root_metadata = {}

        def fake_run(*args, timeout=90):
            self.calls.append(args)
            if args[:3] == ("gc", "bd", "show"):
                return json.dumps({"id": ROOT, "status": "in_progress",
                                   "metadata": self.root_metadata})
            return ""

        patches = [
            patch.object(watch, "PASSES", self.tmp / "passes"),
            patch.object(watch, "model_ledger", return_value=self.ledger),
            patch.object(watch, "sessions", side_effect=lambda agent="maintainer": list(self.sessions)),
            patch.object(watch, "end_model_work", return_value="ended the model work"),
            patch.object(watch, "run", side_effect=fake_run),
            # the notice goes through the notifier; its gc call lands in self.calls
            patch.object(watch, "NOTIFIER", watch.GcMailNotifier(
                outbox=self.tmp / "outbox.jsonl",
                runner=lambda cmd, **kw: (self.calls.append(tuple(cmd)),
                                          subprocess.CompletedProcess(cmd, 0, "", ""))[1])),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def call(self):
        return watch.recover_quota(STEP, ROOT, "classify", NOW, "ses_stuck", LINE)

    def updates(self):
        return [c for c in self.calls if c[:3] == ("gc", "bd", "update")]

    def root_update(self):
        updates = [c for c in self.updates() if ROOT in c]
        self.assertEqual(len(updates), 1)
        return updates[0]

    def metadata(self, args, key):
        for i, arg in enumerate(args):
            if arg == "--set-metadata":
                name, _, value = args[i + 1].partition("=")
                if name == key:
                    return value
        return None

    def recovery(self):
        return json.loads(self.metadata(self.root_update(), watch.RECOVERY_META_KEY))

    def test_the_block_is_recorded_once_in_the_picks_shape(self):
        self.call()
        self.assertEqual(len(self.ledger.recorded), 1)
        provider, model, detail, session, _ = self.ledger.recorded[0]
        self.assertEqual((provider, model, session), ("opencode", STUCK, "ses_stuck"))
        self.assertTrue(detail.startswith("QuotaRetry: "))
        quotas = json.loads(self.metadata(self.root_update(), watch.QUOTA_META_KEY))
        self.assertEqual(quotas[STUCK]["until"], BLOCKED_UNTIL)
        self.assertEqual(quotas[STUCK]["source_session"], "ses_stuck")
        self.assertEqual(quotas[STUCK]["pass"], ROOT)  # the block names the stalled pass

    def test_the_next_free_model_is_written_and_the_session_closed(self):
        self.call()
        self.assertEqual(self.ledger.used, REPLACEMENT)
        update = self.root_update()
        self.assertEqual(self.metadata(update, "marble.model"), REPLACEMENT)
        self.assertEqual(json.loads(self.metadata(update, watch.RECOVERY_META_KEY)),
                         {"at": NOW.isoformat(timespec="seconds"), "step": STEP["id"],
                          "session": "ses_stuck", "model": STUCK, "until": BLOCKED_UNTIL,
                          "replacement": REPLACEMENT, "line": LINE, "tried": self.ledger.tried})
        step_update = [c for c in self.updates() if STEP["id"] in c][0]
        self.assertEqual(self.metadata(step_update, "marble.nudges"), "0")
        self.assertEqual(self.metadata(step_update, watch.RECOVERED_AT_KEY),
                         NOW.isoformat(timespec="seconds"))

    def test_a_missing_model_file_falls_back_to_the_root_bead(self):
        self.model_file.unlink()
        self.root_metadata["marble.model"] = STUCK
        self.call()
        self.assertEqual(self.recovery()["model"], STUCK)
        self.assertEqual(self.recovery()["until"], BLOCKED_UNTIL)
        self.assertEqual(self.ledger.recorded[0][:2], ("opencode", STUCK))
        quotas = json.loads(self.metadata(self.root_update(), watch.QUOTA_META_KEY))
        self.assertEqual(quotas[STUCK]["until"], BLOCKED_UNTIL)

    def test_an_unknown_model_is_not_written_as_an_empty_block(self):
        self.model_file.unlink()
        note = self.call()
        self.assertEqual(self.recovery()["model"], "")
        self.assertIsNone(self.metadata(self.root_update(), watch.QUOTA_META_KEY))
        self.assertEqual(self.ledger.used, REPLACEMENT)
        self.assertIn("The model it ran is unknown", note)

    def test_the_pass_dir_keeps_the_recovery(self):
        self.call()
        history = json.loads((self.pass_dir / watch.RECOVERY_FILE).read_text())
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["model"], STUCK)
        self.assertEqual(history[0]["replacement"], REPLACEMENT)
        self.assertEqual(history[0]["line"], LINE)

    def test_the_note_and_the_notice_say_what_moved(self):
        note = self.call()
        self.assertIn(STUCK, note)
        self.assertIn(REPLACEMENT, note)
        root_note = [c for c in self.updates() if ROOT in c][0]
        self.assertIn(f'marble.notes={note}', root_note)
        mail = [c for c in self.calls if c[:3] == ("gc", "mail", "send")][0]
        self.assertEqual(mail[mail.index("-s") + 1],
                         f"[silent] Marble: pass {ROOT} moved off a quota-blocked model")
        self.assertIn(note, mail[mail.index("-m") + 1])
        self.assertEqual(mail[mail.index("--dedup") + 1],
                         f"marble-quota-{ROOT}-opencode-deepseek-v4.1-flash-free")

    def test_every_provider_exhausted_ends_the_model_work(self):
        self.ledger.replacement = None
        self.call()
        self.assertIsNone(self.ledger.used)
        update = self.root_update()
        self.assertEqual(self.metadata(update, "marble.failure"), "no-free-model")
        self.assertIsNone(self.metadata(update, "marble.model"))
        self.assertIsNone(self.recovery()["replacement"])
        self.assertIn("No free model is left", [c for c in self.updates() if ROOT in c][0][-1])
        ended = [c for c in self.calls if c[:3] == ("gc", "session", "close")]
        # the session was closed here, and end_model_work then ends the pass
        self.assertEqual(self.sessions, ["ses_stuck"])
        self.assertEqual(ended[0][3], "ses_stuck")
        mail = [c for c in self.calls if c[:3] == ("gc", "mail", "send")][0]
        self.assertEqual(mail[mail.index("-s") + 1],
                         f"[silent] Marble: pass {ROOT} has no free model left")

    def test_a_failed_model_write_still_closes_the_session_and_says_so(self):
        self.ledger.raise_on_use = "read-only file system"
        self.call()
        self.assertEqual(self.recovery()["error"], "read-only file system")
        closed = [c for c in self.calls if c[:3] == ("gc", "session", "close")]
        self.assertEqual(closed[0][3], "ses_stuck")

    def test_the_same_session_seen_again_is_not_recovered_twice(self):
        self.root_metadata = {watch.RECOVERY_META_KEY: json.dumps(
            {"step": STEP["id"], "session": "ses_stuck", "model": STUCK,
             "replacement": REPLACEMENT})}
        self.assertIn(f"already moved off {STUCK}", self.call())
        self.assertEqual(self.ledger.recorded, [])
        self.assertIsNone(self.ledger.used)

    def test_a_new_session_on_the_new_model_is_a_new_stall(self):
        self.root_metadata = {watch.RECOVERY_META_KEY: json.dumps(
            {"step": STEP["id"], "session": "ses_old", "model": STUCK,
             "replacement": "nvidia/nvidia/nemotron-3-ultra-550b-a55b"})}
        self.model_file.write_text(REPLACEMENT + "\n")
        self.call()
        self.assertEqual(self.ledger.recorded[0][:2], ("omniroute", REPLACEMENT))
        self.assertEqual(self.ledger.used, REPLACEMENT)


class MainTest(unittest.TestCase):
    """main() moves a quiet step that peeks as a quota retry, before any nudge."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.started = (datetime.now(timezone.utc) - timedelta(minutes=4))
        self.step = {"id": "ma-step1", "status": "in_progress",
                     "started_at": self.started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "metadata": {"gc.root_bead_id": ROOT, "gc.run_target": "maintainer"}}
        self.acted = []
        self.nudged = []
        self.moved = []
        self.calls = []

        def fake_run(*args, timeout=90):
            self.calls.append(args)
            if args[:3] == ("gc", "ready", "--status"):
                return json.dumps([self.step])
            if args[:2] == ("gc", "ready"):
                return "[]"
            if args[:3] == ("gc", "bd", "show"):
                return json.dumps({"id": ROOT, "status": "in_progress", "metadata": {}})
            return ""

        patches = [
            patch.object(watch, "run", side_effect=fake_run),
            patch.object(watch, "last_write", return_value=None),
            patch.object(watch, "sessions", return_value=["ses_stuck"]),
            patch.object(watch, "quota_stuck", return_value=("ses_stuck", LINE)),
            patch.object(watch, "recover_quota",
                         side_effect=lambda *a: self.moved.append(a) or "moved"),
            patch.object(watch, "nudge", side_effect=lambda *a: self.nudged.append(a) or "nudged"),
            patch.object(watch, "end_model_work", return_value="ended"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_a_quiet_quota_retry_is_moved_not_nudged(self):
        self.assertEqual(watch.main(), 0)
        self.assertEqual(self.nudged, [])
        self.assertEqual(len(self.moved), 1)
        self.assertEqual(self.moved[0][1], ROOT)
        self.assertEqual(self.moved[0][4:], ("ses_stuck", LINE))

    def test_a_short_quiet_spell_is_left_alone(self):
        self.step["started_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)
                                   ).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(watch.main(), 0)
        self.assertEqual(self.moved, [])
        self.assertEqual(self.nudged, [])

    def test_a_finished_recovery_restarts_the_quiet_clock(self):
        self.step["metadata"][watch.RECOVERED_AT_KEY] = datetime.now(timezone.utc
                                                                      ).isoformat(timespec="seconds")
        self.assertEqual(watch.main(), 0)
        self.assertEqual(self.moved, [])
        self.assertEqual(self.nudged, [])


if __name__ == "__main__":
    unittest.main()
