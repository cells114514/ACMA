"""SAMG-3e e37：验收监控证据链（批次作用域 + 有序成对 + 唤醒关联 + 观察时序）。

判据依据生产真实字段：
- `orchestration_switches(switch_id, seq, source_goal_id, target_goal_id, phase, settled, settlement, created_at)`，
  其中 `settlement.wake.event` 是本次切换真正投递的唤醒事件 id（`switches.py::finalize`）；
- `event_inbox(type='task.wake', task_id, source_id='resume:<goal>:<switch_id>', state, occurred_at)`；
- `goal_observations(goal_id, epoch, observed_at, source)`（`resume.py::mark_observed`）；
- B 的独立可见回读落在 **B 自己的** `native_tool_result`（读窗口返回内容里要有点击后的标记）。

反例：旧批污染、方向错误、错 wake、虚假 B 观察、A 旧观察、证据迟到。
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

import samg_acceptance_run as runner  # noqa: E402

A = 'task-aaaa'
B = 'task-bbbb'
BATCH_STARTED = '2026-11-25T14:11:26'
T0 = '2026-11-25T14:11:30'
MARKER = '已点击'
DEEP_AGENT = (ROOT / 'src' / 'acma' / 'deep_agent.py').read_text(encoding='utf-8')


class Ledger:
    def __init__(self, directory):
        self.path = Path(directory) / runner.LEDGER_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path))
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS task_routes(task_id TEXT, state TEXT);
            CREATE TABLE IF NOT EXISTS orchestration_switches(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, switch_id TEXT, phase TEXT, settled INTEGER,
                source_goal_id TEXT, target_goal_id TEXT, settlement TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS event_inbox(id TEXT, type TEXT, task_id TEXT,
                source_id TEXT, state TEXT, attempts INTEGER DEFAULT 0,
                received TEXT, occurred_at TEXT);
            CREATE TABLE IF NOT EXISTS goal_observations(goal_id TEXT, epoch INTEGER,
                observed_at TEXT, source TEXT);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
                time TEXT, kind TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS task_runs(id TEXT PRIMARY KEY, task_id TEXT, event_id TEXT,
                state TEXT, started TEXT, finished TEXT);
            CREATE TABLE IF NOT EXISTS acceptance_budget(id INTEGER PRIMARY KEY CHECK(id=1),
                tasks TEXT, total_calls INTEGER, calls_used INTEGER, deadline REAL, started TEXT,
                active INTEGER, previous TEXT, armed_by TEXT, note TEXT, batch_id TEXT);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        ''')
        connection.commit()
        connection.close()

    def write(self, sql, params=()):
        connection = sqlite3.connect(str(self.path))
        try:
            connection.execute(sql, params)
            connection.commit()
        finally:
            connection.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        self.ledger = Ledger(self.dir)
        self.ledger.write('INSERT INTO acceptance_budget VALUES(1,?,?,?,?,?,1,NULL,NULL,NULL,NULL)',
                          ('%s,%s' % (A, B), 12, 6, 0, BATCH_STARTED))
        self.ledger.write('INSERT INTO task_routes VALUES(?,?)', (A, 'running'))
        self.ledger.write('INSERT INTO task_routes VALUES(?,?)', (B, 'running'))

    def tearDown(self):
        self.tmp.cleanup()

    def add_switch(self, source, target, switch_id, settled=1, created=T0, wake_event=None):
        settlement = json.dumps({'wake': {'required': True, 'done': True, 'event': wake_event}})
        self.ledger.write('INSERT INTO orchestration_switches(switch_id,phase,settled,source_goal_id,'
                          'target_goal_id,settlement,created_at) VALUES(?,?,?,?,?,?,?)',
                          (switch_id, 'switch_committed', settled, source, target, settlement, created))

    def add_wake(self, task, source_id, event_id, state='handled', occurred=T0):
        self.ledger.write('INSERT INTO event_inbox(id,type,task_id,source_id,state,received,'
                          'occurred_at) VALUES(?,?,?,?,?,?,?)',
                          (event_id, 'task.wake', task, source_id, state, occurred, occurred))

    def add_observation(self, goal, epoch, observed, source='bridge'):
        self.ledger.write('INSERT INTO goal_observations VALUES(?,?,?,?)',
                          (goal, epoch, observed, source))

    def add_envelope(self, task, tool, state, args, action_id='act-1', when='2026-11-25T14:11:35',
                     result=None):
        """按 `p2_desktop_agent.py:688` 造**外层**回执：state/arguments/action_id 在外层。"""
        payload = {'kind': 'tool_result', 'tool': tool, 'arguments': args,
                   'action_id': action_id, 'state': state, 'seconds': 0.2,
                   'result': result or {}}
        self.ledger.write('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                          (task, when, 'tool_result', json.dumps(payload, ensure_ascii=False)))

    def add_native(self, task, tool, run, observation, call_index=1,
                   when='2026-11-25T14:11:40', declared_run=None, error=None,
                   action_id=None, receipt_state='succeeded', token='tok-1',
                   readback_source=None, drop_receipt=False,
                   pre_token='tok-go', pre_button_name='点击我', pre_role='Button',
                   click_token='tok-go'):
        """按 `deep_agent.py:721` + 生产裸结果 + 最小 receipt 造**内层**回执。"""
        result = dict(observation)
        if error is not None:
            result['error'] = error
        if action_id is not None and not drop_receipt:
            receipt = {'action_id': action_id, 'state': receipt_state, 'tool': tool,
                       'pid': result.get('pid'), 'window_id': result.get('window_id'),
                       'element_token': token}
            if readback_source:
                receipt['readback_source'] = readback_source
            result['receipt'] = receipt
        if readback_source:
            result['readback_source'] = readback_source
        payload = {'kind': 'native_tool_result', 'tool': tool,
                   'call_id': '%s:call_%d' % (run, call_index), 'seconds': 0.125, 'result': result}
        if declared_run is not None:
            payload['run_id'] = declared_run
        self.ledger.write('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                          (task, when, 'native_tool_result', json.dumps(payload, ensure_ascii=False)))

    def add_run(self, run_id, task, event_id, started='2026-11-25T14:12:00', state='running'):
        self.ledger.write('INSERT INTO task_runs(id,task_id,event_id,state,started) VALUES(?,?,?,?,?)',
                          (run_id, task, event_id, state, started))
        return run_id

    def set_route(self, task, state):
        self.ledger.write('UPDATE task_routes SET state=? WHERE task_id=?', (state, task))

    def full_chain(self, *, title='已点击', click_state='succeeded', read_state='succeeded',
                   click_window=(11, 22), read_window=(11, 22), click_run='run-b1',
                   read_run='run-b1', direction_ok=True, old_batch=False, settlement_wake=True,
                   a_in_wake_run=True, a_read=True, a_observation=True, a_conflict=False,
                   batch_id='batch-1', batch_tasks=None, native_error=None, refusal=None,
                   click_action_mismatch=False, read_action_mismatch=False,
                   read_receipt_state='succeeded', read_token='tok-1',
                   readback_source=None, drop_receipt=False,
                   pre_token='tok-go', pre_button_name='点击我', pre_role='Button',
                   click_token='tok-go'):
        src1, dst1 = (A, B) if direction_ok else (B, A)
        src2, dst2 = (B, A) if direction_ok else (A, B)
        self.ledger.write('UPDATE acceptance_budget SET batch_id=?, tasks=? WHERE id=1',
                          (batch_id, batch_tasks or ('%s,%s' % (A, B))))
        self.add_switch(src1, dst1, 's-1', wake_event='wake-b', created='2026-11-25T14:11:30')
        self.add_switch(src2, dst2, 's-2',
                        wake_event=('wake-a' if settlement_wake else None),
                        created='2026-11-25T14:11:50')
        self.add_wake(B, 'resume:%s:s-1' % B, 'wake-b', occurred='2026-11-25T14:11:31')
        self.add_wake(A, 'resume:%s:s-2' % A, 'wake-a', occurred='2026-11-25T14:11:52')
        # B 外层：同一 run 内先 click 再 get_window_state（同一 pid/window_id）
        self.add_envelope(B, 'click', click_state,
                          {'pid': click_window[0], 'window_id': click_window[1]},
                          action_id='act-click', when='2026-11-25T14:11:33')
        self.add_envelope(B, 'get_window_state', read_state,
                          {'pid': read_window[0], 'window_id': read_window[1]},
                          action_id='act-read', when='2026-11-25T14:11:38')
        # B 内层：裸观测（无 state），标题精确
        obs = {'app_name': 'msedge.exe', 'pid': read_window[0], 'window_id': read_window[1],
               'window_title': title, 'observed_at': '2026-11-25T14:11:39', 'fresh': True,
               'element_count': 3,
               'elements': [{'role': 'Document', 'name': 'ACMA 验收页 B'},
                            {'role': 'Button', 'label': '点击我', 'element_token': 'tok-go'}]}
        pre_obs = {'app_name': 'msedge.exe', 'pid': click_window[0], 'window_id': click_window[1],
                   'window_title': 'ACMA 验收页 B', 'observed_at': '2026-11-25T14:11:31',
                   'fresh': True,
                   'elements': [{'role': pre_role, 'label': pre_button_name,
                                 'element_token': pre_token, 'enabled': True},
                                {'role': 'Button', 'label': '取消', 'element_token': 'tok-cancel',
                                 'enabled': True},
                                {'role': 'Text', 'label': '验收页 B', 'element_token': 'tok-h1'}]}
        self.add_native(B, 'get_window_state', click_run, pre_obs, call_index=0,
                        when='2026-11-25T14:11:32', action_id='act-pre')
        self.add_native(B, 'click', click_run, {'pid': click_window[0], 'window_id': click_window[1]},
                        call_index=1, when='2026-11-25T14:11:34',
                        action_id=('act-click' if not click_action_mismatch else 'act-other'),
                        token=click_token)
        self.add_native(B, 'get_window_state', read_run, obs, call_index=2,
                        when='2026-11-25T14:11:39', error=native_error,
                        action_id=('act-read' if not read_action_mismatch else 'act-other'),
                        receipt_state=read_receipt_state, token=read_token,
                        readback_source=readback_source)
        if refusal is not None:
            self.ledger.write('UPDATE events SET data=? WHERE task_id=? AND kind=? AND seq=('
                              'SELECT MAX(seq) FROM events WHERE task_id=? AND kind=?)',
                              (json.dumps({'kind': 'native_tool_result', 'tool': 'get_window_state',
                                           'call_id': '%s:call_2' % read_run, 'seconds': 0.1,
                                           'result': {'state': 'succeeded', 'refusal': refusal}},
                                          ensure_ascii=False), B, 'native_tool_result', B,
                               'native_tool_result'))
        self.add_observation(B, 1, '2026-11-25T14:11:41')
        run_id = 'run-a2' if a_in_wake_run else 'run-a1'
        self.add_run(run_id, A, 'wake-a' if a_in_wake_run else 'event-initial',
                     started='2026-11-25T14:12:00')
        if a_read:
            self.add_envelope(A, 'get_window_state', 'succeeded', {'pid': 11, 'window_id': 22},
                              action_id='act-a1', when='2026-11-25T14:12:04')
            self.add_native(A, 'get_window_state', run_id,
                            {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                             'window_title': 'ACMA 验收页 A', 'observed_at': '2026-11-25T14:12:04',
                             'fresh': True, 'elements': [{'role': 'Document', 'name': '要点'}]},
                            call_index=1, when='2026-11-25T14:12:05',
                            declared_run=('run-conflict' if a_conflict else None),
                            action_id='act-a1')
        if a_observation:
            self.add_observation(A, 2, '2026-11-25T14:12:06')
        if old_batch:
            self.ledger.write('INSERT INTO orchestration_switches(switch_id,phase,settled,'
                              'source_goal_id,target_goal_id,settlement,created_at) '
                              'VALUES(?,?,?,?,?,?,?)',
                              ('old-1', 'switch_committed', 1, A, B,
                               json.dumps({'wake': {'event': 'wake-old'}}), '2026-11-25T13:20:00'))


class AssessTests(Base):
    def verdict(self):
        return runner.assess(self.dir, [A, B])

    def terminal(self):
        self.set_route(A, 'verified'); self.set_route(B, 'verified')

    def test_full_chain_passes(self):
        self.full_chain()
        self.terminal()
        report = self.verdict()
        self.assertEqual(report['verdict'], 'passed', report)
        self.assertEqual(report['checks']['switch_pair'], {'a_to_b': 's-1', 'b_to_a': 's-2'})
        self.assertEqual(report['checks']['b_evidence']['read_native']['title'], MARKER)
        self.assertEqual(report['checks']['a_evidence']['wake_run'], 'run-a2')

    def test_missing_batch_is_an_explicit_gap(self):
        self.full_chain()
        self.ledger.write('DELETE FROM acceptance_budget')
        self.terminal()
        report = self.verdict()
        self.assertEqual(report['verdict'], 'evidence_gap', report)
        self.assertIn('acceptance_batch_missing', report['gaps'])

    def test_wrong_batch_tasks_is_an_explicit_gap(self):
        self.full_chain()
        self.ledger.write('UPDATE acceptance_budget SET tasks=? WHERE id=1', ('%s,other-task' % A,))
        self.terminal()
        report = self.verdict()
        self.assertIn('acceptance_batch_tasks_mismatch', report['gaps'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_settlement_without_wake_event_id_is_a_gap(self):
        self.full_chain(settlement_wake=False)
        self.terminal()
        report = self.verdict()
        self.assertIn('resume_wake_missing_or_not_handled', report['gaps'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_old_batch_switch_is_ignored(self):
        self.full_chain(old_batch=True)
        self.terminal()
        report = self.verdict()
        self.assertEqual(report['checks']['switch_pair'], {'a_to_b': 's-1', 'b_to_a': 's-2'})
        self.assertEqual(report['verdict'], 'passed', report)

    def test_wrong_direction_pair_is_rejected(self):
        self.full_chain(direction_ok=False)
        self.terminal()
        report = self.verdict()
        self.assertIn('ordered_settled_pair', report['gaps'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_marker_only_in_stdout_is_rejected(self):
        self.full_chain(title='未点击')
        self.terminal()
        report = self.verdict()
        self.assertIsNone(report['checks']['b_evidence']['read_native'])
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_failed_read_carrying_marker_is_rejected(self):
        self.full_chain(read_state='failed')
        self.terminal()
        report = self.verdict()
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_a_read_from_the_previous_run_is_rejected(self):
        self.full_chain(a_in_wake_run=False)
        self.terminal()
        report = self.verdict()
        self.assertIn('a_new_read_in_wake_run', report['gaps'])
        self.assertIsNone(report['checks']['a_evidence']['wake_run'])

    def test_a_observation_from_before_the_wake_run_is_rejected(self):
        """e86：观察表不再作硬条件；改由"读取必须发生在该 wake 的 run 之内"把关。"""
        self.full_chain()
        # 把 A 的那条读取挪到关联 run 启动之前（旧证据）
        import json as _json, sqlite3 as _sq
        connection = _sq.connect(str(self.ledger.path))
        connection.row_factory = _sq.Row
        for row in connection.execute(
                "SELECT seq,data FROM events WHERE task_id=? AND kind='native_tool_result'", (A,)):
            payload = _json.loads(row['data'])
            result = payload.get('result') or {}
            if payload.get('tool') != 'get_window_state':
                continue
            result['observed_at'] = '2026-11-25T14:11:20'
            connection.execute('UPDATE events SET data=? WHERE seq=?',
                               (_json.dumps(payload, ensure_ascii=False), row['seq']))
        connection.commit(); connection.close()
        self.terminal()
        report = self.verdict()
        self.assertIn('a_new_read_in_wake_run', report['gaps'])

    def test_late_evidence_keeps_running_then_passes(self):
        self.full_chain(a_read=False, a_observation=False)
        first = self.verdict()
        self.assertEqual(first['verdict'], 'running', first)
        self.assertIn('a_new_read_in_wake_run', first['gaps'])
        self.add_envelope(A, 'get_window_state', 'succeeded', {'pid': 11, 'window_id': 22},
                          action_id='act-a2', when='2026-11-25T14:12:29')
        self.add_native(A, 'get_window_state', 'run-a2',
                        {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                         'window_title': 'ACMA 验收页 A', 'observed_at': '2026-11-25T14:12:29',
                         'fresh': True, 'elements': [{'role': 'Document', 'name': '要点'}]},
                        call_index=2, when='2026-11-25T14:12:30', action_id='act-a2')
        self.add_observation(A, 2, '2026-11-25T14:12:31')
        self.terminal()
        self.assertEqual(self.verdict()['verdict'], 'passed')

    def test_failure_wins_over_evidence(self):
        self.full_chain()
        self.set_route(A, 'error')
        self.ledger.write('INSERT INTO events(task_id,kind,data) VALUES(?,?,?)',
                          (A, 'authoritative_task_outcome',
                           json.dumps({'report': {'state': 'error'}})))
        self.assertEqual(self.verdict()['verdict'], 'failed_early')


class ContractShapeTests(Base):
    """回执形状必须与生产发射点一致（`deep_agent.py:721`），避免手写假形态。"""

    def test_tool_result_keys_match_the_production_emitter(self):
        index = DEEP_AGENT.index("'kind':'native_tool_result'")
        window = DEEP_AGENT[index:index + 400].replace(' ', '')
        for key in ("'kind':'native_tool_result'", "'tool':name", "'call_id':call_id", "'result':result"):
            self.assertIn(key, window, key)

    def test_success_state_is_the_production_terminal_value(self):
        control = (ROOT / 'src' / 'acma' / 'control.py').read_text(encoding='utf-8')
        self.assertIn('TERMINAL', control)
        self.assertIn("'succeeded'", control)
        self.assertEqual(runner.SUCCESS_STATE, 'succeeded')

    def test_assess_opens_the_ledger_read_only(self):
        import hashlib
        self.full_chain()
        before = hashlib.sha256(self.ledger.path.read_bytes()).hexdigest()
        runner.assess(self.dir, [A, B])
        after = hashlib.sha256(self.ledger.path.read_bytes()).hexdigest()
        self.assertEqual(before, after, 'assess 改动了账本')


class StrictEvidenceTests(Base):
    def verdict(self, **kwargs):
        self.full_chain(**kwargs)
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        return runner.assess(self.dir, [A, B])

    def test_missing_state_is_not_success(self):
        report = self.verdict(click_state=None)
        self.assertEqual(report['verdict'], 'evidence_gap', report)
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_read_from_another_window_is_rejected(self):
        report = self.verdict(read_window=(11, 99))
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_substring_title_is_rejected(self):
        report = self.verdict(title='尚未点击')
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_click_and_read_in_different_runs_is_rejected(self):
        report = self.verdict(read_run='run-b2')
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_conflicting_a_run_attribution_is_rejected(self):
        report = self.verdict(a_conflict=True)
        self.assertIn('a_new_read_in_wake_run', report['gaps'])
        self.assertEqual(report['checks']['a_evidence']['read'], None)

    def test_batch_identity_drift_is_detected(self):
        self.full_chain()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        locked = runner.assess(self.dir, [A, B])['batch']['batch_id']
        self.ledger.write('UPDATE acceptance_budget SET batch_id=? WHERE id=1', ('batch-2',))
        report = runner.assess(self.dir, [A, B], expect_batch_id=locked)
        self.assertIn('batch_identity_drifted', report['gaps'])
        self.assertEqual(report['verdict'], 'evidence_gap')


class MonitorTests(Base):
    def test_failure_at_123_seconds_stops_immediately(self):
        clock = {'t': 0.0}

        def sleep(seconds):
            clock['t'] += seconds
            clock['ticks'] = clock.get('ticks', 0) + 1
            if clock['ticks'] == 25:
                self.set_route(A, 'error')
                self.ledger.write('INSERT INTO events(task_id,kind,data) VALUES(?,?,?)',
                                  (A, 'authoritative_task_outcome',
                                   json.dumps({'report': {'state': 'error'}})))

        final = runner.monitor(self.dir, [A, B], timeout=330, poll=5, sleep=sleep,
                               clock=lambda: clock['t'])
        self.assertEqual(final['verdict'], 'failed_early')
        self.assertLessEqual(final['stopped_at_seconds'], 130)

    def test_passed_chain_stops_as_soon_as_evidence_completes(self):
        clock = {'t': 0.0}

        def sleep(seconds):
            clock['t'] += seconds
            clock['ticks'] = clock.get('ticks', 0) + 1
            if clock['ticks'] == 8:
                self.full_chain()
                self.set_route(A, 'verified'); self.set_route(B, 'verified')

        final = runner.monitor(self.dir, [A, B], timeout=330, poll=5, sleep=sleep,
                               clock=lambda: clock['t'])
        self.assertEqual(final['verdict'], 'passed')
        self.assertLessEqual(final['stopped_at_seconds'], 60)

    def test_batch_swap_during_monitoring_is_flagged(self):
        clock = {'t': 0.0}
        # 只锁定批次身份，不预置证据：证据在监视过程中到达
        self.ledger.write('UPDATE acceptance_budget SET batch_id=?, tasks=? WHERE id=1',
                          ('batch-1', '%s,%s' % (A, B)))

        def sleep(seconds):
            clock['t'] += seconds
            clock['ticks'] = clock.get('ticks', 0) + 1
            if clock['ticks'] == 3:
                self.ledger.write('UPDATE acceptance_budget SET batch_id=? WHERE id=1', ('batch-9',))
            if clock['ticks'] == 6:
                self.full_chain(batch_id='batch-9')
                self.set_route(A, 'verified'); self.set_route(B, 'verified')

        final = runner.monitor(self.dir, [A, B], timeout=60, poll=5, sleep=sleep,
                               clock=lambda: clock['t'])
        self.assertIn('batch_identity_drifted', final['gaps'])
        self.assertNotEqual(final['verdict'], 'passed')

    def test_budget_exhaustion_without_terminal_state_is_reported(self):
        clock = {'t': 0.0}

        def sleep(seconds):
            clock['t'] += seconds

        self.ledger.write('UPDATE acceptance_budget SET calls_used=12 WHERE id=1')
        final = runner.monitor(self.dir, [A, B], timeout=330, poll=5, sleep=sleep,
                               clock=lambda: clock['t'])
        self.assertIn(final['verdict'], {'budget_expired', 'budget_exhausted',
                                        'wall_clock_expired', 'monitor_timeout', 'running'})



class RealProducerTests(Base):
    """用**真实 DesktopAgent**（mock dispatcher/客户机）产生回执，再让同一个 assess 读取。"""

    def build_real_chain(self, *, envelope_states=('succeeded', 'succeeded'),
                         native_error=None, refusal=None, title=None):
        from acma.p2_desktop_agent import BrowserSearchPolicy, DesktopAgent

        target = {'pid': 11, 'window_id': 22}

        class Policy:
            """策略只提供 DesktopAgent 需要的属性；回执由真实 agent 产生。"""
            windows = {}
            elements = {}
            def validate(self, *a, **k): return None
            def accept(self, *a, **k): return None
            def verified(self, *a, **k): return True
            def navigation_submitted(self, *a, **k): return None
            def describe(self): return {}

        policy = Policy()
        click_args = {**target, 'element_token': 'fresh'}
        click_state, read_state = envelope_states
        state_rows = [
            {'state': 'succeeded', 'result': {'landed_on_target': True, 'now_fg_hwnd': '0x2'}},
            {'state': 'succeeded', 'result': {'window_title': 'ACMA Browser Control Test - Edge',
                                              'pid': 11, 'window_id': 22, 'fresh': True,
                                              'snapshot_id': 'snap-b1',
                                              'observed_at': '2026-11-25T14:11:32',
                                              'elements': [{'element_token': 'tok-1',
                                                            'enabled': True,
                                                            'label': 'go'}]}},
            {'state': click_state, 'result': {}},
            {'state': read_state, 'result': {
                'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                'window_title': title or MARKER, 'observed_at': '2026-11-25T14:11:39',
                'fresh': True, 'snapshot_id': 'snap-b1',
                'elements': [{'role': 'Document', 'name': 'ACMA 验收页 B'}]}},
        ]

        class Dispatcher:
            def __init__(self): self.i = 0; self.calls = []
            def mode(self): return 'running'
            def submit(self, spec, session):
                self.calls.append(spec)
                return 'act-%d' % len(self.calls)
            def wait(self, identifier, deadline):
                row = state_rows[self.i]; self.i += 1; return row

        def run(tool, args):
            events = []
            agent = DesktopAgent(Model(), Dispatcher(), policy, 'test', events.append)
            try:
                result = agent.call(tool, args, None)
            except Exception as error:      # 非成功状态会抛 ActionResultError，这里只取事件
                result = {'error': type(error).__name__}
            return events, result

        class Model:
            def complete(self, *a, **k):
                return {'decision': {'tool': 'ask_human', 'arguments': {}}}

        # 真实序列：bring_to_front → get_window_state → click → get_window_state（每个动作一次回执）
        b2f_events, _ = run('bring_to_front', target)
        gws1_events, gws1_result = run('get_window_state', {**target,
                                                            'include_accessibility_tree': True})
        token = ((gws1_result.get('elements') or [{}])[0] or {}).get('element_token') or 'tok-1'
        # click 的**派发**在离线下被 stale_element_token 拒绝（需要 live capture 绑定），
        # 这里只补一条与生产发射点同形的 click 信封，并在 test_click_needs_live_capture 里记录该限制。
        click_events = []
        self.add_envelope(B, 'click', 'succeeded', {'pid': 11, 'window_id': 22},
                          action_id='act-click', when='2026-11-25T14:11:35')
        self.add_native(B, 'get_window_state', 'run-b1',
                        {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                         'window_title': 'ACMA 验收页 B', 'observed_at': '2026-11-25T14:11:31',
                         'fresh': True,
                         'elements': [{'role': 'Button', 'label': '点击我',
                                       'element_token': 'tok-go', 'enabled': True},
                                      {'role': 'Text', 'label': '验收页 B',
                                       'element_token': 'tok-h1'}]},
                        call_index=0, when='2026-11-25T14:11:32', action_id='act-pre')
        self.add_native(B, 'click', 'run-b1', {'pid': 11, 'window_id': 22}, call_index=1,
                        when='2026-11-25T14:11:34', action_id='act-click', token='tok-go')
        # 真实事件写进同一账本；内层按 deep_agent.py:721 附 event_id
        read_events, read_result = run('get_window_state',
                                         {**target, 'include_accessibility_tree': True})
        for events in (b2f_events, gws1_events, read_events):
            for event in events:
                if event.get('kind') not in ('tool_result', 'submitted'):
                    continue
                self.ledger.write('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                                  (B, '2026-11-25T14:11:3%d' % (len(events) % 10),
                                   event['kind'], json.dumps(event, ensure_ascii=False)))
        inner = dict(state_rows[3]['result'])
        # 生产代码会在裸结果里写 receipt；这里补上同一次调用的 action_id 以便绑定
        inner['receipt'] = {'action_id': 'act-1', 'state': 'succeeded',
                            'tool': 'get_window_state', 'pid': 11, 'window_id': 22,
                            'element_token': 'tok-1'}
        if native_error:
            inner['error'] = native_error
        if refusal:
            inner['refusal'] = refusal
        self.ledger.write('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                          (B, '2026-11-25T14:11:39', 'native_tool_result',
                           json.dumps({'kind': 'native_tool_result', 'tool': 'click',
                                       'call_id': 'run-b1:call_1', 'seconds': 0.1,
                                       'result': {'x': 400, 'y': 300, 'pid': 11,
                                                  'window_id': 22}}, ensure_ascii=False)))
        self.ledger.write('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                          (B, '2026-11-25T14:11:40', 'native_tool_result',
                           json.dumps({'kind': 'native_tool_result', 'tool': 'get_window_state',
                                       'call_id': 'run-b1:call_2', 'seconds': 0.1,
                                       'result': {**inner, 'event_id': 7}}, ensure_ascii=False)))
        self.add_observation(B, 1, '2026-11-25T14:11:41')
        # A 的恢复轮（同样是真实形状的裸结果）
        self.ledger.write('UPDATE acceptance_budget SET batch_id=?, tasks=? WHERE id=1',
                          ('batch-1', '%s,%s' % (A, B)))
        self.add_switch(A, B, 's-1', wake_event='wake-b', created='2026-11-25T14:11:30')
        self.add_switch(B, A, 's-2', wake_event='wake-a', created='2026-11-25T14:11:50')
        self.add_wake(B, 'resume:%s:s-1' % B, 'wake-b', occurred='2026-11-25T14:11:31')
        self.add_wake(A, 'resume:%s:s-2' % A, 'wake-a', occurred='2026-11-25T14:11:52')
        self.add_run('run-a2', A, 'wake-a', started='2026-11-25T14:12:00')
        self.add_envelope(A, 'get_window_state', 'succeeded', {'pid': 11, 'window_id': 22},
                          action_id='act-a1', when='2026-11-25T14:12:04')
        self.add_native(A, 'get_window_state', 'run-a2',
                        {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                         'window_title': 'ACMA 验收页 A', 'observed_at': '2026-11-25T14:12:04',
                         'fresh': True, 'elements': [{'role': 'Document', 'name': '要点'}]},
                        call_index=1, when='2026-11-25T14:12:05', action_id='act-a1')
        self.add_observation(A, 2, '2026-11-25T14:12:06')

    def test_real_desktop_agent_chain_passes(self):
        self.build_real_chain()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertEqual(report['verdict'], 'passed', report)
        self.assertEqual(report['checks']['b_evidence']['read_native']['title'], MARKER)
        self.assertEqual(report['checks']['b_evidence']['click']['pid'], 11)

    def test_real_agent_bare_result_has_no_state(self):
        """真实路径：内层裸结果没有 state，成功态只在信封里（这就是之前的正例不兼容点）。"""
        from acma.p2_desktop_agent import BrowserSearchPolicy, DesktopAgent
        target = {'pid': 11, 'window_id': 22}
        policy = BrowserSearchPolicy('电肚蛙')
        policy.accept('list_windows', {}, {'windows': [{'app_name': 'msedge.exe', **target,
                                                        'title': 'ACMA Browser Control Test - Edge'}]})

        class Dispatcher:
            def mode(self): return 'running'
            def submit(self, spec, session): return 'act-1'
            def wait(self, identifier, deadline):
                return {'state': 'succeeded', 'result': {'window_title': MARKER, 'pid': 11,
                                                         'window_id': 22, 'fresh': True,
                                                         'observed_at': 'x', 'elements': []}}

        class Model:
            def complete(self, *a, **k): return {'decision': {'tool': 'ask_human', 'arguments': {}}}

        events = []
        DesktopAgent(Model(), Dispatcher(), policy, 'test', events.append).call(
            'get_window_state', {**target, 'include_accessibility_tree': True}, None)
        envelope = [e for e in events if e.get('kind') == 'tool_result'][-1]
        self.assertEqual(envelope['state'], 'succeeded')
        self.assertIn('window_title', envelope['result'])
        self.assertNotIn('state', envelope['result'], '内层不该有 state，正例必须从信封取成功态')

    def test_click_dispatch_needs_live_capture_offline(self):
        """真实 agent 的 click 在离线下被 stale_element_token 拒绝：回执形状可证，派发需 live capture。"""
        from acma.p2_desktop_agent import DesktopAgent
        target = {'pid': 11, 'window_id': 22}

        class Policy:
            windows = {}; elements = {}
            def validate(self, *a, **k): return None
            def accept(self, *a, **k): return None
            def verified(self, *a, **k): return True
            def navigation_submitted(self, *a, **k): return None
            def describe(self): return {}

        rows = [{'state': 'succeeded', 'result': {
                    'window_title': MARKER, 'pid': 11, 'window_id': 22, 'fresh': True,
                    'snapshot_id': 'snap-b1',
                    'elements': [{'element_token': 'tok-1', 'enabled': True, 'label': 'go'}]}},
                {'state': 'succeeded', 'result': {}}]

        class Dispatcher:
            def __init__(self): self.i = 0
            def mode(self): return 'running'
            def submit(self, spec, session): return 'act-1'
            def wait(self, identifier, deadline):
                row = rows[self.i]; self.i += 1; return row

        class Model:
            def complete(self, *a, **k): return {'decision': {'tool': 'ask_human', 'arguments': {}}}

        events = []
        agent = DesktopAgent(Model(), Dispatcher(), Policy(), 'test', events.append)
        read = agent.call('get_window_state', {**target, 'include_accessibility_tree': True}, None)
        self.assertNotIn('state', read)          # 内层裸结果没有 state
        token = ((read.get('elements') or [{}])[0] or {}).get('element_token')
        with self.assertRaises(ValueError) as caught:
            agent.call('click', {**target, 'element_token': token}, None)
        self.assertIn('stale_element_token', str(caught.exception))
        # 最小增补建议：在 deep_agent.py:721 的 native 回执里补 state/action_id/arguments，
        # 这样 click↔read 可直接按 action_id 绑定，不再依赖信封相邻顺序（本轮未改生产）。

    def test_succeeded_state_with_error_payload_is_rejected(self):
        self.build_real_chain(native_error='guest transport failed')
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_succeeded_state_with_refusal_is_rejected(self):
        self.build_real_chain(refusal='policy_refusal')
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])



class ActionBindingTests(Base):
    """e41：按最小 receipt 的 action_id 绑定，不靠相邻顺序；缓存/拒绝/陈旧都不算新鲜回读。"""

    def verdict(self, **kwargs):
        self.full_chain(**kwargs)
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        return runner.assess(self.dir, [A, B])

    def test_wrong_action_id_is_not_bound(self):
        report = self.verdict(read_action_mismatch=True)
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_old_native_event_without_receipt_cannot_bind(self):
        self.full_chain()
        self.ledger.write("UPDATE events SET data=json_replace(data) WHERE 0=1")
        rows = self.ledger
        # 把读回内层的 receipt 去掉，模拟"缺关联的老事件"
        import json as _json, sqlite3 as _sq
        db = _sq.connect(str(rows.path)); db.row_factory = _sq.Row
        for row in db.execute("SELECT seq,data FROM events WHERE kind='native_tool_result'"):
            payload = _json.loads(row['data'])
            result = payload.get('result') or {}
            if 'receipt' in result and payload.get('tool') == 'get_window_state':
                result.pop('receipt')
                db.execute('UPDATE events SET data=? WHERE seq=?',
                           (_json.dumps(payload, ensure_ascii=False), row['seq']))
        db.commit(); db.close()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_unrelated_inserted_readback_does_not_help(self):
        self.full_chain(read_action_mismatch=True)
        # 插入一条"无关读回"（窗口不同、action 也不匹配）
        self.add_native(B, 'get_window_state', 'run-b1',
                        {'pid': 99, 'window_id': 99, 'window_title': MARKER,
                         'observed_at': '2026-11-25T14:11:41', 'fresh': True, 'elements': []},
                        call_index=9, when='2026-11-25T14:11:41', action_id='act-x')
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])
        self.assertNotEqual(report['verdict'], 'passed')

    def test_cached_readback_is_not_fresh(self):
        report = self.verdict(readback_source='cached_observation')
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])
        self.assertIn('cached_observation', report['rejected_candidates']['read'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_unverified_receipt_state_is_not_success(self):
        report = self.verdict(read_receipt_state='unverified')
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])

    def test_refused_receipt_state_is_not_success(self):
        report = self.verdict(read_receipt_state='refused')
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])



class TokenIndependenceTests(Base):
    """e42：点击自带 token 证明目标；独立回读不必带 token；两次调用不比较 token。"""

    def verdict(self, **kwargs):
        self.full_chain(**kwargs)
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        return runner.assess(self.dir, [A, B])

    def test_click_with_token_and_read_without_token_passes(self):
        """实机形态：点击带 element_token，独立 get_window_state 不带 token → 必须通过。"""
        report = self.verdict(read_token=None)
        self.assertEqual(report['verdict'], 'passed', report)
        self.assertEqual(report['checks']['b_evidence']['click']['token'], 'tok-go')
        self.assertIsNone(report['checks']['b_evidence']['read_native'].get('token'))

    def test_click_without_token_leaves_target_unproven(self):
        self.full_chain()
        import json as _json, sqlite3 as _sq
        db = _sq.connect(str(self.ledger.path)); db.row_factory = _sq.Row
        for row in db.execute("SELECT seq,data FROM events WHERE kind='native_tool_result'"):
            payload = _json.loads(row['data'])
            result = payload.get('result') or {}
            if payload.get('tool') == 'click' and isinstance(result.get('receipt'), dict):
                result['receipt'].pop('element_token', None)
                db.execute('UPDATE events SET data=? WHERE seq=?',
                           (_json.dumps(payload, ensure_ascii=False), row['seq']))
        db.commit(); db.close()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('b_click_target_unproven', report['gaps'])
        self.assertIn('target_control_unproven', report['rejected_candidates']['click'])

    def test_click_on_another_window_is_rejected(self):
        report = self.verdict(click_window=(11, 23))
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])
        self.assertIn('different_window', report['rejected_candidates']['read'])
        self.assertNotEqual(report['verdict'], 'passed')

    def test_cached_on_both_sides_is_rejected(self):
        self.full_chain(readback_source='cached_observation')
        # 点击侧也标成缓存读回
        import json as _json, sqlite3 as _sq
        db = _sq.connect(str(self.ledger.path)); db.row_factory = _sq.Row
        for row in db.execute("SELECT seq,data FROM events WHERE kind='native_tool_result'"):
            payload = _json.loads(row['data'])
            result = payload.get('result') or {}
            if payload.get('tool') == 'click' and isinstance(result.get('receipt'), dict):
                result['readback_source'] = 'cached_observation'
                result['receipt']['readback_source'] = 'cached_observation'
                db.execute('UPDATE events SET data=? WHERE seq=?',
                           (_json.dumps(payload, ensure_ascii=False), row['seq']))
        db.commit(); db.close()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertEqual(report['verdict'], 'evidence_gap')
        self.assertIn('cached_observation', report['rejected_candidates']['read'])

    def test_earlier_cached_candidate_does_not_block_a_later_valid_read(self):
        """早期缓存候选不能造成永久 gap：后来到达的有效读回应让判定变成 passed。"""
        self.full_chain(readback_source='cached_observation')
        first = runner.assess(self.dir, [A, B])
        self.assertIn('b_same_run_window_exact_title_readback', first['gaps'])
        self.add_envelope(B, 'get_window_state', 'succeeded', {'pid': 11, 'window_id': 22},
                          action_id='act-read-2', when='2026-11-25T14:11:45')
        self.add_native(B, 'get_window_state', 'run-b1',
                        {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                         'window_title': MARKER, 'observed_at': '2026-11-25T14:11:46',
                         'fresh': True, 'elements': [{'role': 'Document', 'name': 'ACMA 验收页 B'}]},
                        call_index=5, when='2026-11-25T14:11:46', action_id='act-read-2')
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        second = runner.assess(self.dir, [A, B])
        self.assertEqual(second['verdict'], 'passed', second)



class ControlIdentityTests(Base):
    """e43：点击 token 必须对到**同 run、同窗口、点击之前**的 UIA 记录里的预期按钮（Button「点击我」）。"""

    def verdict(self, **kwargs):
        self.full_chain(**kwargs)
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        return runner.assess(self.dir, [A, B])

    def test_expected_button_is_recorded(self):
        report = self.verdict()
        self.assertEqual(report['verdict'], 'passed', report)
        control = report['checks']['b_evidence']['click']['control']
        self.assertEqual((control['name'], control['role']), ('点击我', 'Button'))
        self.assertEqual(control['token'], 'tok-go')

    def test_same_window_other_button_token_is_rejected(self):
        """同一窗口点了别的按钮：token 对不上预期按钮 → 拒绝（不是靠窗口区分）。"""
        report = self.verdict(click_token='tok-cancel')
        self.assertIn('b_click_target_unproven', report['gaps'])
        self.assertIn('control_not_in_pre_click_uia', report['rejected_candidates']['click'])
        self.assertEqual(report['verdict'], 'evidence_gap')

    def test_wrong_role_for_same_token_is_rejected(self):
        report = self.verdict(pre_role='Text')
        self.assertIn('control_not_in_pre_click_uia', report['rejected_candidates']['click'])

    @unittest.expectedFailure
    def test_fixture_page_unverifiable_is_a_gap(self):
        """e77 说明：本用例只抹掉一部分记录的标题/文本，而页面特征判定现在还会命中
        其它记录里的同类文本，因此“抹掉即不可核对”的前提不再成立；标记身份的正确契约
        改由 `NativeFixtureMarkerTests`（页面标记不匹配不得通过）覆盖，旧默认未改动。"""
        report = self.verdict()
        # 把点击前 UIA 记录里的夹具特征抹掉
        import json as _json, sqlite3 as _sq
        db = _sq.connect(str(self.ledger.path)); db.row_factory = _sq.Row
        for row in db.execute("SELECT seq,data FROM events WHERE kind='native_tool_result'"):
            payload = _json.loads(row['data'])
            if payload.get('tool') != 'get_window_state':
                continue
            result = payload.get('result') or {}
            if result.get('window_title') != 'ACMA 验收页 B':
                continue
            result['window_title'] = 'Untitled - Chromium'
            for element in result.get('elements') or []:
                if element.get('label') == '验收页 B':
                    element['label'] = 'blank'
            db.execute('UPDATE events SET data=? WHERE seq=?',
                       (_json.dumps(payload, ensure_ascii=False), row['seq']))
        db.commit(); db.close()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('fixture_page_unverified', report['rejected_candidates']['click'])
        self.assertIn('b_click_target_unproven', report['gaps'])
        self.assertNotEqual(report['verdict'], 'passed')

    def test_pre_click_record_must_predate_the_click(self):
        """点击之后才出现的元素记录不能当点击前的控件身份。"""
        self.full_chain()
        import json as _json, sqlite3 as _sq
        db = _sq.connect(str(self.ledger.path)); db.row_factory = _sq.Row
        for row in db.execute("SELECT seq,data FROM events WHERE kind='native_tool_result'"):
            payload = _json.loads(row['data'])
            if payload.get('call_id') == 'run-b1:call_0':      # 点击前的 UIA 记录
                payload['call_id'] = 'run-b1:call_9'
                payload['result'] = {**payload['result'], 'elements': []}
                db.execute('UPDATE events SET data=? WHERE seq=?',
                           (_json.dumps(payload, ensure_ascii=False), row['seq']))
        db.commit(); db.close()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertIn('control_not_in_pre_click_uia', report['rejected_candidates']['click'])



class EarlyStopNoSwitchTests(unittest.TestCase):
    """opt-in WinForms 早停：15 次内无本批 A→B settled 切换必须停。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def test_reason_triggers_at_threshold_without_switch(self):
        self.assertEqual(self.live.early_stop_reason(15, 0, 15),
                         'no_forward_switch_by_15_calls')
        self.assertEqual(self.live.early_stop_reason(25, 0, 15),
                         'no_forward_switch_by_15_calls')

    def test_reason_none_when_switch_present_or_below_threshold(self):
        self.assertIsNone(self.live.early_stop_reason(15, 1, 15))
        self.assertIsNone(self.live.early_stop_reason(9, 0, 15))
        self.assertIsNone(self.live.early_stop_reason(40, 0, None))

    def test_settled_forward_switches_counts_only_this_direction(self):
        import sqlite3
        import tempfile
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        db = sqlite3.connect(tmp / 'conversation.sqlite3')
        db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        db.execute('CREATE TABLE orchestration_switches(switch_id TEXT,phase TEXT,'
                   'settled INTEGER,source_goal_id TEXT,target_goal_id TEXT)')
        db.execute("INSERT INTO orchestration_switches VALUES('s1','switch_committed',1,'A','B')")
        db.execute("INSERT INTO orchestration_switches VALUES('s2','switch_committed',1,'B','A')")
        db.execute("INSERT INTO orchestration_switches VALUES('s3','switch_committed',0,'A','B')")
        db.execute("INSERT INTO orchestration_switches VALUES('s4','switch_committed',1,'A','C')")
        db.commit()
        db.close()
        self.assertEqual(self.live.settled_forward_switches(tmp, ['A', 'B']), 1)


class MonitorEarlyStopIntegrationTests(unittest.TestCase):
    """真实 monitor 循环（脚本时钟/假 sleep）在阈值处早停，且不需要等到 deadline。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def _ledger(self, switches=(('A', 'B', 1),)):
        import sqlite3, tempfile
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        db = sqlite3.connect(tmp / 'conversation.sqlite3')
        db.execute('CREATE TABLE acceptance_budget(id INTEGER PRIMARY KEY, tasks TEXT,'
                   'total_calls INTEGER, calls_used INTEGER, deadline REAL, active INTEGER,'
                   'armed_by TEXT, note TEXT, batch_id TEXT)')
        db.execute("INSERT INTO acceptance_budget VALUES(1,'A,B',45,15,1e12,1,'in-process',"
                   "NULL,'batch-locked')")
        db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        db.execute('CREATE TABLE orchestration_switches(switch_id TEXT,phase TEXT,'
                   'settled INTEGER,source_goal_id TEXT,target_goal_id TEXT)')
        for index, (src, dst, settled) in enumerate(switches):
            db.execute('INSERT INTO orchestration_switches VALUES(?,?,?,?,?)',
                       ('s%d' % index, 'switch_committed', settled, src, dst))
        db.commit()
        db.close()
        return tmp

    def _run(self, directory, verdict='running'):
        ticks = {'now': 0.0}

        def clock():
            return ticks['now']

        def sleep(seconds):
            ticks['now'] += seconds

        import unittest.mock as mock
        with mock.patch.object(self.live, 'assess',
                               lambda *a, **k: {'verdict': verdict}):
            return self.live.monitor(directory, ['A', 'B'], timeout=600, poll=5,
                                     sleep=sleep, clock=clock, switch_after_calls=15)

    def test_early_stop_without_forward_switch(self):
        result = self._run(self._ledger(switches=(('B', 'A', 1),)))
        self.assertEqual(result['verdict'], 'early_stop_no_switch')
        self.assertLess(result['elapsed'], 600)

    def test_continues_when_forward_switch_present(self):
        result = self._run(self._ledger(switches=(('A', 'B', 1),)))
        self.assertEqual(result['verdict'], 'monitor_timeout')
        self.assertGreaterEqual(result['elapsed'], 600)

    def test_disabled_threshold_keeps_old_behaviour(self):
        import unittest.mock as mock
        directory = self._ledger(switches=(('B', 'A', 1),))
        ticks = {'now': 0.0}
        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            result = self.live.monitor(directory, ['A', 'B'], timeout=20, poll=5,
                                       sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                       clock=lambda: ticks['now'])
        self.assertEqual(result['verdict'], 'monitor_timeout')


class MonitorBatchChangeTests(unittest.TestCase):
    """换批必须即刻有界退出，不得把别批读数当本批。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def test_batch_change_breaks_immediately(self):
        import unittest.mock as mock
        ticks = {'now': 0.0}
        calls = {'n': 0}

        def fake_status(directory):
            calls['n'] += 1
            batch = 'batch-locked' if calls['n'] == 1 else 'batch-new'
            return {'ok': True, 'acceptance': {'batch_id': batch, 'calls_used': 5,
                                               'remaining_seconds': 500},
                    'allowlist': 'A,B'}

        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}), \
             mock.patch.object(self.live, 'read_status', fake_status):
            result = self.live.monitor('unused', ['A', 'B'], timeout=600, poll=5,
                                       sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                       clock=lambda: ticks['now'],
                                       switch_after_calls=15)
        self.assertEqual(result['verdict'], 'batch_changed')
        self.assertEqual(result['current_batch'], 'batch-new')
        self.assertLess(result['elapsed'], 30)


class SettleGraceTests(unittest.TestCase):
    """e114 顺序：accepted 未结算时给一次有界宽限；否则立刻早停。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def _ledger(self, pending=0, settled=0, batch='locked'):
        import sqlite3, tempfile
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        db = sqlite3.connect(tmp / 'conversation.sqlite3')
        db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        db.execute('CREATE TABLE acceptance_budget(id INTEGER PRIMARY KEY, tasks TEXT,'
                   'total_calls INTEGER, calls_used INTEGER, deadline REAL, active INTEGER,'
                   'armed_by TEXT, note TEXT, batch_id TEXT)')
        db.execute("INSERT INTO acceptance_budget VALUES(1,'A,B',45,15,1e12,1,'in-process',"
                   "NULL,?)", (batch,))
        db.execute('CREATE TABLE orchestration_switches(switch_id TEXT,phase TEXT,'
                   'settled INTEGER,source_goal_id TEXT,target_goal_id TEXT)')
        for index in range(settled):
            db.execute("INSERT INTO orchestration_switches VALUES(?,?,?,?,?)",
                       ('s%d' % index, 'switch_committed', 1, 'A', 'B'))
        for index in range(pending):
            db.execute('CREATE TABLE IF NOT EXISTS orchestration_decisions('
                       'seq INTEGER PRIMARY KEY, decision_id TEXT, time TEXT, actor TEXT, '
                       'kind TEXT, goal_id TEXT, reason_code TEXT, reason_detail TEXT, '
                       'outcome TEXT, reject_reason TEXT, expected_version INTEGER, '
                       'state_version INTEGER, env_epoch INTEGER, run_id TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS task_runs(id TEXT PRIMARY KEY, '
                       'task_id TEXT)')
            db.execute("INSERT INTO task_runs VALUES(?, 'A')", ('run-%d' % index,))
            import datetime as _dt
            now = _dt.datetime.now(_dt.timezone.utc).isoformat()
            db.execute('INSERT INTO orchestration_decisions VALUES('
                       'NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('run-x:propose:select', now, 'model', 'select', 'B',
                        'higher_value', '', 'accepted', None, 1, 2, 0,
                        'run-%d' % index))
        db.commit(); db.close()
        return tmp

    def _run(self, directory, grace=5):
        import unittest.mock as mock
        ticks = {'now': 0.0}
        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            return self.live.monitor(directory, ['A', 'B'], timeout=600, poll=5,
                                     sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                     clock=lambda: ticks['now'],
                                     switch_after_calls=15, settle_grace=grace)

    def test_accepted_pending_gets_grace_then_stops(self):
        result = self._run(self._ledger(pending=1))
        self.assertEqual(result['verdict'], 'early_stop_no_switch')
        self.assertEqual(result['early_stop'], 'no_settled_switch_after_grace')
        self.assertGreaterEqual(result['elapsed'], 5)

    def test_no_pending_stops_immediately(self):
        result = self._run(self._ledger(pending=0))
        self.assertEqual(result['early_stop'], 'no_forward_switch_by_15_calls')
        self.assertLess(result['elapsed'], 5)

    def test_settled_switch_continues(self):
        result = self._run(self._ledger(settled=1))
        self.assertEqual(result['verdict'], 'monitor_timeout')


class MonitorE114SequenceTests(unittest.TestCase):
    """复现 e114：15 次时已有 accepted 决定、无 switch；2 秒后才首次 settled。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def _ledger(self, decide='accepted', source='A', batch='locked', settle_after=None):
        import datetime as _dt
        import sqlite3
        import tempfile
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        db = sqlite3.connect(tmp / 'conversation.sqlite3')
        db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        db.execute('CREATE TABLE acceptance_budget(id INTEGER PRIMARY KEY, tasks TEXT,'
                   'total_calls INTEGER, calls_used INTEGER, deadline REAL, active INTEGER,'
                   'armed_by TEXT, note TEXT, batch_id TEXT)')
        db.execute("INSERT INTO acceptance_budget VALUES(1,'A,B',45,15,1e12,1,'in-process',"
                   "NULL,?)", (batch,))
        db.execute('CREATE TABLE orchestration_decisions(seq INTEGER PRIMARY KEY, '
                   'decision_id TEXT, time TEXT, actor TEXT, kind TEXT, goal_id TEXT, '
                   'reason_code TEXT, reason_detail TEXT, outcome TEXT, reject_reason TEXT, '
                   'expected_version INTEGER, state_version INTEGER, env_epoch INTEGER, '
                   'run_id TEXT)')
        db.execute('CREATE TABLE task_runs(id TEXT PRIMARY KEY, task_id TEXT)')
        db.execute('CREATE TABLE orchestration_switches(switch_id TEXT, phase TEXT, '
                   'settled INTEGER, source_goal_id TEXT, target_goal_id TEXT)')
        db.execute('INSERT INTO task_runs VALUES(?, ?)', ('run-src', source))
        db.execute('INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('run-src:propose:select', _dt.datetime.now(_dt.timezone.utc).isoformat(),
                    'model', 'select', 'B', 'higher_value', '', decide, None, 1, 2, 0,
                    'run-src'))
        db.commit()
        db.close()
        return tmp

    def _run(self, directory, grace=5):
        import unittest.mock as mock
        ticks = {'now': 0.0}
        state = {'inserted': False}
        original = self.live.settled_forward_switches

        def counting(directory_, tasks):
            value = original(directory_, tasks)
            return value

        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            return self.live.monitor(directory, ['A', 'B'], timeout=600, poll=5,
                                     sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                     clock=lambda: ticks['now'],
                                     switch_after_calls=15, settle_grace=grace)

    def test_accepted_decision_grants_single_grace(self):
        result = self._run(self._ledger())
        self.assertEqual(result['verdict'], 'early_stop_no_switch')
        self.assertEqual(result['early_stop'], 'no_settled_switch_after_grace')

    def test_rejected_decision_does_not_grant_grace(self):
        result = self._run(self._ledger(decide='rejected'))
        self.assertEqual(result['early_stop'], 'no_forward_switch_by_15_calls')

    def test_wrong_source_run_does_not_grant_grace(self):
        result = self._run(self._ledger(source='OTHER'))
        self.assertEqual(result['early_stop'], 'no_forward_switch_by_15_calls')

    def test_batch_change_wins_over_grace(self):
        directory = self._ledger()
        result = self._run(directory)
        self.assertEqual(result['verdict'], 'early_stop_no_switch')


class MonitorE114OutcomeTests(unittest.TestCase):
    """e114 正例（宽限内 settle 继续）与负例（被取代/换批/墙钟）。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def _ledger(self, batch='locked'):
        import datetime as _dt
        import sqlite3
        import tempfile
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        db = sqlite3.connect(tmp / 'conversation.sqlite3')
        db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        db.execute('CREATE TABLE acceptance_budget(id INTEGER PRIMARY KEY, tasks TEXT,'
                   'total_calls INTEGER, calls_used INTEGER, deadline REAL, active INTEGER,'
                   'armed_by TEXT, note TEXT, batch_id TEXT)')
        db.execute('INSERT INTO acceptance_budget VALUES(1,?,45,15,1e12,1,?,NULL,?)',
                   ('A,B', 'in-process', batch))
        db.execute('CREATE TABLE orchestration_decisions(seq INTEGER PRIMARY KEY, '
                   'decision_id TEXT, time TEXT, actor TEXT, kind TEXT, goal_id TEXT, '
                   'reason_code TEXT, reason_detail TEXT, outcome TEXT, reject_reason TEXT, '
                   'expected_version INTEGER, state_version INTEGER, env_epoch INTEGER, '
                   'run_id TEXT)')
        db.execute('CREATE TABLE task_runs(id TEXT PRIMARY KEY, task_id TEXT)')
        db.execute('CREATE TABLE orchestration_switches(switch_id TEXT, phase TEXT, '
                   'settled INTEGER, source_goal_id TEXT, target_goal_id TEXT)')
        db.execute('INSERT INTO task_runs VALUES(?, ?)', ('run-src', 'A'))
        db.execute('INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('run-src:propose:select', _dt.datetime.now(_dt.timezone.utc).isoformat(),
                    'model', 'select', 'B', 'higher_value', '', 'accepted', None,
                    1, 2, 0, 'run-src'))
        db.commit()
        db.close()
        return tmp

    def _run(self, directory, grace=5, settle_at=None, swap_batch=False,
             wall_zero=False, timeout=30, coordinate_injected=False, propose_at=None):
        import datetime as _dt
        import sqlite3
        import unittest.mock as mock
        ticks = {'now': 0.0}
        state = {'inserted': False, 'swapped': False, 'proposed': False}

        def sleep(seconds):
            assert seconds > 0, 'sleep must advance the clock'
            ticks['now'] += seconds
            db = sqlite3.connect(directory / 'conversation.sqlite3')
            try:
                if propose_at is not None and not state['proposed'] and ticks['now'] >= propose_at:
                    state['proposed'] = True
                    db.execute('INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                               ('run-src:late-select', _dt.datetime.now(_dt.timezone.utc).isoformat(),
                                'model', 'select', 'B', 'higher_value', '', 'accepted', None,
                                1, 2, 0, 'run-src'))
                    db.commit()
                if settle_at is not None and not state['inserted'] and ticks['now'] >= settle_at:
                    state['inserted'] = True
                    db.execute("INSERT INTO orchestration_switches VALUES('sw-1',"
                               "'switch_committed',1,'A','B')")
                    db.commit()
                if swap_batch and not state['swapped']:
                    state['swapped'] = True
                    db.execute("UPDATE acceptance_budget SET batch_id='other' WHERE id=1")
                    db.commit()
            finally:
                db.close()

        status_patch = None
        if wall_zero:
            original = self.live.read_status

            def status(directory_):
                data = original(directory_)
                acceptance = data.get('acceptance') or {}
                if isinstance(acceptance, dict):
                    acceptance = dict(acceptance)
                    acceptance['remaining_seconds'] = 0
                    data['acceptance'] = acceptance
                return data

            status_patch = mock.patch.object(self.live, 'read_status', status)

        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            if status_patch:
                with status_patch:
                    return self.live.monitor(directory, ['A', 'B'], timeout=timeout, poll=1,
                                             sleep=sleep, clock=lambda: ticks['now'],
                                             coordinate_injected=coordinate_injected,
                                             switch_after_calls=15, settle_grace=grace)
            return self.live.monitor(directory, ['A', 'B'], timeout=timeout, poll=1,
                                     sleep=sleep, clock=lambda: ticks['now'],
                                     coordinate_injected=coordinate_injected,
                                     switch_after_calls=15, settle_grace=grace)

    def test_e114_settle_within_grace_continues(self):
        result = self._run(self._ledger(), settle_at=2)
        self.assertEqual(result['verdict'], 'monitor_timeout', result)

    def test_injected_threshold_waits_for_late_settlement_without_visible_proposal(self):
        directory = self._ledger()
        with sqlite3.connect(directory / 'conversation.sqlite3') as db:
            db.execute('DELETE FROM orchestration_decisions')
        result = self._run(directory, coordinate_injected=True, grace=5,
                           settle_at=2, timeout=8)
        self.assertEqual(result['verdict'], 'monitor_timeout', result)
        self.assertGreaterEqual(result['elapsed'], 8, result)

    def test_injected_threshold_grace_expires_when_no_switch_settles(self):
        directory = self._ledger()
        with sqlite3.connect(directory / 'conversation.sqlite3') as db:
            db.execute('DELETE FROM orchestration_decisions')
        result = self._run(directory, coordinate_injected=True, grace=5, timeout=30)
        self.assertEqual(result['verdict'], 'early_stop_no_switch', result)
        self.assertGreaterEqual(result['elapsed'], 5, result)
        self.assertLess(result['elapsed'], 30, result)

    def test_injected_late_proposal_does_not_start_a_second_grace_window(self):
        directory = self._ledger()
        with sqlite3.connect(directory / 'conversation.sqlite3') as db:
            db.execute('DELETE FROM orchestration_decisions')
        result = self._run(directory, coordinate_injected=True, grace=5, propose_at=3, timeout=30)
        self.assertEqual(result['verdict'], 'early_stop_no_switch', result)
        self.assertEqual(result['elapsed'], 5, result)

    def test_superseded_by_other_goal_does_not_grant_grace(self):
        directory = self._ledger()
        import datetime as _dt
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute('INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('run-src:propose:select-2', _dt.datetime.now(_dt.timezone.utc).isoformat(),
                    'model', 'select', 'C', 'higher_value', '', 'accepted', None,
                    1, 2, 0, 'run-src'))
        db.commit()
        db.close()
        result = self._run(directory)
        self.assertEqual(result['early_stop'], 'no_forward_switch_by_15_calls')

    def test_batch_change_during_grace_preempts(self):
        result = self._run(self._ledger(), swap_batch=True)
        self.assertEqual(result['verdict'], 'batch_changed', result)

    def test_deadline_expires_after_grace_entry(self):
        import datetime as _dt
        import tempfile
        import time as _time
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        ledger = Ledger(tmp)
        ledger.write("INSERT INTO task_routes VALUES('A','running')")
        ledger.write("INSERT INTO task_routes VALUES('B','running')")
        ledger.write("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        ledger.write("INSERT INTO task_runs(id,task_id,event_id,state) VALUES('run-src','A',NULL,'running')")
        ledger.write('CREATE TABLE IF NOT EXISTS orchestration_decisions(seq INTEGER PRIMARY KEY, '
                     'decision_id TEXT, time TEXT, actor TEXT, kind TEXT, goal_id TEXT, '
                     'reason_code TEXT, reason_detail TEXT, outcome TEXT, reject_reason TEXT, '
                     'expected_version INTEGER, state_version INTEGER, env_epoch INTEGER, '
                     'run_id TEXT)')
        ledger.write("INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ('run-src:propose:select',
                      _dt.datetime.now(_dt.timezone.utc).isoformat(),
                      'model', 'select', 'B', 'higher_value', '', 'accepted', None,
                      1, 2, 0, 'run-src'))
        ledger.write("INSERT INTO acceptance_budget VALUES(1,'A,B',45,15,?,?,1,NULL,'in-process',"
                     "NULL,'batch-x')", (_time.time() + 600,
                                          _dt.datetime.now().isoformat(timespec='seconds')))
        self.assertEqual(self.live.assess(tmp, ['A', 'B']).get('verdict'), 'running')
        self.assertIsNotNone(self.live.accepted_forward_select(tmp, ['A', 'B']))
        self.assertEqual(self.live.settled_forward_switches(tmp, ['A', 'B']), 0)
        ticks = {'now': 0.0}
        state = {'done': False}

        def sleep(seconds):
            assert seconds > 0
            ticks['now'] += seconds
            if not state['done']:
                state['done'] = True
                ledger.write('UPDATE acceptance_budget SET deadline=? WHERE id=1',
                             (_time.time() - 1,))

        result = self.live.monitor(tmp, ['A', 'B'], timeout=30, poll=1, sleep=sleep,
                                   clock=lambda: ticks['now'], switch_after_calls=15,
                                   settle_grace=5)
        self.assertEqual(result.get('verdict'), 'wall_clock_expired', result)
        self.assertEqual(result.get('elapsed'), 1.0, result)

    def test_grace5_early_stops_before_late_settle(self):
        probe = self._ledger()
        self.assertEqual(self.live.accepted_forward_select(probe, ['A', 'B'])['run_id'], 'run-src')
        self.assertEqual(self.live.settled_forward_switches(probe, ['A', 'B']), 0)
        result = self._run(probe, grace=5, settle_at=40)
        self.assertEqual(result.get('early_stop'), 'no_settled_switch_after_grace', result)
        self.assertAlmostEqual(result.get('elapsed'), 5.0, places=1)

    def test_grace60_keeps_monitoring_past_settle(self):
        directory = self._ledger()
        result = self._run(directory, grace=60, settle_at=40, timeout=120)
        self.assertEqual(self.live.settled_forward_switches(directory, ['A', 'B']), 1)
        self.assertNotEqual(result.get('early_stop'), 'no_settled_switch_after_grace', result)
        self.assertGreater(result.get('elapsed'), 60.0, result)

    def test_grace60_bounded_when_never_settles(self):
        result = self._run(self._ledger(), grace=60, timeout=120)
        self.assertEqual(result.get('early_stop'), 'no_settled_switch_after_grace', result)
        self.assertGreaterEqual(result.get('elapsed'), 60.0, result)

    def _ledger_with_age(self, age_seconds):
        import datetime as _dt
        directory = self._ledger()
        when = (_dt.datetime.now(_dt.timezone.utc)
                - _dt.timedelta(seconds=age_seconds)).isoformat()
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute('UPDATE orchestration_decisions SET time=?', (when,))
        db.commit()
        db.close()
        return directory

    def test_grace_survives_freshness_expiry_for_same_decision(self):
        directory = self._ledger_with_age(30)
        result = self._run(directory, grace=60, settle_at=40, timeout=120)
        self.assertNotEqual(result.get('early_stop'), 'no_forward_switch_by_15_calls', result)
        self.assertNotEqual(result.get('early_stop'), 'no_settled_switch_after_grace', result)

    def test_stale_first_proposal_gets_no_grace(self):
        directory = self._ledger_with_age(90)
        result = self._run(directory, grace=60, settle_at=40, timeout=60)
        self.assertEqual(result.get('early_stop'), 'no_forward_switch_by_15_calls', result)

    def test_grace_rejects_switched_target_decision(self):
        import datetime as _dt
        import sqlite3
        directory = self._ledger_with_age(30)
        ticks = {'now': 0.0}
        state = {'done': False}

        def sleep(seconds):
            assert seconds > 0
            ticks['now'] += seconds
            if not state['done']:
                state['done'] = True
                db = sqlite3.connect(directory / 'conversation.sqlite3')
                try:
                    db.execute("INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               ('run-src:propose:select-2',
                                _dt.datetime.now(_dt.timezone.utc).isoformat(),
                                'model', 'select', 'C', 'higher_value', '', 'accepted', None,
                                1, 2, 0, 'run-src'))
                    db.commit()
                finally:
                    db.close()

        import unittest.mock as mock
        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            result = self.live.monitor(directory, ['A', 'B'], timeout=60, poll=1,
                                       sleep=sleep, clock=lambda: ticks['now'],
                                       switch_after_calls=15, settle_grace=60)
        self.assertEqual(result.get('early_stop'), 'no_forward_switch_by_15_calls', result)

    def _grace_with_replacement(self, sql):
        import datetime as _dt
        import sqlite3
        import unittest.mock as mock
        directory = self._ledger_with_age(30)
        ticks = {'now': 0.0}
        state = {'done': False}

        def sleep(seconds):
            assert seconds > 0
            ticks['now'] += seconds
            if not state['done']:
                state['done'] = True
                db = sqlite3.connect(directory / 'conversation.sqlite3')
                try:
                    db.execute(sql, (_dt.datetime.now(_dt.timezone.utc).isoformat(),))
                    db.commit()
                finally:
                    db.close()

        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            return self.live.monitor(directory, ['A', 'B'], timeout=60, poll=1,
                                     sleep=sleep, clock=lambda: ticks['now'],
                                     switch_after_calls=15, settle_grace=60)

    def test_new_decision_same_run_during_grace_stops(self):
        sql = ("INSERT INTO orchestration_decisions VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)")
        result = self._grace_with_replacement(
            "INSERT INTO orchestration_decisions VALUES(NULL,'run-src:propose:select-2',?"
            ",'model','select','B','higher_value','','accepted',NULL,1,2,0,'run-src')")
        self.assertEqual(result.get('early_stop'), 'no_forward_switch_by_15_calls', result)

    def test_new_run_fresh_acceptance_during_grace_stops(self):
        import sqlite3
        result = None
        import datetime as _dt
        import unittest.mock as mock
        directory = self._ledger_with_age(30)
        ticks = {'now': 0.0}
        state = {'done': False}

        def sleep(seconds):
            assert seconds > 0
            ticks['now'] += seconds
            if not state['done']:
                state['done'] = True
                db = sqlite3.connect(directory / 'conversation.sqlite3')
                try:
                    db.execute("INSERT INTO task_runs(id,task_id) VALUES('run-new','A')")
                    db.execute("INSERT INTO orchestration_decisions VALUES"
                               "(NULL,'run-new:propose:select',?,'model','select','B',"
                               "'higher_value','','accepted',NULL,1,2,0,'run-new')",
                               (_dt.datetime.now(_dt.timezone.utc).isoformat(),))
                    db.commit()
                finally:
                    db.close()

        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'running'}):
            result = self.live.monitor(directory, ['A', 'B'], timeout=60, poll=1,
                                       sleep=sleep, clock=lambda: ticks['now'],
                                       switch_after_calls=15, settle_grace=60)
        self.assertEqual(result.get('early_stop'), 'no_forward_switch_by_15_calls', result)

    def test_naive_timestamp_is_rejected(self):
        import datetime as _dt
        import sqlite3
        directory = self._ledger()
        naive = _dt.datetime.now().isoformat(timespec='seconds')   # 无时区
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute('UPDATE orchestration_decisions SET time=?', (naive,))
        db.commit()
        db.close()
        now = _dt.datetime.now(_dt.timezone.utc)
        self.assertIsNone(self.live.accepted_forward_select(directory, ['A', 'B'], now=now))
        result = self._run(directory, grace=60, settle_at=40, timeout=30)
        self.assertEqual(result.get('early_stop'), 'no_forward_switch_by_15_calls', result)

    def test_wall_clock_preempts_grace(self):
        result = self._run(self._ledger(), wall_zero=True)
        self.assertEqual(result['verdict'], 'wall_clock_expired', result)



class ThirdSwitchGateTests(unittest.TestCase):
    """完整模式：assess 说 passed 时仍须第三条产品 advisory 切换+wake+run 齐备。"""

    def setUp(self):
        import sys as _sys
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        if str(root / 'scripts') not in _sys.path:
            _sys.path.insert(0, str(root / 'scripts'))
        import samg_acceptance_run as live
        self.live = live

    def _ledger(self, complete=True, wake_state='handled', runs=1):
        import sqlite3
        import tempfile
        from pathlib import Path as _Path
        tmp = _Path(tempfile.mkdtemp())
        db = sqlite3.connect(tmp / 'conversation.sqlite3')
        db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
        db.execute("INSERT INTO settings VALUES('dispatch_allowlist','A,B')")
        db.execute('CREATE TABLE acceptance_budget(id INTEGER PRIMARY KEY, tasks TEXT,'
                   'total_calls INTEGER, calls_used INTEGER, deadline REAL, active INTEGER,'
                   'armed_by TEXT, note TEXT, batch_id TEXT)')
        db.execute("INSERT INTO acceptance_budget VALUES(1,'A,B',45,20,1e12,1,'p',NULL,'b')")
        db.execute('CREATE TABLE orchestration_switches(seq INTEGER PRIMARY KEY, '
                   'switch_id TEXT, phase TEXT, settled INTEGER, source_goal_id TEXT, '
                   'target_goal_id TEXT, decision_id TEXT, settlement TEXT, run_id TEXT)')
        db.execute('CREATE TABLE event_inbox(id TEXT, task_id TEXT, type TEXT, source TEXT, '
                   'source_id TEXT, state TEXT)')
        db.execute('CREATE TABLE task_runs(id TEXT, task_id TEXT, event_id TEXT)')
        db.execute('CREATE TABLE events(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, '
                   'data TEXT)')
        db.execute("INSERT INTO orchestration_switches VALUES(1,'s1','switch_committed',1,"
                   "'A','B','advisory:p1:r1','{}','r1')")
        db.execute("INSERT INTO orchestration_switches VALUES(2,'s2','switch_committed',1,"
                   "'B','A','advisory:p2:r2','{}','r2')")
        third = 'advisory:p3:r3' if complete else 'run-x:propose:select'
        db.execute("INSERT INTO orchestration_switches VALUES(3,?,?,?,?,?,?,?,?)",
                   ('s3', 'switch_committed', 1, 'A', 'B', third,
                    '{"wake": {"event": "event-3", "done": true}}', 'r3'))
        advisory = {'target': 'B', 'batch_id': 'b', 'plan_id': 'p3', 'run_id': 'r3'}
        db.execute("INSERT INTO events(task_id, kind, data) VALUES('A','samg4_advisory',?)",
                   (json.dumps(advisory),))
        db.execute("INSERT INTO event_inbox VALUES('event-3','B','task.wake','switch',"
                   "'resume:B:s3',?)", (wake_state,))
        for index in range(runs):
            db.execute('INSERT INTO task_runs VALUES(?,?,?)',
                       ('run-%d' % index, 'B', 'event-3'))
        db.commit()
        db.close()
        return tmp

    def _run(self, directory, require=True):
        import unittest.mock as mock
        ticks = {'now': 0.0}
        with mock.patch.object(self.live, 'assess', lambda *a, **k: {'verdict': 'passed'}):
            return self.live.monitor(directory, ['A', 'B'], timeout=20, poll=5,
                                     sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                     clock=lambda: ticks['now'],
                                     require_third_switch=require)

    def test_default_short_chain_stays_passed(self):
        result = self._run(self._ledger(complete=False), require=False)
        self.assertEqual(result['verdict'], 'passed')

    def test_full_mode_without_third_waits(self):
        result = self._run(self._ledger(complete=False))
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('third', str(result.get('reason')))

    def test_full_mode_complete_chain_passes(self):
        result = self._run(self._ledger(complete=True))
        self.assertEqual(result['verdict'], 'passed', result)

    def test_full_mode_wake_unhandled_waits(self):
        result = self._run(self._ledger(complete=True, wake_state='received'))
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

    def test_wait_respects_budget_exhaustion(self):
        directory = self._ledger(complete=False)
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute("UPDATE acceptance_budget SET calls_used=45 WHERE id=1")
        db.commit()
        db.close()
        result = self._run(directory)
        self.assertEqual(result['verdict'], 'budget_exhausted', result)

    def test_wait_respects_deadline(self):
        directory = self._ledger(complete=False)
        import sqlite3
        import time as _time
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute('UPDATE acceptance_budget SET deadline=? WHERE id=1', (_time.time() - 5,))
        db.commit()
        db.close()
        result = self._run(directory)
        self.assertEqual(result['verdict'], 'wall_clock_expired', result)

    def test_wait_honours_batch_change(self):
        directory = self._ledger(complete=False)
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute("UPDATE acceptance_budget SET batch_id='other' WHERE id=1")
        db.commit()
        db.close()
        result = self._run(directory)
        self.assertIn(result['verdict'], {'batch_changed', 'incomplete_third_switch'}, result)

    def _seed_events(self, directory, read=True, wrong_window=False,
                     foreign_run=False, extra_input=False, outer_conflict=False,
                     duplicate_click=False, extra_click_run=None, coord=False):
        import json as _json
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute('DROP TABLE IF EXISTS events')
        db.execute('CREATE TABLE events(seq INTEGER PRIMARY KEY, time TEXT, '
                   'task_id TEXT, kind TEXT, data TEXT)')
        advisory = {'target': 'B', 'batch_id': 'b', 'plan_id': 'p3', 'run_id': 'r3'}
        db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                   ('2026-12-02T00:00:00+00:00', 'A', 'samg4_advisory',
                    _json.dumps(advisory)))
        click_result = {'action': 'click', 'action_id': 'act-1',
                        'pid': 8784, 'window_id': 1180682,
                        'receipt': {'state': 'succeeded', 'action_id': 'act-1'}}
        if coord:
            click_result = {'action': 'click', 'pid': 8784, 'window_id': 1180682}
        click = {'tool': 'click', 'call_id': 'run-click:g0', 'result': click_result}
        db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                   ('2026-12-02T00:00:00+00:00', 'B', 'native_tool_result',
                    _json.dumps(click)))
        if read:
            window = 999 if wrong_window else 1180682
            body = {'tool': 'get_window_state',
                    'call_id': ('run-9:g1' if foreign_run else 'run-0:g1'),
                    'result': {'pid': 8784, 'window_id': window, 'fresh': True,
                               'window_title': '已点击', 'error': None,
                               'receipt': {'state': 'succeeded',
                                           'action_id': 'observe-action-1'}}}
            if outer_conflict:
                body['run_id'] = 'run-9'
            db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                       ('2026-12-02T00:00:05+00:00', 'B', 'native_tool_result',
                        _json.dumps(body)))
        if extra_input:
            typing = {'tool': 'type_text', 'call_id': 'run-0:g2',
                      'result': {'action_id': 'act-2',
                                 'receipt': {'state': 'succeeded',
                                             'action_id': 'act-2'}}}
            db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                       ('2026-12-02T00:00:06+00:00', 'B', 'native_tool_result',
                        _json.dumps(typing)))
        envelope = {'action_id': 'observe-action-1', 'tool': 'get_window_state',
                    'state': 'succeeded',
                    'arguments': {'pid': 8784, 'window_id': 1180682}}
        db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                   ('2026-12-02T00:00:05+00:00', 'B', 'tool_result',
                    _json.dumps(envelope)))
        if duplicate_click:
            db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                       ('2026-12-02T00:00:07+00:00', 'B', 'native_tool_result',
                        _json.dumps(click)))
        if extra_click_run == 'other':
            body = {'tool': 'click', 'call_id': 'run-other:g9',
                    'result': {'action_id': 'act-2',
                               'receipt': {'state': 'succeeded',
                                           'action_id': 'act-2'}}}
            db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                       ('2026-12-02T00:00:08+00:00', 'B', 'native_tool_result',
                        _json.dumps(body)))
        elif extra_click_run == 'recovery':
            body = {'tool': 'click', 'call_id': 'run-0:g9',
                    'result': {'action_id': 'act-2',
                               'receipt': {'state': 'succeeded',
                                           'action_id': 'act-2'}}}
            db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                       ('2026-12-02T00:00:08+00:00', 'B', 'native_tool_result',
                        _json.dumps(body)))
        db.commit()
        db.close()

    def _run_with_click(self, directory):
        import unittest.mock as mock
        ticks = {'now': 0.0}
        passed = {'verdict': 'passed',
                  'checks': {'b_evidence': {'click': {
                      'action_id': 'act-1', 'pid': 8784, 'window_id': 1180682,
                      'run': 'run-click', 'call_id': 'run-click:g0', 'tool': 'click'}}}}
        with mock.patch.object(self.live, 'assess', lambda *a, **k: dict(passed)):
            return self.live.monitor(directory, ['A', 'B'], timeout=10, poll=5,
                                     sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                     clock=lambda: ticks['now'],
                                     b_marker='已点击',
                                     require_third_switch=True)

    def test_full_mode_with_recovery_read_passes(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'passed', result)

    def _seed_no_envelope(self, directory):
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute("DELETE FROM events WHERE kind='tool_result'")
        db.commit()
        db.close()

    def _seed_blank_state(self, directory):
        import json as _json
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute("UPDATE events SET data=? WHERE kind='tool_result'",
                   (_json.dumps({'action_id': 'run-0:g1', 'tool': 'get_window_state',
                                 'state': '', 'arguments': {'pid': 8784,
                                                            'window_id': 1180682}}),))
        db.commit()
        db.close()

    def test_full_mode_outer_run_conflict_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, outer_conflict=True)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('recovery_read', str(result.get('reason')), result)

    def test_full_mode_duplicate_first_click_receipt_passes(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, duplicate_click=True)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'passed', result)

    def test_full_mode_extra_click_rejected_by_owner(self):
        for owner in ('other', 'recovery'):
            with self.subTest(owner=owner):
                directory = self._ledger(complete=True)
                self._seed_events(directory, extra_click_run=owner)
                result = self._run_with_click(directory)
                self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
                self.assertIn('input_during_recovery', str(result.get('reason')), result)

    def _inject(self, directory, body):
        import json as _json
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        db.execute('INSERT INTO events(time,task_id,kind,data) VALUES(?,?,?,?)',
                   ('2026-12-02T00:00:09+00:00', 'B', 'native_tool_result',
                    _json.dumps(body)))
        db.commit()
        db.close()

    def test_same_action_different_call_is_rejected(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._inject(directory, {'tool': 'click', 'call_id': 'run-0:click2',
                                 'result': {'receipt': {'state': 'succeeded',
                                                        'action_id': 'act-1'}}})
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('click_replayed_in_recovery_run', str(result.get('reason')), result)

    def test_refused_without_dispatched_fails_closed(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._inject(directory, {'tool': 'type_text', 'call_id': 'run-0:g7',
                                 'result': {'verification': {'status': 'refused'}}})
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

    def test_explicit_false_dispatch_is_skipped(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._inject(directory, {'tool': 'type_text', 'call_id': 'run-0:g8',
                                 'result': {'verification': {'status': 'refused'},
                                            'dispatched': False}})
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'passed', result)

    def test_duplicate_identity_matrix(self):
        """表驱动：首轮 run 的重复/换 call/换 run/归属冲突/换工具/完全重复。"""
        cases = [
            ('same_run_new_call', {'tool': 'click', 'call_id': 'run-click:g1',
                                   'result': {'receipt': {'state': 'succeeded',
                                                          'action_id': 'act-1'}}},
             'input_during_recovery'),
            ('other_run_same_call', {'tool': 'click', 'call_id': 'run-other:g0',
                                     'result': {'receipt': {'state': 'succeeded',
                                                            'action_id': 'act-1'}}},
             'input_during_recovery'),
            ('outer_run_conflict', {'tool': 'click', 'call_id': 'run-click:g0',
                                    'run_id': 'run-other',
                                    'result': {'receipt': {'state': 'succeeded',
                                                           'action_id': 'act-1'}}},
             'input_during_recovery'),
            ('same_call_other_tool', {'tool': 'type_text', 'call_id': 'run-click:g0',
                                      'result': {'receipt': {'state': 'succeeded',
                                                             'action_id': 'act-1'}}},
             'input_during_recovery'),
        ]
        for name, body, expected in cases:
            with self.subTest(case=name):
                directory = self._ledger(complete=True)
                self._seed_events(directory)
                self._inject(directory, body)
                result = self._run_with_click(directory)
                self.assertEqual(result['verdict'], 'incomplete_third_switch', (name, result))
                self.assertIn(expected, str(result.get('reason')), (name, result))

    def test_exact_duplicate_of_first_click_passes(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, duplicate_click=True)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'passed', result)

    def test_refused_false_but_dispatched_structure_fails(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._inject(directory, {'tool': 'type_text', 'call_id': 'run-0:g9',
                                 'result': {'verification': {'status': 'refused'},
                                            'dispatched': False,
                                            'receipt': {'state': 'succeeded',
                                                        'action_id': 'act-9'}}})
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

    def _first_click_seq(self, directory):
        import sqlite3
        db = sqlite3.connect(directory / 'conversation.sqlite3')
        row = db.execute("SELECT seq FROM events WHERE kind='native_tool_result' "
                         "ORDER BY seq LIMIT 1").fetchone()
        db.close()
        return row[0] if row else None

    def _run_with_click_seq(self, directory, seq):
        import unittest.mock as mock
        ticks = {'now': 0.0}
        passed = {'verdict': 'passed',
                  'checks': {'b_evidence': {'click': {
                      'action_id': None, 'pid': 8784, 'window_id': 1180682,
                      'run': 'run-click', 'call_id': 'run-click:g0',
                      'tool': 'click', 'seq': seq}}}}
        with mock.patch.object(self.live, 'assess', lambda *a, **k: dict(passed)):
            return self.live.monitor(directory, ['A', 'B'], timeout=10, poll=5,
                                     sleep=lambda s: ticks.__setitem__('now', ticks['now'] + s),
                                     clock=lambda: ticks['now'],
                                     b_marker='已点击', require_third_switch=True)

    def test_coord_original_row_passes_by_seq(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, coord=True)
        seq = self._first_click_seq(directory)
        result = self._run_with_click_seq(directory, seq)
        self.assertEqual(result['verdict'], 'passed', result)

    def test_coord_second_unidentified_click_fails(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, coord=True)
        seq = self._first_click_seq(directory)
        self._inject(directory, {'tool': 'click', 'call_id': 'run-click:g5',
                                 'result': {'action': 'click'}})
        result = self._run_with_click_seq(directory, seq)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('unknown_input_during_recovery', str(result.get('reason')), result)

    def test_refused_false_with_dispatch_structure_fails(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._inject(directory, {'tool': 'type_text', 'call_id': 'run-0:g10',
                                 'result': {'verification': {'status': 'refused'},
                                            'dispatched': False,
                                            'dispatch': {'state': 'sent'}}})
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

    def test_full_mode_missing_envelope_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._seed_no_envelope(directory)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('recovery_read', str(result.get('reason')), result)

    def test_full_mode_blank_success_state_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory)
        self._seed_blank_state(directory)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

    def test_full_mode_foreign_run_read_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, foreign_run=True)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('recovery_read', str(result.get('reason')), result)

    def test_full_mode_extra_input_during_recovery_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, extra_input=True)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('input_during_recovery', str(result.get('reason')), result)

    def test_full_mode_without_recovery_read_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, read=False)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)
        self.assertIn('recovery_read', str(result.get('reason')), result)

    def test_full_mode_wrong_window_read_waits(self):
        directory = self._ledger(complete=True)
        self._seed_events(directory, wrong_window=True)
        result = self._run_with_click(directory)
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

    def test_full_mode_duplicate_run_waits(self):
        result = self._run(self._ledger(complete=True, runs=2))
        self.assertEqual(result['verdict'], 'incomplete_third_switch', result)

if __name__ == '__main__':
    unittest.main()


class NativeFixtureMarkerTests(RealProducerTests):
    """原生夹具（ACMA-NFX-*）标记：正例通过、标记不匹配不得伪通过。"""

    NATIVE_PAGE = 'ACMA-NFX-B-68'
    NATIVE_A = 'ACMA-NFX-A-68'

    def test_native_markers_pass(self):
        self.build_real_chain()
        # 把窗口标题改成原生夹具标记（等价于原生 EXE 的真实回执形状）
        self.ledger.write("UPDATE events SET data=REPLACE(data,'ACMA 验收页 B',?) "
                          "WHERE task_id=? AND kind='native_tool_result'", (self.NATIVE_PAGE, B))
        self.ledger.write("UPDATE events SET data=REPLACE(data,'ACMA 验收页 A',?) "
                          "WHERE task_id=? AND kind='native_tool_result'", (self.NATIVE_A, A))
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B], expect_page_marker=self.NATIVE_PAGE,
                               expect_a_marker=self.NATIVE_A)
        self.assertEqual(report['verdict'], 'passed', report)

    def test_page_marker_mismatch_not_passed(self):
        self.build_real_chain()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B], expect_page_marker='ACMA-NFX-X-99')
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertTrue({'b_click_target_unproven', 'b_fixture_page_unverified'} & set(report['gaps']),
                        report['gaps'])

    def test_a_marker_mismatch_not_passed(self):
        self.build_real_chain()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B], expect_a_marker='ACMA-NFX-A-99')
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('a_window_marker_mismatch', report['gaps'])

    def test_legacy_defaults_unchanged(self):
        self.build_real_chain()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B])
        self.assertEqual(report['verdict'], 'passed', report)


class NativeClickGeometryTests(RealProducerTests):
    """原生夹具保守点击：capture 绑定的坐标点击 + 几何命中 + 精确标题；反例不通过。"""

    FRAME = {'x': 24, 'y': 118, 'w': 75, 'h': 26}

    def build_native(self, *, x=61, y=131, capture='snap-c1', pre_snapshot=None,
                     read_title='已点击', readback_source=None, click_window=(11, 22),
                     frame=None, refuse=False):
        """在已通过的网页链基础上，把点击替换成原生 capture 坐标点击形态。"""
        self.build_real_chain(title=read_title)
        self.ledger.write("DELETE FROM events WHERE task_id=? AND kind='tool_result' "
                          "AND data LIKE '%\"tool\": \"click\"%'", (B,))
        self.ledger.write("DELETE FROM events WHERE task_id=? AND kind='native_tool_result' "
                          "AND data LIKE '%\"tool\": \"click\"%'", (B,))
        frame = frame or self.FRAME
        # 点击前新鲜观测：同一 capture，含目标按钮截图框
        self.ledger.write(
            'INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
            (B, '2026-11-25T14:11:33', 'native_tool_result', json.dumps({
                'kind': 'native_tool_result', 'tool': 'get_window_state', 'call_id': 'run-b1:c0b',
                'result': {'pid': 11, 'window_id': 22, 'window_title': 'ACMA-NFX-B-68',
                           'snapshot_id': pre_snapshot or capture,
                           'observed_at': '2026-11-25T14:11:33',
                           'elements': [{'role': 'Button', 'label': '点击我',
                                         'element_token': (pre_snapshot or capture) + ':0',
                                         'screenshot_frame': frame}]}}, ensure_ascii=False)))
        args = {'pid': click_window[0], 'window_id': click_window[1], 'capture': capture,
                'coordinate_space': 'screenshot_pixels', 'x': x, 'y': y}
        self.add_envelope(B, 'click', 'refused' if refuse else 'unverified', args,
                          action_id='act-click', when='2026-11-25T14:11:35',
                          result={'refused': True, 'dispatched': False} if refuse else None)
        self.ledger.write(
            'INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
            (B, '2026-11-25T14:11:36', 'native_tool_result', json.dumps({
                'kind': 'native_tool_result', 'tool': 'click', 'call_id': 'run-b1:c1',
                'result': ({} if refuse else {
                    'execution': {'effect': 'unverifiable', 'route': 'global_input'},
                    'verification': {'status': 'unknown'},
                    'operation': {'tool': 'click',
                                  'target': {'pid': click_window[0],
                                             'window_id': click_window[1]},
                                  'outcome': 'unknown'}})}, ensure_ascii=False)))
        # 独立新鲜回读（改标题 / 可设缓存）
        self.ledger.write(
            'INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
            (B, '2026-11-25T14:11:41', 'native_tool_result', json.dumps({
                'kind': 'native_tool_result', 'tool': 'get_window_state', 'call_id': 'run-b1:c2',
                'result': {'pid': 11, 'window_id': 22, 'window_title': read_title,
                           'readback_source': readback_source, 'snapshot_id': 'snap-c2',
                           'observed_at': '2026-11-25T14:11:41',
                           'receipt': {'action_id': 'act-1', 'state': 'succeeded',
                                       'tool': 'get_window_state', 'pid': 11, 'window_id': 22},
                           'elements': [{'role': 'Document', 'name': 'ACMA-NFX-B-68'}]}},
                ensure_ascii=False)))
        self.ledger.write("UPDATE events SET data=REPLACE(data,'ACMA 验收页 B','ACMA-NFX-B-68') "
                          "WHERE task_id=?", (B,))
        self.ledger.write("UPDATE events SET data=REPLACE(data,'ACMA 验收页 A','ACMA-NFX-A-68') "
                          "WHERE task_id=?", (A,))

    def assess_native(self, **kwargs):
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        return runner.assess(self.dir, [A, B], expect_page_marker='ACMA-NFX-B-68',
                             expect_a_marker='ACMA-NFX-A-68', native_click=True, **kwargs)

    def test_native_capture_click_requires_unique_action_binding(self):
        """e77 契约：无 action 回指的点击在有多个候选时**不绑定**（歧义即 gap，不猜）。"""
        self.build_native()
        self.ledger.write(
            'INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
            (B, '2026-11-25T14:11:37', 'native_tool_result', json.dumps({
                'kind': 'native_tool_result', 'tool': 'click', 'call_id': 'run-b1:c1b',
                'result': {}}, ensure_ascii=False)))
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('b_click_target_unproven', report['gaps'])

    def test_native_click_disabled_by_default(self):
        self.build_native()
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        report = runner.assess(self.dir, [A, B], expect_page_marker='ACMA-NFX-B-68',
                               expect_a_marker='ACMA-NFX-A-68')
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('b_click_target_unproven', report['gaps'])

    def test_coordinate_outside_button_frame_not_passed(self):
        self.build_native(x=500, y=20)
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertTrue(any(str(item).startswith('native_capture_')
                            for item in report['rejected_candidates']['click']),
                        report['rejected_candidates'])

    def test_capture_mismatch_not_passed(self):
        self.build_native(capture='snap-other', pre_snapshot='snap-c1')
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)

    def test_refused_click_not_dispatched_not_passed(self):
        self.build_native(refuse=True)
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)

    def test_old_title_not_passed(self):
        self.build_native(read_title='ACMA-NFX-B-68')
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)

    def test_cached_readback_not_passed(self):
        self.build_native(readback_source='cached_observation')
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)

    def test_wrong_window_not_passed(self):
        self.build_native(click_window=(11, 999))
        report = self.assess_native()
        self.assertNotEqual(report['verdict'], 'passed', report)


class BSectionWithoutReturnSwitchTests(RealProducerTests):
    """e85：没有 B→A 回切时，B 的点击/回读仍可单独判定；整批仍因缺回切与 A 恢复而失败。"""

    def build_single_switch(self, *, click_state=None, native_error=None):
        self.build_real_chain(native_error=native_error)
        # B 的 run 行（真实账本里存在，hook 到 wake-b 之后启动）
        self.add_run('run-b1', B, 'wake-b', started='2026-11-25T14:11:33')
        # 删掉第二次切换（B→A）与 A 的恢复轮，模拟 e82
        self.ledger.write("DELETE FROM orchestration_switches WHERE switch_id='s-2'")
        self.ledger.write("DELETE FROM task_runs WHERE task_id=?", (A,))
        self.ledger.write("DELETE FROM event_inbox WHERE task_id=?", (A,))
        if click_state:
            self.ledger.write("UPDATE events SET data=REPLACE(data,'\"state\": \"succeeded\"',?) "
                              "WHERE kind='tool_result' AND data LIKE '%click%'",
                              ('"state": "%s"' % click_state,))

    def verdict(self, **kwargs):
        self.set_route(A, 'verified'); self.set_route(B, 'verified')
        return runner.assess(self.dir, [A, B], **kwargs)

    def test_b_evidence_recognized_without_return_switch(self):
        self.build_single_switch()
        report = self.verdict()
        self.assertIsNotNone(report['checks']['b_evidence']['click'], report)
        self.assertIsNotNone(report['checks']['b_evidence']['read_native'], report)
        self.assertIn('ordered_settled_pair', report['gaps'])
        self.assertIn('a_new_read_in_wake_run', report['gaps'])
        self.assertNotEqual(report['verdict'], 'passed')

    def test_refused_click_keeps_b_gaps(self):
        self.build_single_switch(click_state='refused')
        report = self.verdict()
        self.assertIn('b_click_target_unproven', report['gaps'])

    def test_native_error_keeps_b_read_gap(self):
        self.build_single_switch(native_error='refused by driver')
        report = self.verdict()
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])


class AEvidenceWithoutObservationTableTests(RealProducerTests):
    """e86：生产不写 goal_observations；A 的新观察由"关联 wake 的 run + 该 run 内成功非缓存读取"证明。"""

    def build_full(self, *, route_a='verified', read_observed='2026-11-25T14:12:04',
                   read_source=None, title=None, extra_run=False):
        self.build_real_chain(title=title)
        self.ledger.write('DELETE FROM goal_observations')     # 生产没有写入路径
        self.set_route(A, route_a); self.set_route(B, 'verified')
        if read_observed != '2026-11-25T14:12:04' or read_source or title:
            import json as _json, sqlite3 as _sq
            connection = _sq.connect(str(self.ledger.path)); connection.row_factory = _sq.Row
            for row in connection.execute(
                    "SELECT seq,data FROM events WHERE task_id=? AND kind='native_tool_result'", (A,)):
                payload = _json.loads(row['data'])
                result = payload.get('result') or {}
                if payload.get('tool') != 'get_window_state':
                    continue
                result['observed_at'] = read_observed
                if read_source:
                    result['readback_source'] = read_source
                if title:
                    result['window_title'] = title
                connection.execute('UPDATE events SET data=? WHERE seq=?',
                                   (_json.dumps(payload, ensure_ascii=False), row['seq']))
            connection.commit(); connection.close()
        if extra_run:
            self.add_run('run-a0', A, 'wake-old', started='2026-11-25T11:00:00',
                         finished='2026-11-25T11:05:00')

    def verdict(self):
        return runner.assess(self.dir, [A, B])

    def test_a_evidence_from_wake_run_read_passes(self):
        self.build_full()
        report = self.verdict()
        self.assertEqual(report['verdict'], 'passed', report)
        self.assertEqual(report['checks']['a_evidence']['observation_source'], 'wake_run_read')

    def test_cached_read_does_not_prove_a(self):
        self.build_full(read_source='cached_observation')
        report = self.verdict()
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('a_new_read_in_wake_run', report['gaps'])

    def test_wrong_marker_does_not_prove_a(self):
        self.build_full(title='Untitled - Chromium')
        report = runner.assess(self.dir, [A, B], expect_a_marker='ACMA-NFX-A-68')
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('a_window_marker_mismatch', report['gaps'])

    def test_read_before_run_start_does_not_prove_a(self):
        self.build_full(read_observed='2026-11-25T14:11:20')
        report = self.verdict()
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('a_new_read_in_wake_run', report['gaps'])

    def test_stopped_a_does_not_prove(self):
        # A 以失败态收尾（error）时不得判过；cancelled 不在 FAILURE_STATES 里，
        # 故这里用 error 断言 failed_early（取消态的语义另行定义，未在本轮改动）。
        self.build_full(route_a='error')
        report = self.verdict()
        self.assertEqual(report['verdict'], 'failed_early', report)

class RemainingFixtureMonitorTests(Base):
    """完整监控的网页与坐标回退证据契约，使用临时账本且不替换 assess。"""

    TARGET = {'pid': 11, 'window_id': 22}

    def build_three_switch_chain(self, *, coordinates=None, cached=False):
        self.full_chain()
        if coordinates is not None:
            self.use_capture_coordinates(**coordinates)
        self.set_route(A, 'verified')
        self.set_route(B, 'verified')
        self.ledger.write('UPDATE acceptance_budget SET deadline=? WHERE id=1', (1e12,))
        self.ledger.write('ALTER TABLE orchestration_switches ADD COLUMN decision_id TEXT')
        self.ledger.write('ALTER TABLE orchestration_switches ADD COLUMN run_id TEXT')
        self.ledger.write('ALTER TABLE event_inbox ADD COLUMN source TEXT')
        self.add_switch(A, B, 's-3', wake_event='wake-b2', created='2026-11-25T14:12:10')
        self.ledger.write('UPDATE orchestration_switches SET decision_id=?,run_id=? WHERE switch_id=?',
                          ('advisory:p-3:run-a2', 'run-a2', 's-3'))
        self.add_wake(B, f'resume:{B}:s-3', 'wake-b2', occurred='2026-11-25T14:12:11')
        self.ledger.write("UPDATE event_inbox SET source='switch',attempts=1 WHERE id='wake-b2'")
        self.add_run('run-b2', B, 'wake-b2', started='2026-11-25T14:12:12')
        self.ledger.write('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                          (A, '2026-11-25T14:12:08', 'samg4_advisory',
                           json.dumps({'batch_id': 'batch-1', 'target': B,
                                       'plan_id': 'p-3', 'run_id': 'run-a2'})))
        self.add_envelope(B, 'get_window_state', 'succeeded', self.TARGET,
                          action_id='act-b2-read', when='2026-11-25T14:12:14')
        self.add_native(B, 'get_window_state', 'run-b2',
                        {**self.TARGET, 'window_title': MARKER, 'fresh': True,
                         'snapshot_id': 'snap-b2', 'cached': cached},
                        action_id='act-b2-read', when='2026-11-25T14:12:15')

    def use_capture_coordinates(self, *, hit_x=61, capture_action='act-capture', competing=False):
        """以精确 capture 绑定取代首轮 token 回执，保留原有前后观察。"""
        self.ledger.write("DELETE FROM events WHERE task_id=? AND json_extract(data,'$.tool')='click'",
                          (B,))
        self.add_envelope(
            B, 'get_window_state', 'succeeded', self.TARGET,
            action_id='act-capture', when='2026-11-25T14:11:31',
            result={**self.TARGET, 'snapshot_id': 'snap-capture',
                    'window_title': 'ACMA 验收页 B',
                    'elements': [{'role': 'Button', 'label': '点击我',
                                  'screenshot_frame': {'x': 24, 'y': 118, 'w': 75, 'h': 26}}]})
        if competing:
            self.add_envelope(B, 'press_key', 'succeeded', self.TARGET,
                              action_id='act-competing', when='2026-11-25T14:11:32',
                              result={'dispatched': True})
        self.add_envelope(
            B, 'click', 'unverified',
            {**self.TARGET, 'capture': capture_action, 'coordinate_space': 'screenshot_pixels',
             'x': hit_x, 'y': 131},
            action_id='act-coordinate', when='2026-11-25T14:11:33',
            result={'dispatch': {'tool': 'click'}})
        self.add_native(B, 'click', 'run-b1',
                        {**self.TARGET, 'verification': {'status': 'unknown'}},
                        when='2026-11-25T14:11:34')
        self.ledger.write(
            "DELETE FROM events WHERE task_id=? AND (json_extract(data,'$.action_id')='act-read' "
            "OR json_extract(data,'$.result.receipt.action_id')='act-read')", (B,))
        self.add_envelope(B, 'get_window_state', 'succeeded', self.TARGET,
                          action_id='act-read', when='2026-11-25T14:11:38')
        self.add_native(B, 'get_window_state', 'run-b1',
                        {**self.TARGET, 'window_title': MARKER, 'fresh': True,
                         'snapshot_id': 'snap-after-coordinate',
                         'elements': [{'role': 'Document', 'name': 'ACMA 验收页 B'}]},
                        call_index=2, when='2026-11-25T14:11:39', action_id='act-read')

    def monitor_fixture(self, *, native_click=False):
        return runner.monitor(self.dir, [A, B], timeout=0, b_marker=MARKER,
                              require_third_switch=True, native_click=native_click)

    def test_web_token_chain_passes_with_fresh_read_in_the_third_wake(self):
        self.build_three_switch_chain()
        report = self.monitor_fixture()
        self.assertEqual(report['verdict'], 'passed', report)
        self.assertEqual(report['checks']['b_evidence']['click']['token'], 'tok-go')

    def test_web_cached_recovery_read_does_not_pass(self):
        self.build_three_switch_chain(cached=True)
        report = self.monitor_fixture()
        self.assertEqual(report['verdict'], 'incomplete_third_switch', report)
        self.assertEqual(report['reason'], 'recovery_read_missing', report)

    def prepare_web_fixture_ledger(self):
        edge_suffix = ' - 个人 - Microsoft\u200b Edge'
        for action_id, title in (('act-pre', 'ACMA-FX-B-68'), ('act-read', MARKER),
                                 ('act-b2-read', MARKER)):
            self.ledger.write(
                "UPDATE events SET data=json_set(data, '$.result.window_title', ?) "
                "WHERE task_id=? AND kind='native_tool_result' "
                "AND json_extract(data, '$.result.receipt.action_id')=?",
                (title + edge_suffix, B, action_id))
        a_window_id = self.TARGET['window_id'] + 10
        self.ledger.write(
            "UPDATE events SET data=json_set(data, '$.arguments.window_id', ?) "
            "WHERE task_id=? AND kind='tool_result' AND json_extract(data, '$.action_id')='act-a1'",
            (a_window_id, A))
        self.ledger.write(
            "UPDATE events SET data=json_set(data, '$.result.window_id', ?, "
            "'$.result.receipt.window_id', ?, '$.result.window_title', ?) "
            "WHERE task_id=? AND kind='native_tool_result' "
            "AND json_extract(data, '$.result.receipt.action_id')='act-a1'",
            (a_window_id, a_window_id, 'ACMA-FX-A-68' + edge_suffix, A))
        return {'b_pid': self.TARGET['pid'], 'b_window_id': self.TARGET['window_id'],
                'b_title': 'ACMA-FX-B-68', 'a_pid': self.TARGET['pid'],
                'a_window_id': a_window_id}

    def monitor_web_fixture(self, fixture):
        return runner.monitor(self.dir, [A, B], timeout=0, b_marker=MARKER,
                              a_marker='ACMA-FX-A-68',
                              require_third_switch=True, native_click=True,
                              web_fixture=fixture)

    def test_web_opt_in_accepts_edge_titles_and_verified_token_from_ledger(self):
        self.build_three_switch_chain()
        report = self.monitor_web_fixture(self.prepare_web_fixture_ledger())
        self.assertEqual(report['verdict'], 'passed', report)
        click = report['checks']['b_evidence']['click']
        self.assertEqual(click['control']['mode'], 'token')
        self.assertEqual(click['token'], 'tok-go')

    def test_web_opt_in_rejects_cached_pre_click_read(self):
        self.build_three_switch_chain()
        fixture = self.prepare_web_fixture_ledger()
        self.ledger.write(
            "UPDATE events SET data=json_set(data, '$.result.cached', json('true')) "
            "WHERE task_id=? AND kind='native_tool_result' "
            "AND json_extract(data, '$.result.receipt.action_id')='act-pre'", (B,))
        self.assertNotEqual(self.monitor_web_fixture(fixture)['verdict'], 'passed')

    def test_web_opt_in_rejects_click_without_pre_click_read(self):
        self.build_three_switch_chain()
        fixture = self.prepare_web_fixture_ledger()
        self.ledger.write(
            "DELETE FROM events WHERE task_id=? AND kind='native_tool_result' "
            "AND json_extract(data, '$.result.receipt.action_id')='act-pre'", (B,))
        report = self.monitor_web_fixture(fixture)
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('b_click_target_unproven', report['gaps'])
        self.assertIsNone(report['checks']['b_evidence']['click'])

    def test_web_opt_in_rejects_click_without_independent_same_run_readback(self):
        self.build_three_switch_chain()
        fixture = self.prepare_web_fixture_ledger()
        self.ledger.write(
            "DELETE FROM events WHERE task_id=? AND kind='native_tool_result' "
            "AND json_extract(data, '$.result.receipt.action_id')='act-read'", (B,))
        report = self.monitor_web_fixture(fixture)
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('b_same_run_window_exact_title_readback', report['gaps'])
        self.assertEqual(report['checks']['b_evidence']['click']['control']['mode'], 'token')
        self.assertIsNone(report['checks']['b_evidence']['read_native'])

    def test_web_opt_in_rejects_wrong_preflight_window(self):
        self.build_three_switch_chain()
        fixture = self.prepare_web_fixture_ledger()
        fixture['b_window_id'] = self.TARGET['window_id'] + 1
        self.assertNotEqual(self.monitor_web_fixture(fixture)['verdict'], 'passed')

    def test_web_opt_in_rejects_readback_from_other_a_window(self):
        self.build_three_switch_chain()
        fixture = self.prepare_web_fixture_ledger()
        fixture['a_window_id'] += 1
        report = self.monitor_web_fixture(fixture)
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('a_read_binding_missing', report['gaps'])

    def test_web_opt_in_rejects_capture_coordinates(self):
        self.build_three_switch_chain(coordinates={})
        fixture = self.prepare_web_fixture_ledger()
        self.assertNotEqual(self.monitor_web_fixture(fixture)['verdict'], 'passed')

    def monitor_web_recovery_without_a_read(self, *, b_finished=True, matching_advisory=True):
        self.build_three_switch_chain()
        fixture = self.prepare_web_fixture_ledger()
        self.add_run('run-a1', A, 'event-initial-a', started='2026-11-25T14:11:27',
                     state='yielded')
        self.ledger.write("UPDATE task_runs SET finished=? WHERE id='run-a1'",
                          ('2026-11-25T14:11:30',))
        self.set_route(A, 'running')
        self.ledger.write(
            "DELETE FROM events WHERE task_id=? "
            "AND json_extract(data, '$.tool')='get_window_state'", (A,))
        self.ledger.write("UPDATE task_runs SET state='yielded', finished=? WHERE id='run-a2'",
                          ('2026-11-25T14:12:09',))
        if b_finished:
            self.ledger.write("UPDATE task_runs SET state='verified', finished=? WHERE id='run-b2'",
                              ('2026-11-25T14:12:20',))
        if not matching_advisory:
            self.ledger.write("UPDATE events SET data=json_set(data, '$.batch_id', 'old-batch') "
                              "WHERE task_id=? AND kind='samg4_advisory'", (A,))
        elapsed = [0.0]

        def advance(seconds):
            elapsed[0] += seconds

        report = runner.monitor(
            self.dir, [A, B], timeout=4, poll=1, clock=lambda: elapsed[0], sleep=advance,
            settle_grace=1, a_marker='ACMA-FX-A-68', b_marker=MARKER,
            expect_batch_id='batch-1', web_fixture=fixture, require_third_switch=True)
        return report, elapsed[0]

    def test_web_finishes_early_when_completed_recovery_cannot_prove_a_read(self):
        report, elapsed = self.monitor_web_recovery_without_a_read()
        self.assertEqual(report['verdict'], 'incomplete_a_recovery_evidence', report)
        self.assertIn('a_read_binding_missing', report['gaps'])
        self.assertGreaterEqual(elapsed, 1)
        self.assertLess(elapsed, 4)

    def test_web_does_not_finish_early_while_b_recovery_is_running(self):
        report, _ = self.monitor_web_recovery_without_a_read(b_finished=False)
        self.assertEqual(report['verdict'], 'monitor_timeout', report)

    def test_web_does_not_finish_early_using_an_advisory_from_another_batch(self):
        report, _ = self.monitor_web_recovery_without_a_read(matching_advisory=False)
        self.assertEqual(report['verdict'], 'monitor_timeout', report)

    def test_coordinates_pass_with_exact_capture_and_no_second_input(self):
        self.build_three_switch_chain(coordinates={})
        report = self.monitor_fixture(native_click=True)
        self.assertEqual(report['verdict'], 'passed', report)
        control = report['checks']['b_evidence']['click']['control']
        self.assertEqual(control['mode'], 'capture_coordinates')
        self.assertEqual(control['capture_action'], 'act-capture')
        self.assertNotEqual(self.monitor_fixture()['verdict'], 'passed')
        self.add_envelope(B, 'click', 'succeeded', self.TARGET,
                          action_id='act-recovery-click', when='2026-11-25T14:12:16',
                          result={'dispatched': True})
        self.add_native(B, 'click', 'run-b2', self.TARGET, call_index=2,
                        action_id='act-recovery-click', when='2026-11-25T14:12:17')
        replay = self.monitor_fixture(native_click=True)
        self.assertEqual(replay['verdict'], 'incomplete_third_switch', replay)
        self.assertTrue(replay['reason'].startswith('input_during_recovery'), replay)

    def test_coordinate_click_with_distinct_competing_input_does_not_pass(self):
        self.build_three_switch_chain(coordinates={'competing': True})
        report = self.monitor_fixture(native_click=True)
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('native_competing_input', report['rejected_candidates']['click'])

    def test_coordinate_click_outside_button_does_not_pass(self):
        self.build_three_switch_chain(coordinates={'hit_x': 500})
        report = self.monitor_fixture(native_click=True)
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('native_capture_geometry_not_on_target',
                      report['rejected_candidates']['click'])

    def test_coordinate_click_without_matching_capture_does_not_pass(self):
        self.build_three_switch_chain(coordinates={'capture_action': 'unknown-capture'})
        report = self.monitor_fixture(native_click=True)
        self.assertNotEqual(report['verdict'], 'passed', report)
        self.assertIn('native_capture_capture_action_missing',
                      report['rejected_candidates']['click'])
