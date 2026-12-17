"""QQ 双通道信号接入 event_runtime：身份迁移、去重、OR 合并与代次 ACK。

不启动客户机、不调用模型；HTTP 部分只绑回环。
"""
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.conversation import ConversationStore  # noqa: E402
from acma.event_runtime import EventRuntime  # noqa: E402
from acma.qq_signals import QqSignalError, identity_enforced, migrate_identity  # noqa: E402

LEGACY = '''
CREATE TABLE event_inbox(
  id TEXT PRIMARY KEY,generation TEXT NOT NULL,type TEXT NOT NULL,task_id TEXT,
  source TEXT NOT NULL,source_id TEXT NOT NULL,causation_id TEXT,received TEXT NOT NULL,
  priority INTEGER NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,lease_until REAL,
  owner TEXT,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,expires REAL,
  UNIQUE(generation,source,source_id),FOREIGN KEY(task_id) REFERENCES tasks(id));
CREATE INDEX inbox_ready ON event_inbox(generation,state,priority,received);
'''


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.history = ConversationStore(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def legacy_db(self, rows=()):
        with self.history.db() as db:
            db.executescript('DROP TABLE IF EXISTS event_inbox;' + LEGACY)
            for index, (source, source_id, generation, payload) in enumerate(rows):
                db.execute(
                    'INSERT INTO event_inbox(id,generation,type,task_id,source,source_id,causation_id,received,'
                    'priority,payload,state,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)',
                    (f'legacy-{index}', generation, 'web.message', None, source, source_id, None,
                     f'2026-11-21T10:00:0{index}+00:00', 10, json.dumps(payload), 'received'))
        return self.history.path


class MigrationTests(Harness):
    def query(self, path, sql, params=()):
        conn = sqlite3.connect(path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def enforced(self, path):
        conn = sqlite3.connect(path)
        try:
            return identity_enforced(conn)
        finally:
            conn.close()

    def test_fresh_schema_is_identity_scoped(self):
        runtime = EventRuntime(self.history)
        self.assertTrue(self.enforced(self.history.path))
        self.assertTrue(runtime.identity_migration['changed'])
        self.assertEqual(runtime.identity_migration['duplicates'], [])

    def test_legacy_schema_migrates_without_losing_rows(self):
        path = self.legacy_db([('web_gui', 'a', 'g1', {'text': '一'}), ('web_gui', 'b', 'g1', {'text': '二'})])
        report = migrate_identity(path)
        self.assertTrue(report['changed'])
        self.assertEqual(report['rows'], 2)
        self.assertTrue(self.enforced(path))
        self.assertEqual(self.query(path, 'SELECT COUNT(*) FROM event_inbox')[0][0], 2)
        self.assertEqual(self.query(path, "SELECT payload FROM event_inbox WHERE id='legacy-1'")[0][0],
                         json.dumps({'text': '二'}))

    def test_conflicting_identities_block_migration(self):
        path = self.legacy_db([('web_gui', 'same', 'g1', {'text': '一'}),
                               ('web_gui', 'same', 'g2', {'text': '二'})])
        with self.assertRaises(QqSignalError):
            migrate_identity(path)
        self.assertFalse(self.enforced(path))
        self.assertEqual(self.query(path, 'SELECT COUNT(*) FROM event_inbox')[0][0], 2)

    def test_migration_is_idempotent(self):
        path = self.legacy_db([('web_gui', 'a', 'g1', {'text': '一'})])
        migrate_identity(path)
        second = migrate_identity(path)
        self.assertFalse(second['changed'])


class SignalTests(Harness):
    def setUp(self):
        super().setUp()
        self.runtime = EventRuntime(self.history)
        self.qq = self.runtime.qq

    def toast(self, source_id='QQ|101|2026-11-21T19:17:59', text='W1'):
        return {'channel': 'toast', 'source_id': source_id,
                'payload': {'aumid': 'QQ', 'notification_id': source_id.split('|')[1], 'text': text}}

    def uia(self, source_id='uia:9028:19:21:40', text='W2'):
        return {'channel': 'uia', 'source_id': source_id,
                'payload': {'window': 'QQ', 'text': text, 'bucket': source_id.rsplit(':', 1)[-1]}}

    def test_ingest_is_idempotent_across_generations(self):
        first = self.qq.ingest([self.toast()])
        self.assertEqual((first['accepted'], first['duplicate']), (1, 0))
        again = self.qq.ingest([self.toast()])
        self.assertEqual((again['accepted'], again['duplicate']), (0, 1))
        self.assertEqual(again['generation'], first['generation'])
        with self.history.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM event_inbox WHERE source='qq'").fetchone()[0], 1)

    def test_same_source_id_cannot_change_content(self):
        self.qq.ingest([self.toast()])
        with self.assertRaises(QqSignalError):
            self.qq.ingest([self.toast(text='篡改')])

    def test_channels_are_or_combined(self):
        self.qq.ingest([self.toast()])
        state = self.qq.ingest([self.uia()])
        self.assertTrue(state['pending'])
        self.assertEqual(state['generation'], 2)
        self.assertEqual(state['channels'], ['toast', 'uia'])
        self.assertEqual(self.qq.state()['signals'], ['toast', 'uia'])

    def test_stale_ack_keeps_pending(self):
        self.qq.ingest([self.toast()])
        second = self.qq.ingest([self.uia()])
        kept = self.qq.ack(second['generation'] - 1)
        self.assertEqual(kept['state'], 'kept')
        self.assertTrue(self.qq.state()['pending'])
        cleared = self.qq.ack(second['generation'])
        self.assertEqual(cleared['state'], 'cleared')
        self.assertFalse(self.qq.state()['pending'])

    def test_ack_marks_signal_rows_handled(self):
        self.qq.ingest([self.toast()])
        self.qq.ack(self.qq.state()['generation'])
        with self.history.db() as db:
            states = {r[0] for r in db.execute("SELECT state FROM event_inbox WHERE type='qq.signal'")}
        self.assertEqual(states, {'handled'})

    def test_dispatcher_claim_never_returns_signals(self):
        self.qq.ingest([self.toast(), self.uia()])
        self.assertIsNone(self.runtime.claim('test-owner'))
        task = self.runtime.receive('普通目标', [], None, '普通目标')
        claimed = self.runtime.claim('test-owner')
        self.assertEqual(claimed['task_id'], task)
        self.assertEqual(claimed['type'], 'web.message')

    def test_replay_after_restart_is_duplicate_only(self):
        self.qq.ingest([self.toast()])
        self.qq.ack(1)
        runtime = EventRuntime(self.history)
        replay = runtime.qq.ingest([self.toast()])
        self.assertEqual((replay['accepted'], replay['duplicate']), (0, 1))
        self.assertEqual(runtime.qq.state()['generation'], 1)
        self.assertFalse(runtime.qq.state()['pending'])

    def test_unknown_channel_rejected(self):
        with self.assertRaises(QqSignalError):
            self.qq.ingest([{'channel': 'network', 'source_id': 'x', 'payload': {}}])


class HttpTests(Harness):
    def setUp(self):
        super().setUp()
        from acma.qq_ingest import serve
        self.server = serve('127.0.0.1', 0, Path(self.tmp.name), token='t' * 40)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def post(self, path, body, token='t' * 40):
        request = urllib.request.Request(
            f'http://127.0.0.1:{self.port}{path}', data=json.dumps(body).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'})
        with urllib.request.urlopen(request, timeout=10) as reply:
            return json.loads(reply.read())

    def test_round_trip_and_duplicate(self):
        event = {'channel': 'toast', 'source_id': 'QQ|900|2026-11-21T20:00:00', 'payload': {'text': 'HTTP'}}
        first = self.post('/api/qq/signals', {'events': [event]})
        self.assertEqual((first['accepted'], first['duplicate']), (1, 0))
        second = self.post('/api/qq/signals', {'events': [event]})
        self.assertEqual((second['accepted'], second['duplicate']), (0, 1))
        state = json.loads(urllib.request.urlopen(urllib.request.Request(
            f'http://127.0.0.1:{self.port}/api/qq/state',
            headers={'Authorization': 'Bearer ' + 't' * 40}), timeout=10).read())
        self.assertTrue(state['pending'])

    def test_bad_token_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.post('/api/qq/signals', {'events': []}, token='x' * 40)
        self.assertEqual(caught.exception.code, 401)


if __name__ == '__main__':
    unittest.main()
