"""SAMG-1b：唯一决策权租约（SQLite + fencing token）的确定性验证，零模型调用。"""
import json
import subprocess
import textwrap
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.conversation import ConversationStore  # noqa: E402
from acma.model_loop import ModelLoopLease  # noqa: E402

WORKER = '''
import json, sys, time
sys.path.insert(0, r"{src}")
from pathlib import Path
from acma.conversation import ConversationStore
from acma.model_loop import ModelLoopLease
lease = ModelLoopLease(ConversationStore(Path(r"{base}")))
grant = lease.acquire("proc-" + sys.argv[1], "task-" + sys.argv[1])
print(json.dumps(grant))
time.sleep(float(sys.argv[2]))
if grant.get("acquired"):
    lease.release(grant["fencing_token"])
'''


class ExitEvidenceTests(unittest.TestCase):
    """Win32 证据判定：只接受明确的退出；拒绝/失败/非法 PID 一律 unknown。"""

    def setUp(self):
        from acma.model_loop import exited_process_evidence
        self.evidence = exited_process_evidence

    def test_invalid_pid_is_unknown(self):
        for value in (0, -1, 2 ** 40, None, '123', True):
            self.assertEqual(self.evidence(value), 'unknown', value)

    def test_access_denied_is_unknown(self):
        import ctypes
        class Kernel:
            def __init__(self):
                self.closed = 0
            class _Open:
                argtypes = None
                restype = None
                def __call__(self, *args):
                    ctypes.set_last_error(5)
                    return 0
            OpenProcess = _Open()
            class _Get:
                argtypes = None
                restype = None
                def __call__(self, *args):
                    return 0
            GetExitCodeProcess = _Get()
            class _Close:
                argtypes = None
                restype = None
                def __call__(self, *args):
                    return 1
            CloseHandle = _Close()
        self.assertEqual(self.evidence(424242, kernel_factory=Kernel), 'unknown')

    def test_getexitcode_failure_is_unknown(self):
        class Handle(int):
            pass
        class Kernel:
            class _Open:
                argtypes = None
                restype = None
                def __call__(self, *args):
                    return Handle(1234)
            OpenProcess = _Open()
            class _Get:
                argtypes = None
                restype = None
                def __call__(self, *args):
                    return 0
            GetExitCodeProcess = _Get()
            class _Close:
                argtypes = None
                restype = None
                def __call__(self, *args):
                    return 1
            CloseHandle = _Close()
        self.assertEqual(self.evidence(424243, kernel_factory=Kernel), 'unknown')


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.history = ConversationStore(self.base)
        self.lease = ModelLoopLease(self.history, instance_id='test-instance')

    def tearDown(self):
        self.tmp.cleanup()

    def test_two_threads_race_and_only_one_wins(self):
        results = []
        lock = threading.Lock()

        def worker(name):
            grant = ModelLoopLease(self.history).acquire(name, 'task-' + name)
            with lock:
                results.append(grant)

        threads = [threading.Thread(target=worker, args=(f't{i}',)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(1 for r in results if r['acquired']), 1, results)

    def test_held_lease_from_exited_process_is_recovered_on_startup(self):
        """旧进程已退出 + 已过期 + 底层 held：startup 单事务回收为 free 并留审计。"""
        script = textwrap.dedent("""
            import json, os, sys
            sys.path.insert(0, {src!r})
            from pathlib import Path
            from acma.conversation import ConversationStore
            from acma.model_loop import ModelLoopLease
            store = ConversationStore(Path({base!r}))
            lease = ModelLoopLease(store, instance_id="dead-instance")
            grant = lease.acquire("dead-loop", "task-dead")
            print(json.dumps(dict(pid=os.getpid(), grant=grant)))
        """).format(src=str(ROOT / "src"), base=str(self.base))
        path = self.base / 'worker_held.py'
        path.write_text(script, encoding='utf-8')
        done = subprocess.run([sys.executable, str(path)], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-500:])
        payload = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertTrue(payload['grant'].get('acquired'), payload)
        with self.history.db() as db:
            db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1',
                       (time.time() - 30,))
            row = dict(db.execute('SELECT * FROM model_loop_lease WHERE id=1').fetchone())
        self.assertEqual(row['state'], 'held', row)
        self.assertEqual(int(row['process_id']), int(payload['pid']), row)
        fresh = ModelLoopLease(self.history, instance_id='restart-instance')
        outcome = fresh.recover_on_startup(unknown_actions=0)
        with self.history.db() as db:
            after = dict(db.execute('SELECT * FROM model_loop_lease WHERE id=1').fetchone())
        with self.history.db() as db:
            audit = db.execute("SELECT COUNT(*) FROM model_loop_events "
                               "WHERE kind='recovered_held'").fetchone()[0]
            runs = (db.execute('SELECT COUNT(*) FROM task_runs').fetchone()[0]
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                  "AND name='task_runs'").fetchone() else 0)
        self.assertTrue(outcome.get('recovered'), outcome)
        self.assertEqual(after['state'], 'free', outcome)
        self.assertIsNone(after['owner_id'], after)
        self.assertTrue(audit, '缺少 recovered_held 审计')
        self.assertEqual(runs, 0, '不得启动 run')

    def test_two_processes_race_and_only_one_wins(self):
        script = WORKER.format(src=str(ROOT / 'src'), base=str(self.base))
        path = self.base / 'worker.py'
        path.write_text(script, encoding='utf-8')
        procs = [subprocess.Popen([sys.executable, str(path), str(i), '1.5'],
                                  stdout=subprocess.PIPE, text=True) for i in range(2)]
        grants = []
        for proc in procs:
            line = proc.stdout.readline()
            grants.append(json.loads(line))
        for proc in procs:
            proc.wait(timeout=10)
            proc.stdout.close()
        self.assertEqual(sum(1 for g in grants if g.get('acquired')), 1, grants)


    def test_held_from_live_process_is_not_recovered(self):
        """同进程存活：即使过期也不回收。"""
        self.lease.acquire('loop-live', 'task-live')
        with self.history.db() as db:
            db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1',
                       (time.time() - 30,))
        fresh = ModelLoopLease(self.history, instance_id='restart-instance')
        outcome = fresh.recover_on_startup(unknown_actions=0)
        self.assertFalse(outcome.get('recovered'), outcome)
        self.assertIn(outcome.get('reason'), {'holder_alive', 'no_pid'}, outcome)

    def test_held_not_expired_is_not_recovered(self):
        self.lease.acquire('loop-fresh', 'task-fresh')
        fresh = ModelLoopLease(self.history, instance_id='restart-instance')
        outcome = fresh.recover_on_startup(unknown_actions=0)
        self.assertEqual(outcome.get('reason'), 'held_not_expired', outcome)

    def test_held_with_unknown_actions_is_not_recovered(self):
        self.lease.acquire('loop-u', 'task-u')
        with self.history.db() as db:
            db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1',
                       (time.time() - 30,))
        fresh = ModelLoopLease(self.history, instance_id='restart-instance')
        outcome = fresh.recover_on_startup(unknown_actions=2)
        self.assertEqual(outcome.get('reason'),
                         'unknown_actions_require_reconciliation', outcome)


    def test_invalid_or_infinite_expiry_is_not_recovered(self):
        self.lease.acquire('loop-bad', 'task-bad')
        for value in ('not-a-number', float('inf'), float('nan')):
            with self.subTest(expiry=value):
                with self.history.db() as db:
                    db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1',
                               (value,))
                fresh = ModelLoopLease(self.history, instance_id='restart-instance')
                outcome = fresh.recover_on_startup(unknown_actions=0)
                self.assertFalse(outcome.get('recovered'), outcome)
                with self.history.db() as db:
                    self.assertEqual(dict(db.execute(
                        'SELECT state FROM model_loop_lease WHERE id=1').fetchone())['state'],
                        'held')

    def test_recovery_serializes_new_lease_acquire(self):
        """恢复持有 BEGIN IMMEDIATE 期间，第二个真实连接必须拿到 database is locked。"""
        import sqlite3
        from unittest import mock
        import acma.model_loop as ml
        from tests.test_console_startup_recovery import seed_held_lease

        payload, before = seed_held_lease(self.base)
        self.assertEqual(before['state'], 'held', before)
        old_token = int(before['fencing_token'])
        probe = {'called': 0, 'locked': None, 'error': None}
        real = ml.exited_process_evidence

        def wrapped(pid, kernel_factory=None):
            value = real(pid, kernel_factory)
            probe['called'] += 1
            probe['value'] = value
            if probe['called'] == 1:
                connection = sqlite3.connect(str(self.history.path), timeout=0)
                try:
                    connection.execute('BEGIN IMMEDIATE')
                    probe['locked'] = False
                except sqlite3.OperationalError as error:
                    probe['locked'] = 'locked' in str(error).lower()
                    probe['error'] = str(error)[:120]
                finally:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                    connection.close()
            return value

        with mock.patch.object(ml, 'exited_process_evidence', wrapped):
            fresh = ModelLoopLease(self.history, instance_id='restart-instance')
            outcome = fresh.recover_on_startup(unknown_actions=0)
        self.assertTrue(probe['called'], probe)
        self.assertEqual(probe.get('value'), 'exited', probe)
        self.assertTrue(probe['locked'], probe)
        self.assertTrue(outcome.get('recovered'), outcome)
        new = fresh.acquire('loop-new', 'task-new')
        self.assertTrue(new['acquired'], new)
        self.assertGreater(int(new['fencing_token']), old_token, (new, old_token))
        old_release = fresh.release(old_token)
        self.assertFalse(old_release.get('released', old_release.get('ok', False)), old_release)
        status = fresh.status()
        self.assertEqual(status['owner_id'], 'loop-new')
        self.assertEqual(int(status['fencing_token']), int(new['fencing_token']))
        again = ModelLoopLease(self.history, instance_id='restart-2').recover_on_startup(
            unknown_actions=0)
        self.assertFalse(again.get('recovered'), again)
        with self.history.db() as db:
            kinds = [row[0] for row in db.execute(
                'SELECT kind FROM model_loop_events ORDER BY seq')]
        counts = {}
        for kind in kinds:
            counts[kind] = counts.get(kind, 0) + 1
        self.assertEqual(counts.get('recovered_held'), 1, counts)
        self.assertGreaterEqual(counts.get('acquired', 0), 2, counts)
    def test_expired_lease_requires_recovery_instead_of_auto_preemption(self):
        grant = self.lease.acquire('loop-1', 'task-a')
        self.assertTrue(grant['acquired'])
        with self.history.db() as db:
            db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1', (time.time() - 1,))
        second = self.lease.acquire('loop-2', 'task-b')
        self.assertFalse(second['acquired'])
        self.assertEqual(second['reason'], 'stale_requires_recovery')
        self.assertEqual(self.lease.status()['state'], 'stale')
        # 旧主体仍存活时不允许回收
        blocked = self.lease.recover_stale()
        self.assertFalse(blocked['recovered'])
        self.assertEqual(self.lease.status()['state'], 'stale')

    def test_old_token_cannot_release_or_modify_new_holder(self):
        first = self.lease.acquire('loop-1', 'task-a')
        with self.history.db() as db:
            db.execute("UPDATE model_loop_lease SET owner_id=NULL,expires_at=NULL,state='free' WHERE id=1")
        second = self.lease.acquire('loop-2', 'task-b')
        self.assertGreater(second['fencing_token'], first['fencing_token'])
        self.assertFalse(self.lease.release(first['fencing_token'])['released'])
        self.assertFalse(self.lease.set_goal(first['fencing_token'], 'task-x')['ok'])
        self.assertFalse(self.lease.check(first['fencing_token']))
        self.assertTrue(self.lease.check(second['fencing_token']))
        self.assertEqual(self.lease.status()['active_goal_id'], 'task-b')

    def test_goal_can_change_without_changing_the_owner(self):
        grant = self.lease.acquire('loop-1', 'task-a')
        switched = self.lease.set_goal(grant['fencing_token'], 'task-b')
        self.assertTrue(switched['ok'])
        status = self.lease.status()
        self.assertEqual(status['owner_id'], 'loop-1')
        self.assertEqual(status['fencing_token'], grant['fencing_token'])
        self.assertEqual(status['active_goal_id'], 'task-b')

    def test_heartbeat_extends_and_keeps_ownership(self):
        grant = self.lease.acquire('loop-1')
        original = self.lease.status()['expires_at']
        time.sleep(0.05)
        self.assertTrue(self.lease.heartbeat(grant['fencing_token'])['ok'])
        self.assertGreater(self.lease.status()['expires_at'], original)

    def test_release_frees_the_loop(self):
        grant = self.lease.acquire('loop-1')
        self.assertTrue(self.lease.release(grant['fencing_token'])['released'])
        self.assertEqual(self.lease.status()['state'], 'free')
        self.assertTrue(self.lease.acquire('loop-2')['acquired'])

    def test_external_events_do_not_need_the_lease(self):
        grant = self.lease.acquire('loop-1')
        from acma.event_runtime import EventRuntime
        runtime = EventRuntime(self.history)
        event = runtime.emit('qq.signal', None, {'text': '外部消息'}, 'qq:1')
        self.assertTrue(event)
        self.assertTrue(self.lease.check(grant['fencing_token']), '外部事件不应影响决策权')

    def test_restart_sees_stale_lease_and_does_not_replay(self):
        grant = self.lease.acquire('loop-1')
        with self.history.db() as db:
            db.execute('UPDATE model_loop_lease SET expires_at=? WHERE id=1', (time.time() - 1,))
        fresh = ModelLoopLease(self.history, instance_id='after-restart')
        status = fresh.status()
        self.assertEqual(status['owner_id'], 'loop-1')
        self.assertTrue(status['expired'])
        self.assertFalse(fresh.acquire('loop-2')['acquired'])
        self.assertTrue(grant['fencing_token'])


if __name__ == '__main__':
    unittest.main()
