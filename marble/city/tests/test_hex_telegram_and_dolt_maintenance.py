"""Unit tests for hexagonal TelegramHttpAdapter, Dolt compaction, and rebuild-local-images guard."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ASSETS = Path(__file__).resolve().parents[1] / "assets"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))

from marble_core.adapters.fakes import FakeRemotePeer  # noqa: E402
from marble_core.adapters.telegram import TelegramHttpAdapter  # noqa: E402
from marble_core.app.dolt_maintenance import run_dolt_compaction  # noqa: E402
from marble_core.domain.dolt_maintenance import CompactPreview, parse_compact_preview, should_compact  # noqa: E402
from marble_core.ports.shell import CommandResult  # noqa: E402
from marble_core.ports.telegram import TelegramTransientError  # noqa: E402


class _FakeResp:
    def __init__(self, body: dict):
        self._buf = json.dumps(body).encode("utf-8")

    def read(self):
        return self._buf

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestTelegramHttpAdapter(unittest.TestCase):
    def test_retries_once_on_connection_reset_and_succeeds(self):
        calls = []

        def opener(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise ConnectionResetError(104, "Connection reset by peer")
            return _FakeResp({"ok": True, "result": []})

        adapter = TelegramHttpAdapter("tok", max_attempts=2, retry_delay_s=0.0, opener=opener)
        res = adapter.call("getUpdates", {"offset": 1})
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 2)

    def test_raises_transient_error_after_exhausted_retries(self):
        def opener(req, timeout=None):
            raise ConnectionResetError(104, "Connection reset by peer")

        adapter = TelegramHttpAdapter("tok", max_attempts=2, retry_delay_s=0.0, opener=opener)
        with self.assertRaises(TelegramTransientError):
            adapter.call("getUpdates", {"offset": 1})



    def test_a_telegram_5xx_is_transient_and_a_4xx_stays_loud(self):
        import urllib.error

        def failing(code):
            def opener(req, timeout):
                raise urllib.error.HTTPError(req.full_url, code, "Bad Gateway", {}, None)
            return opener
        adapter = TelegramHttpAdapter("tok", max_attempts=2, retry_delay_s=0.0, opener=failing(502))
        with self.assertRaises(TelegramTransientError):
            adapter.call("getUpdates", {})
        adapter = TelegramHttpAdapter("tok", max_attempts=2, retry_delay_s=0.0, opener=failing(401))
        with self.assertRaises(urllib.error.HTTPError):
            adapter.call("getUpdates", {})
        calls = []

        def counting(req, timeout):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)
        adapter = TelegramHttpAdapter("tok", max_attempts=2, retry_delay_s=0.0, opener=counting)
        with self.assertRaises(TelegramTransientError):
            adapter.call("sendMessage", {"chat_id": 1, "text": "hi"})
        self.assertEqual(len(calls), 1)  # a send is not repeated after a 502

    def test_telegram_inbox_exits_zero_on_transient_error(self):
        import importlib.util
        from unittest import mock

        spec = importlib.util.spec_from_file_location("telegram_inbox_hex_test", ASSETS / "telegram-inbox.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with (
            mock.patch.object(mod, "deadline"),
            mock.patch.object(mod, "_read_secret", return_value="fake-token"),
            mock.patch.object(mod, "load_offset", return_value=0),
            mock.patch.object(mod, "tg_call", side_effect=TelegramTransientError("reset")),
        ):
            self.assertEqual(mod.main(), 0)


class TestDoltMaintenance(unittest.TestCase):
    def test_parse_compact_preview(self):
        sample = (
            "DRY RUN — Compact preview\n\n"
            "  Total commits:  14858\n"
            "  Old (>7 days): 7188 (would be squashed into 1)\n"
            "  Recent:         7670 (preserved)\n"
        )
        p = parse_compact_preview(sample)
        self.assertEqual(p, CompactPreview(total_commits=14858, old_commits=7188))
        self.assertTrue(should_compact(p, min_old_commits=500))
        self.assertFalse(should_compact(CompactPreview(500, 100), min_old_commits=500))

    def test_run_dolt_compaction_skips_when_below_threshold(self):
        peer = FakeRemotePeer({
            ("local", "cd /tmp/city && bd compact --days 7 --dry-run"): CommandResult(
                0, "Total commits: 300\nOld (>7 days): 10\n", ""
            ),
        })
        res = run_dolt_compaction(peer, city_dir="/tmp/city", days=7, min_old_commits=500)
        self.assertFalse(res.compacted)
        self.assertEqual(res.detail, "below threshold")
        self.assertEqual(len(peer.calls), 1)

    def test_run_dolt_compaction_runs_force_when_above_threshold(self):
        peer = FakeRemotePeer({
            ("local", "cd /tmp/city && bd compact --days 7 --dry-run"): CommandResult(
                0, "Total commits: 14858\nOld (>7 days): 7188\n", ""
            ),
            ("local", "cd /tmp/city && bd compact --days 7 --force"): CommandResult(
                0, "Compacted successfully\n", ""
            ),
        })
        res = run_dolt_compaction(peer, city_dir="/tmp/city", days=7, min_old_commits=500)
        self.assertTrue(res.compacted)
        self.assertEqual(res.old_commits, 7188)
        self.assertEqual(len(peer.calls), 2)
        self.assertIn("--force", peer.calls[1][1])


class TestRebuildLocalImagesGuard(unittest.TestCase):
    def test_rebuild_script_skips_unreferenced_build_units(self):
        script = (REPO_ROOT / "rebuild-local-images.sh").read_text()
        self.assertIn('grep -qFx "Image=$name.build" "$D"/*.container', script)


if __name__ == "__main__":
    unittest.main()
