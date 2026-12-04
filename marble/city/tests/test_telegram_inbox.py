import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MOD_PATH = Path(__file__).resolve().parents[1] / "assets" / "telegram-inbox.py"
spec = importlib.util.spec_from_file_location("telegram_inbox", MOD_PATH)
inbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inbox)


class TelegramInboxTest(unittest.TestCase):
    def test_ignores_unauthorized_chat(self):
        replies = []
        filed = []
        upd = {"update_id": 10, "message": {"message_id": 1, "chat": {"id": 999999}, "text": "rm -rf /"}}
        res = inbox.process_update(
            upd, "tok",
            filer=lambda *a, **k: filed.append((a, k)) or "gcg-1",
            replier=lambda *a, **k: replies.append((a, k)),
        )
        self.assertEqual(res["ignored"], "unauthorized_chat")
        self.assertEqual(filed, [])
        self.assertEqual(replies, [])

    def test_files_text_message_and_replies_conversationally(self):
        replies = []
        filed = []
        upd = {
            "update_id": 11,
            "message": {"message_id": 42, "chat": {"id": int(inbox.CHAT_ID)}, "text": "Check mother disk space"},
        }
        res = inbox.process_update(
            upd, "tok",
            filer=lambda text, source, message_id: filed.append((text, source, message_id)) or "ma-abc12",
            replier=lambda tok, text, reply_to_message_id=None: replies.append((text, reply_to_message_id)),
        )
        self.assertEqual(res["status"], "filed")
        self.assertEqual(res["source"], "text")
        self.assertEqual(filed, [("Check mother disk space", "text", 42)])
        self.assertEqual(len(replies), 1)
        self.assertIn("ma-abc12", replies[0][0])
        self.assertEqual(replies[0][1], 42)

    def test_transcribes_voice_note_and_echoes_transcript(self):
        replies = []
        filed = []
        upd = {
            "update_id": 12,
            "message": {
                "message_id": 43,
                "chat": {"id": int(inbox.CHAT_ID)},
                "voice": {"file_id": "AwACAgIAAxk"},
            },
        }
        res = inbox.process_update(
            upd, "tok",
            downloader=lambda tok, fid: (b"OggS-fake-audio", "voice.oga"),
            transcriber=lambda raw, filename="voice.ogg": "Run topgrade on desktop and check backups",
            filer=lambda text, source, message_id: filed.append((text, source, message_id)) or "ma-v99",
            replier=lambda tok, text, reply_to_message_id=None: replies.append((text, reply_to_message_id)),
        )
        self.assertEqual(res["status"], "filed")
        self.assertEqual(res["source"], "voice")
        self.assertEqual(filed, [("Run topgrade on desktop and check backups", "voice", 43)])
        self.assertIn("Run topgrade on desktop and check backups", replies[0][0])
        self.assertIn("ma-v99", replies[0][0])

    def test_offset_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            self.assertEqual(inbox.load_offset(p), 0)
            inbox.save_offset(12345, p)
            self.assertEqual(inbox.load_offset(p), 12345)


if __name__ == "__main__":
    unittest.main()
