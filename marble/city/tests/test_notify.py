#!/usr/bin/env python3
"""The notifier never raises and never loses a notice: a send that fails is
kept in the outbox and the next flush sends it (architecture review
2026-12-23, candidate 1)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "assets"
sys.path.insert(0, str(ASSETS))
sys.dont_write_bytecode = True

from marble_core.adapters.gc_mail import MAX_AGE, GcMailNotifier  # noqa: E402
from marble_core.adapters.fakes import FakeNotifier  # noqa: E402
from marble_core.ports.notify import Notice  # noqa: E402


class Mailbox:
    """A gc that fails while down is set, and records what it sent."""
    def __init__(self):
        self.down, self.sent = False, []

    def __call__(self, cmd, **kw):
        if self.down == "timeout":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        if self.down:
            return subprocess.CompletedProcess(cmd, 1, "", "dolt: connection refused")
        self.sent.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")


class GcMailNotifierTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outbox = Path(tmp.name) / "state" / "notice-outbox.jsonl"
        self.gc = Mailbox()
        self.now = [1000.0]
        self.notifier = GcMailNotifier(city="/city", outbox=self.outbox, runner=self.gc,
                                       clock=lambda: self.now[0])

    def test_a_sent_notice_keeps_nothing(self):
        self.assertEqual(self.notifier.send(Notice("an undo failed", "body", True, "k1")), "sent")
        cmd = self.gc.sent[0]
        self.assertEqual(cmd[:4], ["gc", "mail", "send", "human"])
        self.assertIn("Marble: an undo failed", cmd)
        self.assertEqual(cmd[-2:], ["--dedup", "k1"])
        self.assertFalse(self.outbox.exists())

    def test_a_silent_notice_says_so(self):
        self.notifier.send(Notice("report", "b", loud=False))
        self.assertIn("[silent] Marble: report", self.gc.sent[0])
        self.assertNotIn("--dedup", self.gc.sent[0])

    def test_a_failed_send_is_kept_and_the_next_flush_sends_it(self):
        for down in (True, "timeout"):
            self.gc.down = down
            self.assertEqual(self.notifier.send(Notice(f"landed half {down}", "b", True, f"k-{down}")),
                             "queued")
        self.assertEqual(len(self.notifier.kept()), 2)
        self.assertEqual(self.notifier.flush(), (0, 2))  # still down
        self.gc.down = False
        self.assertEqual(self.notifier.flush(), (2, 0))
        self.assertEqual([c[-1] for c in self.gc.sent], ["k-True", "k-timeout"])
        self.assertEqual(self.notifier.kept(), [])
        self.assertEqual(self.notifier.flush(), (0, 0))

    def test_no_gc_at_all_is_kept_too(self):
        def missing(cmd, **kw):
            raise FileNotFoundError("gc")
        notifier = GcMailNotifier(outbox=self.outbox, runner=missing, clock=lambda: 1.0)
        self.assertEqual(notifier.send(Notice("x", "b")), "queued")
        self.assertEqual(len(notifier.kept()), 1)

    def test_a_flush_that_died_half_way_is_picked_up(self):
        self.gc.down = True
        self.notifier.send(Notice("one", "b"))
        aside = self.outbox.with_name(self.outbox.name + ".flushing")
        self.outbox.rename(aside)  # a flush moved it aside and died
        self.notifier.send(Notice("two", "b"))
        self.gc.down = False
        self.assertEqual(self.notifier.flush(), (2, 0))
        self.assertFalse(aside.exists())

    def test_an_old_notice_is_dropped_not_sent(self):
        self.gc.down = True
        self.notifier.send(Notice("stale", "b"))
        self.gc.down = False
        self.now[0] += MAX_AGE + 1
        self.assertEqual(self.notifier.flush(), (0, 0))
        self.assertEqual(self.gc.sent, [])

    def test_an_unreadable_line_does_not_block_the_rest(self):
        self.gc.down = True
        self.notifier.send(Notice("good", "b"))
        with open(self.outbox, "a") as f:
            f.write("{not json\n")
        self.gc.down = False
        self.assertEqual(self.notifier.flush(), (1, 0))


class FakeNotifierTest(unittest.TestCase):
    def test_it_records_in_order(self):
        fake = FakeNotifier()
        fake.send(Notice("a", "1"))
        fake.send(Notice("b", "2", loud=False))
        self.assertEqual([n.subject for n in fake.sent], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
