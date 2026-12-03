"""e132：Console 真实启动回收入口集成（临时库、0 真模型/VM）。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.console_service import Console          # noqa: E402
from acma.control import Store                    # noqa: E402
from acma.conversation import ConversationStore   # noqa: E402


def seed_held_lease(base: Path):
    """真实子进程 acquire 后退出；父进程把 expires_at 改到过去（保持 held）。"""
    script = (
        'import json, os, sys\n'
        'sys.path.insert(0, %r)\n'
        'from pathlib import Path\n'
        'from acma.conversation import ConversationStore\n'
        'from acma.model_loop import ModelLoopLease\n'
        'store = ConversationStore(Path(%r))\n'
        'lease = ModelLoopLease(store, instance_id="dead-instance")\n'
        'grant = lease.acquire("dead-loop", "task-dead")\n'
        'print(json.dumps(dict(pid=os.getpid(), grant=grant)))\n'
    ) % (str(ROOT / 'src'), str(base))
    path = base / 'worker_held.py'
    path.write_text(script, encoding='utf-8')
    done = subprocess.run([sys.executable, str(path)], capture_output=True,
                          text=True, timeout=60)
    if done.returncode != 0:
        raise AssertionError(done.stderr[-800:])
    payload = json.loads(done.stdout.strip().splitlines()[-1])
    history = ConversationStore(base)
    with history.db() as db:
        db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1',
                   (time.time() - 30,))
        row = dict(db.execute('SELECT * FROM model_loop_lease WHERE id=1').fetchone())
    return payload, row


def lease_row(base: Path):
    history = ConversationStore(base)
    with history.db() as db:
        return dict(db.execute('SELECT * FROM model_loop_lease WHERE id=1').fetchone())


class ConsoleStartupRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self.tmp.name)
        self.log = ROOT / 'trash' / 'e132-console-recovery.log'
        self.log.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _console(self):
        history = ConversationStore(self.base)
        history.setting('legacy_import_disabled', value=True)
        store = Store(self.base / 'queue')
        return Console(history, store)

    def test_empty_actions_recovers_held_to_free(self):
        payload, before = seed_held_lease(self.base)
        self.assertEqual(before['state'], 'held', before)
        console = self._console()
        after = lease_row(self.base)
        with console.history.db() as db:
            audit = db.execute("SELECT COUNT(*) FROM model_loop_events "
                               "WHERE kind='recovered_held'").fetchone()[0]
        with open(self.log, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'case': 'empty', 'before': before['state'],
                                     'after': after['state'],
                                     'audit': audit}) + '\n')
        self.assertEqual(after['state'], 'free', after)
        self.assertIsNone(after['owner_id'], after)
        self.assertTrue(audit, '缺少 recovered_held 审计')

    def test_nonempty_actions_keep_held(self):
        for index, state in enumerate(('queued', 'running', 'unknown')):
            with self.subTest(state=state):
                base = self.base / state
                base.mkdir()
                payload, before = seed_held_lease(base)
                self.assertEqual(before['state'], 'held', before)
                history = ConversationStore(base)
                history.setting('legacy_import_disabled', value=True)
                store = Store(base / 'queue')
                with store.db() as db:
                    columns = [row[1] for row in db.execute('PRAGMA table_info(actions)')]
                    values = {}
                    for column in columns:
                        if column == 'state':
                            values[column] = state
                        elif column in ('id', 'action_id'):
                            values[column] = 'act-%s' % state
                        elif column in ('task_id', 'goal_id'):
                            values[column] = 'task-%s' % state
                        elif column in ('tool', 'kind'):
                            values[column] = 'noop'
                        elif column in ('arguments', 'spec', 'payload'):
                            values[column] = '{}'
                        elif column in ('created', 'time', 'submitted'):
                            values[column] = '2026-12-02T00:00:00+00:00'
                        else:
                            values[column] = ''
                    placeholders = ','.join('?' for _ in values)
                    db.execute('INSERT INTO actions(%s) VALUES(%s)'
                               % (','.join(values), placeholders), tuple(values.values()))
                Console(history, store)
                after = lease_row(base)
                with open(self.log, 'a', encoding='utf-8') as handle:
                    handle.write(json.dumps({'case': state, 'after': after['state'],
                                             'owner': after['owner_id']}) + '\n')
                self.assertEqual(after['state'], 'held', after)

    def test_action_read_error_keeps_held(self):
        payload, before = seed_held_lease(self.base)
        history = ConversationStore(self.base)
        history.setting('legacy_import_disabled', value=True)
        store = Store(self.base / 'queue')
        real_db = store.db

        class BrokenConnection:
            def __enter__(inner):
                return inner

            def __exit__(inner, *args):
                return False

            def execute(inner, *args, **kwargs):
                raise sqlite3.OperationalError('injected read failure')

        def broken():
            return BrokenConnection()

        store.db = broken
        try:
            Console(history, store)
        finally:
            store.db = real_db
        after = lease_row(self.base)
        with open(self.log, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'case': 'read_error', 'after': after['state']}) + '\n')
        self.assertEqual(after['state'], 'held', after)
