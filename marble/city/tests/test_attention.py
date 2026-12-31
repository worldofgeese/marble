"""Outcome tests at the mailbox seam, with no live clients or agent calls."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ASSETS = Path(__file__).resolve().parents[1] / 'assets'
sys.path.insert(0, str(ASSETS))
import tombstones
from marble_core.adapters.gc_mail import GcMailNotifier
from marble_core.domain.attention import pass_exception
from marble_core.ports.notify import Notice


class Attention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.runner = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.sink = GcMailNotifier(outbox=self.folder / 'outbox', runner=self.runner)

    def test_factory_result_in_weekly_history_not_human_mail(self):
        import runpy
        with patch('marble_core.adapters.gc_mail.OUTBOX', self.folder / 'outbox'), \
                patch('marble_core.adapters.gc_mail.GcMailNotifier', return_value=self.sink):
            notify = runpy.run_path(str(ASSETS / 'factory-notice.py'))['main']
            notify('upgraded', 'healthy', 'upgrade-1')
        self.runner.assert_not_called()
        [file] = (self.folder / 'attention').glob('*.jsonl')
        self.assertEqual(json.loads(file.read_text())['kind'], 'factory-result')

    def test_december_29_review_is_not_output_rejection(self):
        from marble_core.domain.attention import METADATA_REVIEW, tdarr_errors
        review = {"transcodeErrorReason": METADATA_REVIEW}
        for kind, count, rows, safe in [("transcode", 2, [review], True), ("health", 1, [review], True),
                                        ("transcode", 1, [review], False), ("transcode", 1, [{}], True),
                                        ("transcode", 1, [{"transcodeErrorReason": METADATA_REVIEW + "!"}], True)]:
            self.assertEqual(tdarr_errors(kind, count, rows, safe), "exception")

    def test_december_27_volume_and_restart(self):
        for i, kind in enumerate(['pass-report'] * 16 + ['quota'] * 9 + ['self-request'] * 3):
            self.assertEqual(self.sink.send(Notice('same', 'record', True, str(i), kind)), 'recorded')
        again = GcMailNotifier(outbox=self.folder / 'outbox', runner=self.runner)
        self.assertEqual(again.flush(), (0, 0))
        self.runner.assert_not_called()
        records = [json.loads(line) for f in (self.folder / 'attention').glob('*.jsonl')
                   for line in f.read_text().splitlines()]
        self.assertEqual(len(records), 28)
        self.assertEqual(again.send(Notice('same', 'urgent', True, 'new')), 'sent')
        self.runner.assert_called_once()

    def test_urgent_metadata_beats_a_quiet_pass(self):
        root = {'marble.failure': 'no-free-model'}
        for key in ('data_integrity', 'owner_only', 'monitoring_lost'):
            self.assertEqual(pass_exception(root, [{'metadata': {'marble.' + key: True}}], set()), key)
        self.assertEqual(pass_exception(root, [{'metadata': {'marble.undo': 'undo-failed'}}], set()), 'undo-failed')
        self.assertEqual(pass_exception({}, [{'metadata': {'gc.outcome': 'fail'}}], set()), 'unclassified failure')

    def test_lost_record_store_alerts_instead_of_claiming_success(self):
        with patch.object(self.sink, 'record', side_effect=OSError('no space')):
            self.assertEqual(self.sink.send(Notice('test', 'body', kind='quota')), 'sent')
        self.assertIn('Marble: operational history unavailable', self.runner.call_args.args[0])

    def test_reworded_problem_preserves_first_failed_attempt(self):
        path = self.folder / 'tombstones.json'
        files = ['marble/city/assets/shepherd.py', 'marble/city/tests/test_shepherd.py']
        first = tombstones.record_tombstone('gcg-802319', 'c1', 'Commit shepherd.py error_counts fix with proper tests',
                                            files, [], 'check failed', path=path)
        second = tombstones.record_tombstone('gcg-815095', 'c1', 'Re-land shepherd.py error_counts MESSAGE filtering',
                                             files, ['shepherd.service'], 'no adoption', path=path)
        self.assertEqual(first['problem_id'], second['problem_id'])
        self.assertEqual(second['prior_attempts'][0]['pass'], 'gcg-802319')
        self.assertIsNone(tombstones.repeat_of('Adjust model selection', files, [], [second]))
