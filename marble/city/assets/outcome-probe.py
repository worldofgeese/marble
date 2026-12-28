"""Non-delivering diagnostic of installed routing and consumer evidence rules."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
from marble_core.adapters.gc_mail import GcMailNotifier
from marble_core.domain.attention import pass_exception
from marble_core.domain.incidents import consumer
from marble_core.ports.notify import Notice


def capture() -> dict[str, str]:
    results = {}
    with TemporaryDirectory() as directory:
        def transport(*args, **kwargs):
            raise AssertionError('diagnostic tried to send')

        class LocalCapture(GcMailNotifier):
            def _deliver(self, notice):
                results[notice.dedup] = 'interrupt'
                return ''

        sink = LocalCapture(outbox=Path(directory) / 'outbox', runner=transport)
        for key, kind in [('attempt', 'pass-report'), ('quota', 'quota'), ('stop-self', 'self-request'),
                          ('weekly', 'weekly'), ('owner-answer', 'owner-reply'), ('unknown-alert', 'unknown'),
                          ('broken-undo', 'undo-failed'), ('monitor-down', 'monitoring_lost'),
                          ('data-risk', 'data_integrity'), ('owner-only', 'owner_only')]:
            if key in ('broken-undo', 'monitor-down', 'data-risk', 'owner-only'):
                metadata = {'marble.undo': kind} if key == 'broken-undo' else {'marble.' + kind: True}
                kind = 'exception' if pass_exception({}, [{'metadata': metadata}], set()) else 'pass-report'
            sink.send(Notice('synthetic', 'diagnostic only', True, key, kind))
        for file in (Path(directory) / 'attention').glob('*.jsonl'):
            for row in file.read_text().splitlines():
                results[json.loads(row)['key']] = 'record'
    pair = dict(level='consumer', source='fixture', workspace=True, outcome='working',
                request_id='test', reply_to='test', responder='joshu')
    for key, change in [('joshu-fallback', {'responder': 'other'}), ('joshu-workspace', {'workspace': False}),
                        ('joshu-pair', {})]:
        results[key] = consumer('joshu-tincan', pair | change)
    return results


if __name__ == '__main__':
    print(json.dumps(capture(), sort_keys=True))
