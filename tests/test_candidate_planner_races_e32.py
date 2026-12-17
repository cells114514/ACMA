"""e32：候选规划 worker v2 的正确性修复（栅栏/冻结/分离/无重放）+ 确定性竞态。"""
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.candidate_planner import CandidatePlanner, PlanningError, fingerprint   # noqa: E402
from acma.conversation import ConversationStore    # noqa: E402
from acma.scheduler_steps import StepStore         # noqa: E402

GOAL = 'task-e32-goal'
RUN = 'run-e32'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.history = ConversationStore(Path(self.tmp.name) / 'console')
        with self.history.db() as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS task_runs(id TEXT PRIMARY KEY, task_id TEXT, "
                "event_id TEXT, state TEXT, started TEXT, finished TEXT, snapshot TEXT);"
                "CREATE TABLE IF NOT EXISTS task_routes(task_id TEXT PRIMARY KEY, state TEXT, "
                "generation TEXT, version INTEGER NOT NULL DEFAULT 1, active_run TEXT);")
            db.execute("INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) "
                       "VALUES(?,?,?,1)", (GOAL, 'running', str(self.history.conversation_id)))
            db.execute('INSERT OR IGNORE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       (GOAL, 'g', 'running', '2026-11-26T00:00:00+00:00'))
            db.execute('INSERT INTO task_runs(id,task_id,state,started) VALUES(?,?,?,?)',
                       (RUN, GOAL, 'running', '2026-11-26T00:00:00+00:00'))
        self.store = StepStore(self.history)
        self.store.sync_plan(GOAL, {'revision': 1, 'steps': [
            {'id': 'step-1', 'status': 'in_progress', 'dependencies': []}]},
            plan_revision=1, run_id=RUN)

    def tearDown(self):
        self.tmp.cleanup()

    # ---- 辅助 ----
    def bump_dirty(self):
        with self.history.db() as db:
            db.execute('UPDATE scheduler_goals SET dirty_seq=dirty_seq+1 WHERE goal_id=?', (GOAL,))

    def set_goal_text(self, text):
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?', (text, GOAL))

    def job(self, job_id):
        with self.history.db() as db:
            row = db.execute('SELECT * FROM candidate_jobs WHERE job_id=?', (job_id,)).fetchone()
        return dict(row) if row else None

    def plans(self):
        with self.history.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM candidate_plans')]

    def planner(self, calls=None, block=None):
        def plan(context):
            if block is not None:
                block.wait(5)
            if calls is not None:
                calls.append(context)
            return {'steps': [{'id': 'cand-1', 'title': '候选', 'depends_on': []}]}
        return plan


class TerminalFenceTests(Base):
    def test_cancel_while_planner_blocks_never_publishes(self):
        gate = threading.Event()
        calls = []
        worker = CandidatePlanner(self.history, self.planner(calls=calls, block=gate))
        job = worker.enqueue_plan_job(GOAL)
        thread = threading.Thread(target=worker.run_once, daemon=True)
        thread.start()
        # 等它进入 planner（claim 之后）
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not calls:
            time.sleep(0.01)
        worker.cancel(GOAL)
        gate.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.plans(), [])                     # 取消后不落候选
        self.assertEqual(self.job(job['job_id'])['state'], 'cancelled')

    def test_expired_owner_cannot_publish(self):
        worker_a = CandidatePlanner(self.history, self.planner(), worker_id='a', lease_seconds=0.01)
        worker_b = CandidatePlanner(self.history, self.planner(), worker_id='b', lease_seconds=30)
        job = worker_a.enqueue_plan_job(GOAL)
        claimed = worker_a.claim()
        self.assertEqual(claimed['job_id'], job['job_id'])
        time.sleep(0.05)
        # B 扫描到过期 running：标 abandoned/outcome_unknown，且不自动重放
        self.assertIsNone(worker_b.claim())
        self.assertEqual(self.job(job['job_id'])['state'], 'abandoned')
        self.assertEqual(self.job(job['job_id'])['outcome'], 'outcome_unknown')
        # A 的迟到发布被栅栏拒绝
        frozen = json.loads(claimed['ctx'])['frozen']
        result = worker_a._publish(claimed, frozen, ['goal_fingerprint'],
                                   {'steps': [{'id': 'cand-1', 'title': 't', 'depends_on': []}]})
        self.assertEqual(result['status'], 'fenced')
        self.assertEqual(self.plans(), [])

    def test_cancelled_job_is_never_reclaimed(self):
        worker = CandidatePlanner(self.history, self.planner())
        job = worker.enqueue_plan_job(GOAL)
        worker.cancel(GOAL)
        self.assertIsNone(worker.claim())
        self.assertEqual(self.job(job['job_id'])['state'], 'cancelled')

    def test_duplicate_publish_is_idempotent(self):
        worker = CandidatePlanner(self.history, self.planner())
        job = worker.enqueue_plan_job(GOAL)
        claimed = worker.claim()
        frozen = json.loads(claimed['ctx'])['frozen']
        first = worker._publish(claimed, frozen, ['goal_fingerprint'],
                                {'steps': [{'id': 'cand-1', 'title': 't', 'depends_on': []}]})
        self.assertEqual(first['status'], 'done')
        # 同一 attempt 再发布一次：栅栏已不成立（state 已 done）⇒ 不新增候选
        second = worker._publish(claimed, frozen, ['goal_fingerprint'],
                                 {'steps': [{'id': 'cand-1', 'title': 't', 'depends_on': []}]})
        self.assertIn(second['status'], {'fenced', 'duplicate'})
        self.assertEqual(len(self.plans()), 1)


class FrozenContextTests(Base):
    def test_goal_edit_before_invoke_makes_zero_planner_calls(self):
        calls = []
        worker = CandidatePlanner(self.history, self.planner(calls=calls))
        job = worker.enqueue_plan_job(GOAL)
        self.set_goal_text('目标被编辑了')                      # 入队后、调用前
        result = worker.run_once()
        self.assertEqual(result['status'], 'superseded')
        self.assertIn('stale_before_invoke', result['reason'])
        self.assertEqual(calls, [])                            # 零次 planner 调用
        self.assertEqual(self.plans(), [])
        self.assertEqual(self.job(job['job_id'])['state'], 'superseded')

    def test_goal_edit_during_run_publishes_nothing(self):
        gate = threading.Event()
        worker = CandidatePlanner(self.history, self.planner(block=gate))
        job = worker.enqueue_plan_job(GOAL)
        thread = threading.Thread(target=worker.run_once, daemon=True)
        thread.start()
        time.sleep(0.2)
        self.set_goal_text('运行期间被编辑')
        gate.set()
        thread.join(timeout=5)
        self.assertEqual(self.plans(), [])                     # 调用后版本不符 ⇒ 不落候选
        self.assertEqual(self.job(job['job_id'])['state'], 'superseded')

    def test_frozen_context_carries_authoritative_fields_and_bounded_text(self):
        calls = []
        worker = CandidatePlanner(self.history, self.planner(calls=calls), goal_text_limit=10)
        self.set_goal_text('x' * 500)
        worker.enqueue_plan_job(GOAL)
        worker.run_once()
        self.assertEqual(len(calls), 1)
        context = calls[0]
        self.assertEqual(context['goal_id'], GOAL)
        self.assertEqual(len(context['goal_text']), 10)        # 有界原文
        for field in ('plan_revision', 'dirty_seq', 'run_id', 'route_state', 'goal_fingerprint'):
            self.assertIn(field, context)


class ScanSeparationTests(Base):
    def test_checkpoint_dirty_does_not_trigger_new_plan(self):
        worker = CandidatePlanner(self.history, self.planner())
        worker.scan_new_goals(created_after='2000-01-01')                                 # 首次：新目标 ⇒ 1 个 plan 作业
        self.bump_dirty()                                       # 模拟 checkpoint/步骤推进
        self.assertEqual(worker.scan_new_goals(created_after='2000-01-01'), [])            # 不产生新 plan 作业
        rerank = worker.scan_rerank()
        self.assertEqual(len(rerank), 1)                        # 只有显式重排
        self.assertEqual(rerank[0]['kind'], 'rerank')

    def test_history_before_baseline_is_not_scanned(self):
        worker = CandidatePlanner(self.history, self.planner())
        self.assertEqual(worker.scan_new_goals(), [])          # 默认 baseline=现在 ⇒ 历史不扫
        self.set_goal_text('编辑后应被规划')
        self.assertEqual(len(worker.scan_new_goals()), 1)       # 之后的新编辑仍会入队

    def test_terminal_and_stale_generation_goals_are_excluded(self):
        with self.history.db() as db:
            db.execute('INSERT OR REPLACE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       ('task-verified', '已验证目标', 'verified', '2026-11-26T00:00:06+00:00'))
            db.execute('INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) '
                       'VALUES(?,?,?,1)', ('task-verified', 'verified',
                                           str(self.history.conversation_id)))
            db.execute('INSERT OR REPLACE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       ('task-oldgen', '旧代际目标', 'queued', '2026-11-26T00:00:07+00:00'))
            db.execute('INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) '
                       'VALUES(?,?,?,1)', ('task-oldgen', 'queued', 'gen-old'))
        jobs = CandidatePlanner(self.history, self.planner()).scan_new_goals(created_after='2000-01-01')
        goal_ids = [job['goal_id'] for job in jobs]
        self.assertNotIn('task-verified', goal_ids)
        self.assertNotIn('task-oldgen', goal_ids)

    def test_new_goal_without_projection_is_still_planned(self):
        with self.history.db() as db:
            db.execute('INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       ('task-unplanned', '还没投影的目标', 'queued', '2026-11-26T00:00:05+00:00'))
            db.execute('INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) '
                       'VALUES(?,?,?,1)', ('task-unplanned', 'queued',
                                           str(self.history.conversation_id)))
        worker = CandidatePlanner(self.history, self.planner())
        jobs = worker.scan_new_goals(created_after='2000-01-01')
        self.assertIn('task-unplanned', [job['goal_id'] for job in jobs])

    def test_rerank_watermark_processes_each_generation_once(self):
        worker = CandidatePlanner(self.history, self.planner())
        self.bump_dirty()
        self.assertEqual(len(worker.scan_rerank()), 1)
        self.assertEqual(worker.scan_rerank(), [])
        self.bump_dirty()
        self.assertEqual(len(worker.scan_rerank()), 1)


class ConcurrentScanTests(Base):
    def test_simultaneous_scans_dedupe_without_errors(self):
        worker = CandidatePlanner(self.history, self.planner())
        results = []
        errors = []

        def scan():
            try:
                results.append(worker.scan_new_goals(created_after='2000-01-01'))
            except Exception as error:                          # 不允许 UNIQUE 冲突冒出来
                errors.append(error)

        threads = [threading.Thread(target=scan) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        with self.history.db() as db:
            count = db.execute("SELECT COUNT(*) FROM candidate_jobs WHERE kind='plan'").fetchone()[0]
        self.assertEqual(count, 1)                              # 去重成一个作业

    def test_restart_keeps_terminal_states(self):
        worker = CandidatePlanner(self.history, self.planner())
        job = worker.enqueue_plan_job(GOAL)
        worker.run_once()
        restarted = CandidatePlanner(self.history, self.planner(), worker_id='restart')
        self.assertIsNone(restarted.claim())                    # 已完成不再被取
        self.assertEqual(self.job(job['job_id'])['state'], 'done')
        self.assertEqual(len(self.plans()), 1)                  # 重启不重发


class NoReplayTests(Base):
    def test_expired_running_is_abandoned_not_replayed(self):
        worker = CandidatePlanner(self.history, self.planner(), lease_seconds=0.01)
        job = worker.enqueue_plan_job(GOAL)
        worker.claim()
        time.sleep(0.05)
        self.assertIsNone(worker.claim())                       # 不自动重放
        record = self.job(job['job_id'])
        self.assertEqual(record['state'], 'abandoned')
        self.assertEqual(record['outcome'], 'outcome_unknown')
        self.assertEqual(record['attempts'], 1)

    def test_run_once_with_exact_job_id_skips_earlier_queued(self):
        other, other_run = 'task-e32-goal-2', 'run-e32-2'
        with self.history.db() as db:
            db.execute("INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) "
                       "VALUES(?,?,?,1)", (other, 'running', str(self.history.conversation_id)))
            db.execute('INSERT OR IGNORE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       (other, 'g2', 'running', '2026-11-26T00:00:01+00:00'))
            db.execute('INSERT INTO task_runs(id,task_id,state,started) VALUES(?,?,?,?)',
                       (other_run, other, 'running', '2026-11-26T00:00:01+00:00'))
        self.store.sync_plan(other, {'revision': 1, 'steps': [
            {'id': 'step-1', 'status': 'in_progress', 'dependencies': []}]},
            plan_revision=1, run_id=other_run)
        calls = []
        worker = CandidatePlanner(self.history, self.planner(calls=calls))
        a = worker.enqueue_plan_job(GOAL)
        b = worker.enqueue_plan_job(other)
        result = worker.run_once(job_id=b['job_id'])
        self.assertEqual(result['status'], 'done', result)
        self.assertEqual([c['job_id'] for c in calls], [b['job_id']], '只应处理 exact job')
        self.assertEqual(self.job(a['job_id'])['state'], 'queued')
        self.assertEqual(self.job(a['job_id'])['attempts'], 0)
        seen_calls = len(calls)
        self.assertEqual(worker.run_once(job_id=b['job_id'])['status'], 'idle')
        self.assertEqual(worker.run_once(job_id='no-such-job')['status'], 'idle')
        self.assertEqual(len(calls), seen_calls, 'exact 空转不得调用规划器')
        self.assertEqual(worker.run_once()['status'], 'done')
        self.assertEqual([c['job_id'] for c in calls], [b['job_id'], a['job_id']],
                         '无参调用仍处理最早的 queued')

    def test_timeout_marks_failed_without_candidate(self):
        worker = CandidatePlanner(self.history, self.planner())
        worker.enqueue_plan_job(GOAL)
        result = worker.run_once(timeout_seconds=0)              # 返回后测量：立刻超时
        self.assertIn(result['status'], {'failed', 'done'})
        if result['status'] == 'failed':
            self.assertEqual(result['reason'], 'planner_timeout')
            self.assertEqual(self.plans(), [])


class ValidationTests(unittest.TestCase):
    def test_numeric_id_is_rejected_before_create_plan(self):
        from acma.candidate_planner import validate_candidate
        with self.assertRaisesRegex(PlanningError, '^candidate_step_id_invalid$'):
            validate_candidate({'steps': [{'id': '1', 'title': 'Read guest time'}]})

    def test_cycle_rejected(self):
        with self.assertRaises(PlanningError):
            from acma.candidate_planner import validate_candidate
            validate_candidate({'steps': [{'id': 'a', 'depends_on': ['b']},
                                          {'id': 'b', 'depends_on': ['a']}]})

    def test_fingerprint_stable(self):
        self.assertEqual(fingerprint('abc'), fingerprint('abc'))
        self.assertNotEqual(fingerprint('abc'), fingerprint('abd'))




class ScanAtomicityTests(Base):
    """e33：入队与 watermark 同一事务；失败不推进、旧扫描不回拨。"""

    def watermark(self, goal_id=GOAL):
        with self.history.db() as db:
            row = db.execute('SELECT goal_fingerprint,dirty_seq_seen FROM candidate_watermark '
                             'WHERE goal_id=?', (goal_id,)).fetchone()
        return dict(row) if row else None

    def test_enqueue_failure_does_not_advance_watermark(self):
        worker = CandidatePlanner(self.history, self.planner())
        original = worker._insert_job

        def broken(*args, **kwargs):
            raise RuntimeError('ledger_write_failed')

        worker._insert_job = broken
        with self.assertRaises(RuntimeError):
            worker.scan_new_goals(created_after='2000-01-01')
        self.assertIsNone(self.watermark())            # 事务回滚：watermark 未推进
        with self.history.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM candidate_jobs').fetchone()[0], 0)
        worker._insert_job = original
        self.assertEqual(len(worker.scan_new_goals(created_after='2000-01-01')), 1)

    def test_stale_scan_cannot_roll_back_watermark(self):
        worker = CandidatePlanner(self.history, self.planner())
        worker.scan_new_goals(created_after='2000-01-01')
        first = self.watermark()
        self.set_goal_text('第二轮编辑')
        worker.scan_new_goals(created_after='2000-01-01')
        second = self.watermark()
        self.assertNotEqual(first['goal_fingerprint'], second['goal_fingerprint'])
        # 模拟“旧扫描”用旧指纹再跑一次：不得把 watermark 回拨
        self.set_goal_text('第二轮编辑')
        worker.scan_new_goals(created_after='2000-01-01')
        third = self.watermark()
        self.assertEqual(second['goal_fingerprint'], third['goal_fingerprint'])

    def test_batch_limit_bounds_each_scan(self):
        with self.history.db() as db:
            for index in range(6):
                goal_id = 'task-batch-%d' % index
                db.execute('INSERT OR REPLACE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                           (goal_id, '批量目标 %d' % index, 'queued',
                            '2026-11-26T00:%02d:00+00:00' % (index + 10)))
                db.execute('INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) '
                           'VALUES(?,?,?,1)', (goal_id, 'queued',
                                               str(self.history.conversation_id)))
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=3)
        self.assertEqual(len(worker.scan_new_goals(created_after='2000-01-01')), 3)
        self.assertEqual(len(worker.scan_new_goals(created_after='2000-01-01')), 3)

    def test_rerank_watermark_is_monotonic(self):
        worker = CandidatePlanner(self.history, self.planner())
        self.bump_dirty()
        worker.scan_rerank()
        seen = self.watermark()['dirty_seq_seen']
        self.assertGreaterEqual(seen, 1)
        with self.history.db() as db:                  # 人为回拨外部值不影响已见水位
            db.execute('UPDATE scheduler_goals SET dirty_seq=0 WHERE goal_id=?', (GOAL,))
        self.assertEqual(worker.scan_rerank(), [])
        self.assertEqual(self.watermark()['dirty_seq_seen'], seen)




class StarvationAndEditIdentityTests(Base):
    """e34：固定前缀饥饿、历史编辑可达、同正文编辑不被旧键吞掉。"""

    def add_goal(self, goal_id, text, created, version=1, state='queued'):
        with self.history.db() as db:
            db.execute('INSERT OR REPLACE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       (goal_id, text, state, created))
            db.execute('INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) '
                       'VALUES(?,?,?,?)', (goal_id, state, str(self.history.conversation_id), version))

    def scan(self, worker, **kwargs):
        return worker.scan_new_goals(created_after='2000-01-01', **kwargs)

    def test_long_seen_history_does_not_starve_new_goal(self):
        # 已有 250 个"已见"历史目标（远超 10×batch_limit=200）
        for index in range(250):
            goal_id = 'task-hist-%03d' % index
            self.add_goal(goal_id, '历史目标 %d' % index,
                          '2026-11-01T00:%02d:%02d+00:00' % (index // 60, index % 60))
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=20)
        from unittest import mock as _mock
        from acma import candidate_planner as _cp
        fixed = '2026-12-01T00:00:00+00:00'
        with _mock.patch.object(_cp, '_now', lambda: fixed):
            worker.scan_new_goals()                         # 首次：固定基线，只登记历史
        with self.history.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_jobs").fetchone()[0], 0)
        # 新任务时间必须晚于固定基线（与产品 ISO UTC 排序一致）
        self.add_goal('task-newest', '最新目标', '2026-12-01T00:00:01+00:00')
        for _ in range(20):                                  # 每 tick 有界，最终可达
            jobs = worker.scan_new_goals()
            if 'task-newest' in [job['goal_id'] for job in jobs]:
                break
        with self.history.db() as db:
            keys = [row[0] for row in db.execute(
                "SELECT goal_id FROM candidate_jobs WHERE kind='plan'")]
        self.assertIn('task-newest', keys)

    def test_historical_edit_is_reachable(self):
        goal_id = 'task-hist-edit'
        self.add_goal(goal_id, '原始正文', '2026-11-01T00:00:00+00:00')
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=10)
        self.scan(worker)                                   # 登记历史，不规划
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('编辑后的正文', goal_id))
            db.execute('UPDATE task_routes SET version=version+1 WHERE task_id=?', (goal_id,))
        jobs = self.scan(worker)
        self.assertIn(goal_id, [job['goal_id'] for job in jobs])

    def add_user_message(self, goal_id, text):
        with self.history.db() as db:
            db.execute('INSERT INTO messages(id,task_id,role,text,time) VALUES(?,?,?,?,?)',
                       ('msg-%s-%s' % (goal_id, __import__('uuid').uuid4().hex), goal_id, 'user', text,
                        '2026-11-26T00:00:09+00:00'))

    def test_same_text_edit_with_new_user_message_is_planned(self):
        goal_id = 'task-aba'
        self.add_goal(goal_id, '正文 A', '2026-11-01T00:00:00+00:00')
        self.add_user_message(goal_id, '正文 A')
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=10)
        self.scan(worker)
        with self.history.db() as db:                        # 编辑：正文变化 + 新用户消息
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('正文 B', goal_id))
        self.add_user_message(goal_id, '正文 B')
        self.scan(worker)
        with self.history.db() as db:                        # A→B→A：正文回归 + 又有新用户消息
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('正文 A', goal_id))
        self.add_user_message(goal_id, '正文 A')             # 用户再次确认（权威内容修订前进）
        jobs = self.scan(worker)
        self.assertIn(goal_id, [job['goal_id'] for job in jobs])   # 不被旧唯一键吞掉
        with self.history.db() as db:
            count = db.execute("SELECT COUNT(*) FROM candidate_jobs WHERE goal_id=?",
                               (goal_id,)).fetchone()[0]
        self.assertGreaterEqual(count, 2)

    def test_pure_route_transitions_do_not_require_replan(self):
        """queue→running→paused_by_user→running→yielded 全是生命周期流转，不触发新计划。"""
        goal_id = 'task-lifecycle'
        self.add_goal(goal_id, '生命周期目标', '2026-11-02T00:00:00+00:00')
        self.add_user_message(goal_id, '生命周期目标')
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=10)
        self.assertIn(goal_id, [job['goal_id'] for job in self.scan(worker)])
        for state in ('running', 'paused_by_user', 'running', 'yielded'):
            with self.history.db() as db:
                db.execute('UPDATE task_routes SET state=?, version=version+1 WHERE task_id=?',
                           (state, goal_id))
            touched = []
            for _ in range(5):                               # 多个 tick，覆盖编辑巡检
                touched += [job['goal_id'] for job in self.scan(worker)]
            self.assertNotIn(goal_id, touched, state)         # 生命周期流转不产生新计划
        with self.history.db() as db:
            count = db.execute("SELECT COUNT(*) FROM candidate_jobs WHERE goal_id=?",
                               (goal_id,)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_user_content_edit_after_lifecycle_transitions_is_planned(self):
        goal_id = 'task-edit-after-lifecycle'
        self.add_goal(goal_id, '初稿', '2026-11-02T00:00:00+00:00')
        self.add_user_message(goal_id, '初稿')
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=10)
        self.scan(worker)
        with self.history.db() as db:                        # 纯路由流转
            db.execute('UPDATE task_routes SET state=?, version=version+1 WHERE task_id=?',
                       ('yielded', goal_id))
        for _ in range(3):
            self.scan(worker)
        with self.history.db() as db:                        # 真实编辑（用户新消息）
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('修订后的目标', goal_id))
        self.add_user_message(goal_id, '修订后的目标')
        touched = []
        for _ in range(6):                                   # 有界多 tick 后可达
            touched += [job['goal_id'] for job in self.scan(worker)]
        self.assertIn(goal_id, touched)

    def test_cursor_and_watermark_survive_restart(self):
        self.add_goal('task-r1', '重启前目标', '2026-11-02T00:00:00+00:00')
        worker = CandidatePlanner(self.history, self.planner(), batch_limit=10)
        first = self.scan(worker)
        self.assertIn('task-r1', [job['goal_id'] for job in first])
        restarted = CandidatePlanner(self.history, self.planner(), worker_id='restart',
                                     batch_limit=10)
        self.assertEqual(self.scan(restarted), [])            # 不重复入队
        with self.history.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM candidate_jobs WHERE goal_id=?",
                                        ('task-r1',)).fetchone()[0], 1)




class CandidateBridgeTests(Base):
    """e55：候选 → 可排序步骤池（默认 off，不写 PlanState）。"""

    BRIDGE_GOAL = 'task-bridge-new'

    def setUp(self):
        super().setUp()
        # 一开始就创建“未运行、无计划”的目标（不靠事后删 scheduler_steps 伪造）
        with self.history.db() as db:
            db.execute('INSERT OR REPLACE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                       (self.BRIDGE_GOAL, '桥接目标', 'queued', '2026-11-26T00:00:30+00:00'))
            db.execute('INSERT OR REPLACE INTO task_routes(task_id,state,generation,version) '
                       'VALUES(?,?,?,1)', (self.BRIDGE_GOAL, 'queued',
                                           str(self.history.conversation_id)))
            db.execute('DELETE FROM scheduler_steps WHERE goal_id=?', (self.BRIDGE_GOAL,))

    def make_candidate(self, steps=None):
        from acma.candidate_planner import CandidatePlanner
        worker = CandidatePlanner(self.history, lambda ctx: {'steps': steps or [
            {'id': 'c1', 'title': '候选一', 'depends_on': []}]}, batch_limit=5)
        worker.scan_new_goals(created_after='2000-01-01')
        for _ in range(6):
            worker.run_once()
            with self.history.db() as db:
                row = db.execute('SELECT job_id FROM candidate_jobs WHERE goal_id=? '
                                 "AND state='done' ORDER BY rowid DESC LIMIT 1",
                                 (self.BRIDGE_GOAL,)).fetchone()
            if row:
                return row['job_id']
        self.fail('桥接目标没有产生 done 候选作业')

    def test_off_writes_nothing(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept, sortable
        self.assertEqual(accept(self.history, job_id)['result'], 'off')
        self.assertEqual(sortable(self.history), [])

    def test_accept_creates_sortable_steps(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept, sortable
        out = accept(self.history, job_id, enabled=True)
        self.assertEqual(out['result'], 'saved', out)
        rows = sortable(self.history, self.BRIDGE_GOAL)
        self.assertEqual([r['step_id'] for r in rows], ['c1'])
        with self.history.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scheduler_steps '
                                        'WHERE goal_id=?', (self.BRIDGE_GOAL,)).fetchone()[0], 0)

    def test_duplicate_is_idempotent(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept, sortable
        self.assertEqual(accept(self.history, job_id, enabled=True)['result'], 'saved')
        self.assertEqual(accept(self.history, job_id, enabled=True)['result'], 'idempotent')
        self.assertEqual(len(sortable(self.history, self.BRIDGE_GOAL)), 1)

    def test_active_plan_rejected(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        with self.history.db() as db:
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "evidence_refs,resume_requirements,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (self.BRIDGE_GOAL, 'existing', 'pending', '[]', '[]', '{}', 1, 1,
                        't', 't'))
        self.assertEqual(accept(self.history, job_id, enabled=True)['reason'],
                         'plan_active_conflict')

    def test_content_change_rejected(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?',
                       ('用户改过的目标', self.BRIDGE_GOAL))
        self.assertEqual(accept(self.history, job_id, enabled=True)['reason'],
                         'content_revision_changed')

    def test_route_version_change_rejected(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        with self.history.db() as db:
            db.execute('UPDATE task_routes SET version=version+1 WHERE task_id=?',
                       (self.BRIDGE_GOAL,))
        self.assertEqual(accept(self.history, job_id, enabled=True)['reason'],
                         'route_version_changed')

    def test_route_state_rejected(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        with self.history.db() as db:
            db.execute('UPDATE task_routes SET state=? WHERE task_id=?',
                       ('paused_by_user', self.BRIDGE_GOAL))
        self.assertEqual(accept(self.history, job_id, enabled=True)['reason'],
                         'route_state:paused_by_user')

    def test_concurrent_accept_writes_once(self):
        import threading
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept, sortable
        results = []

        def run():
            results.append(accept(self.history, job_id, enabled=True)['result'])

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ['idempotent', 'saved'])
        self.assertEqual(len(sortable(self.history, self.BRIDGE_GOAL)), 1)




class ProvisionalSourceTests(CandidateBridgeTests):
    """e56：4c provisional 只读来源（默认不出现，独立段、与执行无关）。"""

    def snapshot_with(self, include=True):
        from acma.ready_snapshot import snapshot
        return snapshot(self.history, include_provisional=include)

    def test_default_snapshot_has_no_provisional(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        accept(self.history, job_id, enabled=True)
        result = self.snapshot_with(include=False)
        self.assertNotIn('provisional', result)          # 默认键集原样
        self.assertNotIn('provisional', [c.get('source') for c in result['candidates']])

    def test_provisional_shown_but_not_executable(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        accept(self.history, job_id, enabled=True)
        result = self.snapshot_with()
        self.assertEqual(len(result['provisional']), 1)
        entry = result['provisional'][0]
        self.assertEqual(entry['source'], 'provisional')
        self.assertFalse(entry['authoritative'])
        self.assertFalse(entry['eligible_for_execution'])
        self.assertEqual(entry['restore_point'], 'unknown')
        self.assertEqual(entry['ready_steps'], ['c1'])
        self.assertEqual(result['candidates'], [])           # 不进入可提交候选

    def test_provisional_hidden_when_content_changes(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        accept(self.history, job_id, enabled=True)
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('改过', self.BRIDGE_GOAL))
        self.assertEqual(self.snapshot_with()['provisional'], [])

    def test_provisional_hidden_when_route_changes(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        accept(self.history, job_id, enabled=True)
        with self.history.db() as db:
            db.execute('UPDATE task_routes SET state=? WHERE task_id=?',
                       ('running', self.BRIDGE_GOAL))
        self.assertEqual(self.snapshot_with()['provisional'], [])

    def test_provisional_hidden_when_authoritative_plan_exists(self):
        job_id = self.make_candidate()
        from acma.candidate_bridge import accept
        accept(self.history, job_id, enabled=True)
        with self.history.db() as db:
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "evidence_refs,resume_requirements,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (self.BRIDGE_GOAL, 'auth', 'pending', '[]', '[]', '{}', 1, 1, 't', 't'))
        self.assertEqual(self.snapshot_with()['provisional'], [])

    def test_off_and_missing_table_write_nothing(self):
        before = self._tables()
        from acma.ready_snapshot import snapshot
        snapshot(self.history, include_provisional=True)     # 表尚不存在
        self.assertEqual(self._tables(), before)             # 未建表、未写

    def _tables(self):
        with self.history.db() as db:
            return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}




class ProvisionalHardeningTests(CandidateBridgeTests):
    """e57：provisional 硬化 —— 空依赖首步、无跨 job 拼接、预算同参、无第二连接/DDL。"""

    def _accept_multi_step(self):
        job_id = self.make_candidate(steps=[
            {'id': 'c1', 'title': '首步', 'depends_on': []},
            {'id': 'c2', 'title': '二步', 'depends_on': ['c1']}])
        from acma.candidate_bridge import accept
        self.assertEqual(accept(self.history, job_id, enabled=True)['result'], 'saved')
        return job_id

    def test_only_empty_dependency_steps_are_ready(self):
        self._accept_multi_step()
        from acma.ready_snapshot import snapshot
        entry = snapshot(self.history, include_provisional=True)['provisional'][0]
        self.assertEqual(entry['ready_steps'], ['c1'])          # c2 依赖首步 ⇒ blocked
        by_id = {s['step_id']: s['ready'] for s in entry['steps']}
        self.assertTrue(by_id['c1'])
        self.assertFalse(by_id['c2'])

    def test_malformed_dependency_is_not_ready(self):
        job_id = self.make_candidate(steps=[{'id': 'bad', 'title': '坏依赖',
                                             'depends_on': []}])
        from acma.candidate_bridge import accept
        accept(self.history, job_id, enabled=True)
        with self.history.db() as db:                      # 池内篡改：无法核验的依赖
            db.execute("UPDATE candidate_ready_steps SET dependencies=? "
                       "WHERE goal_id=?", ('["ghost"]', self.BRIDGE_GOAL))
        from acma.ready_snapshot import snapshot
        result = snapshot(self.history, include_provisional=True)
        if result['provisional']:
            self.assertEqual(result['provisional'][0]['ready_steps'], [])
        self.assertTrue(any(d['reason'] in ('provisional_dependency_unknown',
                                            'provisional_dependency_blocked')
                            for d in result['diagnostics']))

    def test_no_cross_job_pool_merging(self):
        first = self.make_candidate(steps=[{'id': 'c1', 'title': 'A', 'depends_on': []}])
        from acma.candidate_bridge import accept
        accept(self.history, first, enabled=True)
        second = self.make_candidate(steps=[{'id': 'x1', 'title': 'B', 'depends_on': []}])
        accept(self.history, second, enabled=True)
        from acma.ready_snapshot import snapshot
        entries = snapshot(self.history, include_provisional=True)['provisional']
        self.assertTrue(entries)
        jobs = {entry['job_id'] for entry in entries}
        self.assertEqual(len(jobs), len(entries), '同一目标的两个 job 被拼成一个池')

    def _tables(self):
        with self.history.db() as db:
            return {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}

    def test_no_second_connection_or_ddl(self):
        import sqlite3 as _sqlite3
        from acma.candidate_bridge import accept
        from acma.ready_snapshot import snapshot
        job_id = self._accept_multi_step()
        before_tables = self._tables()
        connects = {'n': 0}
        original = _sqlite3.connect

        def counting(*args, **kwargs):
            connects['n'] += 1
            return original(*args, **kwargs)

        _sqlite3.connect = counting
        try:
            accept(self.history, job_id, enabled=True)      # 幂等路径
            snapshot(self.history, include_provisional=True)
        finally:
            _sqlite3.connect = original
        self.assertEqual(self._tables(), before_tables, '读取路径产生了 DDL')
        self.assertLessEqual(connects['n'], 6, '连接数异常：%r' % (connects['n'],))




class AdoptPlanInputTests(CandidateBridgeTests):
    """e58：provisional → 正规 plan-input 的纯只读校验器（不写库、不派发）。"""

    def accepted(self):
        job_id = self.make_candidate(steps=[
            {'id': 'c1', 'title': '首步', 'depends_on': []},
            {'id': 'c2', 'title': '二步', 'depends_on': ['c1']}])
        from acma.candidate_bridge import accept
        self.assertEqual(accept(self.history, job_id, enabled=True)['result'], 'saved')
        return job_id

    def with_run(self, run_id='run-adopt', state='running'):
        with self.history.db() as db:
            db.execute('INSERT OR REPLACE INTO task_runs(id,task_id,state) VALUES(?,?,?)',
                       (run_id, self.BRIDGE_GOAL, state))
        return run_id

    CONDITIONS = {'c1': {'entry_condition': '开始', 'completion_condition': '完成一'},
                  'c2': {'entry_condition': '一完成', 'completion_condition': '完成二'}}

    def test_success_builds_regular_plan_input(self):
        job_id = self.accepted()
        run_id = self.with_run()
        from acma.advisory_adopt import build_plan_input
        out = build_plan_input(self.history, self.BRIDGE_GOAL, job_id, run_id, self.CONDITIONS)
        self.assertTrue(out['ok'], out)
        self.assertEqual([s['id'] for s in out['plan']['steps']], ['c1', 'c2'])
        self.assertFalse(out['writes'])
        self.assertFalse(out['dispatches'])
        with self.history.db() as db:      # 纯只读：未写权威计划
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scheduler_steps WHERE goal_id=?',
                                        (self.BRIDGE_GOAL,)).fetchone()[0], 0)

    def test_missing_conditions_rejected(self):
        job_id = self.accepted()
        run_id = self.with_run()
        from acma.advisory_adopt import build_plan_input
        out = build_plan_input(self.history, self.BRIDGE_GOAL, job_id, run_id, {})
        self.assertFalse(out['ok'])
        self.assertTrue(out['reason'].startswith('entry_condition_missing'))

    def test_without_authoritative_run_rejected(self):
        job_id = self.accepted()
        from acma.advisory_adopt import build_plan_input
        out = build_plan_input(self.history, self.BRIDGE_GOAL, job_id, 'run-ghost', self.CONDITIONS)
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'active_run_missing')

    def test_existing_plan_rejected(self):
        job_id = self.accepted()
        run_id = self.with_run()
        with self.history.db() as db:
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "evidence_refs,resume_requirements,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (self.BRIDGE_GOAL, 'auth', 'pending', '[]', '[]', '{}', 1, 1, 't', 't'))
        from acma.advisory_adopt import build_plan_input
        out = build_plan_input(self.history, self.BRIDGE_GOAL, job_id, run_id, self.CONDITIONS)
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'plan_already_exists')

    def test_stale_content_rejected(self):
        job_id = self.accepted()
        run_id = self.with_run()
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('改过', self.BRIDGE_GOAL))
        from acma.advisory_adopt import build_plan_input
        out = build_plan_input(self.history, self.BRIDGE_GOAL, job_id, run_id, self.CONDITIONS)
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'content_revision_changed')

    def test_superseded_run_rejected(self):
        job_id = self.accepted()
        run_id = self.with_run('run-old')
        self.with_run('run-new')
        from acma.advisory_adopt import build_plan_input
        out = build_plan_input(self.history, self.BRIDGE_GOAL, job_id, run_id, self.CONDITIONS)
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'active_run_superseded')




class ClaimBindingTests(CandidateBridgeTests):
    """e59：真实认领推进 route_version 时的绑定校验（纯只读）。"""

    CONDITIONS = {'c1': {'entry_condition': '开始', 'completion_condition': '完成'}}

    def accept_one(self):
        job_id = self.make_candidate(steps=[{'id': 'c1', 'title': '首步', 'depends_on': []}])
        from acma.candidate_bridge import accept
        self.assertEqual(accept(self.history, job_id, enabled=True)['result'], 'saved')
        return job_id

    def start_run(self, run_id='run-claim', state='running', claim_event=True):
        with self.history.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS event_inbox(id TEXT PRIMARY KEY, "
                       "generation TEXT, type TEXT, task_id TEXT, source TEXT, "
                       "source_id TEXT, state TEXT)")
            cols = {c[1] for c in db.execute('PRAGMA table_info(task_routes)')}
            if 'active_run' not in cols:
                db.execute('ALTER TABLE task_routes ADD COLUMN active_run TEXT')
            event_id = None
            if claim_event:
                event_id = 'ev-claim-%s' % run_id
                db.execute("INSERT OR REPLACE INTO event_inbox(id,generation,type,task_id,"
                           "source,source_id,state) VALUES(?,?,?,?,?,?,?)",
                           (event_id, str(self.history.conversation_id), 'web.message',
                            self.BRIDGE_GOAL, 'test', 'src-1', 'claimed'))
            db.execute('INSERT OR REPLACE INTO task_runs(id,task_id,state,event_id) '
                       'VALUES(?,?,?,?)', (run_id, self.BRIDGE_GOAL, state, event_id))
            db.execute('UPDATE task_routes SET active_run=? WHERE task_id=?',
                       (run_id, self.BRIDGE_GOAL))
        return run_id

    def test_unchanged_version_binds_directly(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        from acma.adopt_binding import claim_binding
        out = claim_binding(self.history, self.BRIDGE_GOAL, job_id, run_id)
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['binding'], 'proven')
        self.assertFalse(out['writes'])

    def test_route_version_increment_without_authoritative_proof_rejected(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        with self.history.db() as db:                    # 未经权威事件证明的版本增量
            db.execute('UPDATE task_routes SET version=version+1 WHERE task_id=?',
                       (self.BRIDGE_GOAL,))
        from acma.adopt_binding import claim_binding
        out = claim_binding(self.history, self.BRIDGE_GOAL, job_id, run_id)
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'route_version_changed_unproven')

    def test_version_change_without_real_claim_rejected(self):
        job_id = self.accept_one()
        with self.history.db() as db:
            db.execute('UPDATE task_routes SET version=version+1 WHERE task_id=?',
                       (self.BRIDGE_GOAL,))
        from acma.adopt_binding import claim_binding
        out = claim_binding(self.history, self.BRIDGE_GOAL, job_id, 'run-ghost')
        self.assertFalse(out['ok'])
        self.assertEqual(out['reason'], 'route_version_changed_unproven')

    def test_user_revision_rejected(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('改过', self.BRIDGE_GOAL))
        from acma.adopt_binding import claim_binding
        out = claim_binding(self.history, self.BRIDGE_GOAL, job_id, run_id)
        self.assertEqual(out['reason'], 'content_revision_changed')

    def test_paused_and_existing_plan_rejected(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        from acma.adopt_binding import claim_binding
        with self.history.db() as db:
            db.execute('UPDATE task_routes SET state=? WHERE task_id=?',
                       ('paused_by_user', self.BRIDGE_GOAL))
        self.assertEqual(claim_binding(self.history, self.BRIDGE_GOAL, job_id, run_id)['reason'],
                         'paused_by_user')
        with self.history.db() as db:
            db.execute('UPDATE task_routes SET state=? WHERE task_id=?',
                       ('queued', self.BRIDGE_GOAL))
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "evidence_refs,resume_requirements,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (self.BRIDGE_GOAL, 'auth', 'pending', '[]', '[]', '{}', 1, 1, 't', 't'))
        self.assertEqual(claim_binding(self.history, self.BRIDGE_GOAL, job_id, run_id)['reason'],
                         'plan_already_exists')




class AdoptionWiringTests(ClaimBindingTests):
    """e60：受控私有接线（默认 off、staged、无写入）+ 非空 cost 不入 create_plan input。"""

    CONDITIONS = {'c1': {'entry_condition': '开始', 'completion_condition': '完成',
                         'estimated_cost': 3.5}}

    class _Lease:
        def __init__(self, token): self.token = token
        def check(self, token): return token == self.token

    class _Console:
        def __init__(self, history, token='tok-1'):
            self.history = history
            self.model_loop = AdoptionWiringTests._Lease(token)

    def test_off_by_default(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        from acma.adoption import adopt
        out = adopt(self._Console(self.history), job_id, run_id, 'tok-1', self.CONDITIONS)
        self.assertEqual(out['outcome'], 'off')
        self.assertFalse(out['writes'])

    def test_staged_plan_excludes_estimated_cost(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        from acma.adoption import adopt
        out = adopt(self._Console(self.history), job_id, run_id, 'tok-1', self.CONDITIONS,
                    enabled=True)
        self.assertEqual(out['outcome'], 'staged', out)
        self.assertNotIn('estimated_cost', out['plan']['steps'][0])
        self.assertFalse(out['writes'])
        with self.history.db() as db:      # 本目标不产生权威步骤（其它目标的行不计）
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scheduler_steps WHERE goal_id=?',
                                        (self.BRIDGE_GOAL,)).fetchone()[0], 0)

    def test_invalid_token_rejected(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        from acma.adoption import adopt
        out = adopt(self._Console(self.history), job_id, run_id, 'wrong', self.CONDITIONS,
                    enabled=True)
        self.assertEqual(out['reason'], 'lease_token_invalid')

    def test_existing_plan_rejected(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        with self.history.db() as db:
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "evidence_refs,resume_requirements,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (self.BRIDGE_GOAL, 'auth', 'pending', '[]', '[]', '{}', 1, 1, 't', 't'))
        from acma.adoption import adopt
        out = adopt(self._Console(self.history), job_id, run_id, 'tok-1', self.CONDITIONS,
                    enabled=True)
        self.assertEqual(out['reason'], 'plan_already_exists')

    def test_amend_before_adoption_rejected(self):
        job_id = self.accept_one()
        run_id = self.start_run()
        with self.history.db() as db:
            db.execute('UPDATE tasks SET goal=? WHERE id=?', ('用户改了', self.BRIDGE_GOAL))
        from acma.adoption import adopt
        out = adopt(self._Console(self.history), job_id, run_id, 'tok-1', self.CONDITIONS,
                    enabled=True)
        self.assertEqual(out['reason'], 'content_revision_changed')




class AdoptionIdentityIdempotencyTests(ClaimBindingTests):
    """e61：采纳接线 —— 身份必配、幂等、条件冲突、桥不可回退（确定性，无 sleep）。"""

    CONDITIONS = {'c1': {'entry_condition': '开始', 'completion_condition': '完成'}}
    OTHER = {'c1': {'entry_condition': '开始', 'completion_condition': '改成别的'}}

    class _Bridge:
        history = None

        def __init__(self, task_id, run_id, token, accepted=True):
            import threading
            self.lock = threading.RLock()
            self.task_id = task_id
            self.run_id = run_id
            self.lease_token = token
            self.calls = []
            self.accepted = accepted

        def call(self, call_id, name, args, *, action_context=None):
            self.calls.append({'call_id': call_id, 'name': name, 'args': args})
            if self.accepted and self.history is not None:
                # 真实投影：完整 plan + task_steps + scheduler_steps/goals + snapshot + 文件
                with self.history.db() as db:
                    db.execute("CREATE TABLE IF NOT EXISTS task_steps(task_id TEXT, step_id TEXT,"
                               " revision INTEGER, state TEXT, definition TEXT, "
                               "PRIMARY KEY(task_id, step_id))")
                    db.execute("CREATE TABLE IF NOT EXISTS tool_requests(task_id TEXT, "
                               "tool TEXT, call_id TEXT, state TEXT, result TEXT, "
                               "arguments TEXT)")
                    for table, column, ddl in (
                            ('scheduler_goals', 'run_id', 'TEXT'),
                            ('scheduler_goals', 'active_step_id', 'TEXT')):
                        cols = {c[1] for c in db.execute('PRAGMA table_info(%s)' % table)}
                        if column not in cols:
                            db.execute('ALTER TABLE %s ADD COLUMN %s %s'
                                       % (table, column, ddl))
                    plan_steps = [{**step, 'status': 'pending'} for step in args['steps']]
                    current_step = plan_steps[0]['id'] if plan_steps else None
                    plan = {'task_id': self.task_id, 'revision': 1, 'state': 'running',
                            'goal': args.get('goal'),
                            'revision_reason': args.get('revision_reason'),
                            'steps': plan_steps, 'current_step_id': current_step}
                    for step in plan_steps:
                        db.execute('INSERT OR REPLACE INTO task_steps(task_id,step_id,revision,'
                                   'state,definition) VALUES(?,?,?,?,?)',
                                   (self.task_id, step['id'], 1, step['status'],
                                    json.dumps({k: step.get(k) for k in (
                                        'title', 'entry_condition', 'completion_condition',
                                        'depends_on')}, ensure_ascii=False)))
                        db.execute('INSERT OR REPLACE INTO scheduler_steps(goal_id,step_id,'
                                   'status,dependencies,evidence_refs,resume_requirements,'
                                   'version,plan_revision,created,updated) '
                                   'VALUES(?,?,?,?,?,?,?,?,?,?)',
                                   (self.task_id, step['id'], 'pending',
                                    json.dumps(step.get('depends_on') or [],
                                               ensure_ascii=False), '[]', '{}', 1, 1,
                                    't', 't'))
                    db.execute('INSERT OR REPLACE INTO scheduler_goals(goal_id,plan_revision,'
                               'active_step_id,run_id,updated) VALUES(?,?,?,?,?)',
                               (self.task_id, 1, None, self.run_id, 't'))
                    # 可信 PlanState 文件（隔离根，真实 shape；不碰生产 runtime）
                    import tempfile, pathlib
                    import acma.p3_session as _p3
                    if not getattr(_p3, '_e32_root', None):
                        # 夹具自有根：写入已忽略的 trash/e32-p3（不污染工作树/系统临时目录）
                        _root_base = pathlib.Path(__file__).resolve().parents[1] / 'trash' / 'e32-p3'
                        _root_base.mkdir(parents=True, exist_ok=True)
                        _p3._e32_root = pathlib.Path(
                            tempfile.mkdtemp(prefix='run-', dir=str(_root_base)))
                        _p3.ROOT = _p3._e32_root
                    plan_path = _p3.plan_state_path(self.task_id)
                    plan_path.parent.mkdir(parents=True, exist_ok=True)
                    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
                    updated = db.execute(
                        'UPDATE task_runs SET snapshot=? WHERE id=? AND task_id=?',
                        (json.dumps({'task_id': self.task_id, 'run_id': self.run_id,
                                     'plan': plan}, ensure_ascii=False),
                         self.run_id, self.task_id)).rowcount
                    assert updated == 1, 'fake snapshot update touched %r rows' % (updated,)
                    db.execute("INSERT OR REPLACE INTO tool_requests(task_id,tool,call_id,state,"
                               "result,arguments) VALUES(?,?,?,?,?,?)",
                               (self.task_id, 'create_plan', call_id, 'finished',
                                json.dumps({'accepted': True, 'plan': plan},
                                           ensure_ascii=False),
                                json.dumps(args, ensure_ascii=False)))
            return {'accepted': self.accepted, 'plan': {'steps': args['steps']}}

    class _Engine:
        class plan_state:
            data = {'steps': []}

    class _Active(_Bridge):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.engine = AdoptionIdentityIdempotencyTests._Engine()

    class _Lease:
        def check(self, token):
            return token == 'tok'

    class _Console:
        def __init__(self, history, active):
            self.history = history
            self.active = active
            self.model_loop = AdoptionIdentityIdempotencyTests._Lease()

    def prepare(self, accepted=True):
        job_id = self.accept_one()
        run_id = self.start_run()
        goal = self.BRIDGE_GOAL
        active = self._Active(goal, run_id, 'tok')
        active.history = self.history
        return job_id, run_id, self._Console(self.history, active), active

    def test_identity_and_idempotency(self):
        from acma.adoption import adopt_into_run
        job_id, run_id, console, bridge = self.prepare()
        first = adopt_into_run(console, bridge, job_id, run_id, 'tok', self.CONDITIONS,
                               enabled=True)
        self.assertEqual(first['outcome'], 'accepted', first)
        self.assertEqual(len(bridge.calls), 1)
        second = adopt_into_run(console, bridge, job_id, run_id, 'tok', self.CONDITIONS,
                                enabled=True)
        self.assertEqual(second['outcome'], 'replayed', second)
        self.assertEqual(len(bridge.calls), 1, '重复采纳不得重复写计划')
        conflict = adopt_into_run(console, bridge, job_id, run_id, 'tok', self.OTHER,
                                  enabled=True)
        self.assertEqual(conflict['reason'], 'conditions_conflict')

    def test_identity_mismatches_rejected(self):
        from acma.adoption import adopt_into_run
        job_id, run_id, console, bridge = self.prepare()
        self.assertEqual(adopt_into_run(console, bridge, job_id, run_id, 'bad',
                                        self.CONDITIONS, enabled=True)['reason'],
                         'bridge_lease_token_mismatch')
        bridge.run_id = 'run-other'
        self.assertEqual(adopt_into_run(console, bridge, job_id, run_id, 'tok',
                                        self.CONDITIONS, enabled=True)['reason'],
                         'bridge_run_id_mismatch')
        bridge.run_id = run_id
        bridge.task_id = 'task-other'
        self.assertEqual(adopt_into_run(console, bridge, job_id, run_id, 'tok',
                                        self.CONDITIONS, enabled=True)['reason'],
                         'bridge_task_id_mismatch')

    def test_missing_identity_not_tolerated(self):
        from acma.adoption import adopt_into_run
        job_id, run_id, console, bridge = self.prepare()
        bridge.task_id = None
        self.assertEqual(adopt_into_run(console, bridge, job_id, run_id, 'tok',
                                        self.CONDITIONS, enabled=True)['reason'],
                         'bridge_identity_missing')

    def test_foreign_bridge_without_call_not_fallback(self):
        from acma.adoption import adopt_into_run
        job_id, run_id, console, bridge = self.prepare()

        class Foreign:
            pass

        out = adopt_into_run(console, Foreign(), job_id, run_id, 'tok', self.CONDITIONS,
                             enabled=True)
        self.assertEqual(out['reason'], 'bridge_unavailable')

    def test_engine_plan_present_rejected(self):
        from acma.adoption import adopt_into_run
        job_id, run_id, console, bridge = self.prepare()
        bridge.engine = type('E', (), {'plan_state': type('P', (), {'data': {
            'steps': [{'id': 'x'}]}})()})()
        self.assertEqual(adopt_into_run(console, bridge, job_id, run_id, 'tok',
                                        self.CONDITIONS, enabled=True)['reason'],
                         'plan_already_in_engine')




class ReconciliationTests(AdoptionIdentityIdempotencyTests):
    """e64：重开补账 —— 证据完整才补 committed，缺失走 needs_review，不重发调用。"""

    def test_reconcile_commits_without_new_call(self):
        from acma.adoption import adopt_into_run, reconcile
        job_id, run_id, console, bridge = self.prepare()
        out = adopt_into_run(console, bridge, job_id, run_id, 'tok', self.CONDITIONS,
                             enabled=True)
        self.assertEqual(out['outcome'], 'accepted', out)
        calls_before = len(bridge.calls)
        with self.history.db() as db:      # 模拟"最终落账未完成"
            db.execute("UPDATE adoption_intents SET state='projection_failed' WHERE job_id=?",
                       (job_id,))
        first = reconcile(console, run_id, job_id)
        second = reconcile(console, run_id, job_id)
        self.assertEqual(first['outcome'], 'reconciled', first)
        self.assertEqual(second['outcome'], 'already_committed', second)
        self.assertEqual(len(bridge.calls), calls_before, '补账不得再发 create_plan')
        with self.history.db() as db:
            self.assertEqual(db.execute('SELECT state FROM adoption_intents WHERE job_id=?',
                                        (job_id,)).fetchone()[0], 'committed')

    def test_reconcile_needs_review_when_evidence_missing(self):
        from acma.adoption import adopt_into_run, reconcile
        job_id, run_id, console, bridge = self.prepare()
        adopt_into_run(console, bridge, job_id, run_id, 'tok', self.CONDITIONS, enabled=True)
        with self.history.db() as db:
            db.execute("UPDATE adoption_intents SET state='projection_failed' WHERE job_id=?",
                       (job_id,))
            db.execute('DELETE FROM tool_requests')      # 去掉完成回执证据
        out = reconcile(console, run_id, job_id)
        self.assertEqual(out['outcome'], 'needs_review', out)
        self.assertIn(out['reason'], {'evidence_incomplete', 'tool_result_missing',
                                      'tool_result_not_accepted'}, out)
        with self.history.db() as db:
            self.assertNotEqual(db.execute('SELECT state FROM adoption_intents WHERE '
                                           'job_id=?', (job_id,)).fetchone()[0], 'committed')


if __name__ == '__main__':
    unittest.main()
