import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.conversation import ConversationStore
from acma.event_runtime import EventRuntime
from acma.qq_pull import QqPull


POWERSHELL = shutil.which('powershell.exe') or shutil.which('pwsh')


@unittest.skipUnless(POWERSHELL, 'PowerShell required for the guest outbox contract')
class PullContractTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ledger = self.root / 'ACMA-QQ-Signal'
        self.ledger.mkdir()
        self.runtime = EventRuntime(ConversationStore(self.root / 'host'))

    def run_guest(self, script):
        script = '[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)\n' + script
        command = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        return subprocess.run([POWERSHELL, '-NoProfile', '-NonInteractive', '-EncodedCommand', command],
                              env={**os.environ, 'LOCALAPPDATA': str(self.root)},
                              capture_output=True, encoding='utf-8', check=True, timeout=25).stdout

    def rows(self, channel, rows):
        path = self.ledger / (channel + '-outbox.jsonl')
        path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')

    @staticmethod
    def signal(channel, index):
        source = f'{channel}:{index}'
        return {'kind': 'signal', 'channel': channel, 'id': source + ':row', 'source_id': source,
                'payload': {'text': f'通知 {index}'}}

    def test_earliest_unconfirmed_survives_a_large_acknowledged_tail(self):
        first = self.signal('toast', 0)
        rest = [self.signal('toast', i) for i in range(1, 451)]
        self.rows('toast', [first, *rest, {'kind': 'sent', 'ids': [row['source_id'] for row in rest]}])
        result = QqPull(self.runtime, self.run_guest).once()
        self.assertEqual([row['source_id'] for row in result['results']], [first['source_id']])
        restarted = EventRuntime(ConversationStore(self.root / 'host'))
        self.assertEqual(QqPull(restarted, self.run_guest).once()['pending'], 0)

    def test_bounded_batches_and_interrupted_ack_replay(self):
        self.rows('uia', [self.signal('uia', i) for i in range(52)])

        def interrupted(script):
            if 'Add-Content' in script:
                raise TimeoutError('simulated lost outbox acknowledgement')
            return self.run_guest(script)

        with self.assertRaises(TimeoutError):
            QqPull(self.runtime, interrupted).once()
        restarted = EventRuntime(ConversationStore(self.root / 'host'))
        result = QqPull(restarted, self.run_guest).once()
        self.assertEqual((result['accepted'], result['duplicate']), (0, 50))
        result = QqPull(restarted, self.run_guest).once()
        self.assertEqual((result['accepted'], result['duplicate']), (2, 0))

    def test_conflict_is_not_acknowledged_and_does_not_block_other_channel(self):
        existing = self.signal('toast', 1)
        self.runtime.qq.ingest([existing])
        conflicting = {**existing, 'payload': {'text': 'changed'}}
        self.rows('toast', [conflicting])
        self.rows('uia', [self.signal('uia', 2)])
        result = QqPull(self.runtime, self.run_guest).once()
        self.assertEqual((result['accepted'], result['rejected']), (1, 1))
        self.assertEqual(QqPull(self.runtime, self.run_guest).read()['pending'][0]['payload'], {'text': 'changed'})

    def test_multibyte_payload_keeps_next_row_for_the_next_pull(self):
        rows = [self.signal('toast', i) for i in range(3)]
        for row in rows:
            row['payload'] = {'text': '汉' * 11000}
        self.rows('toast', rows)
        pull = QqPull(self.runtime, self.run_guest)
        for row in rows:
            result = pull.once()
            self.assertEqual([item['source_id'] for item in result['results']], [row['source_id']])
        self.assertEqual(pull.once()['pending'], 0)
