"""A：普通任务的候选**生产端**（真实 Console.submit → 异步制备 → 既有消费）。

只经真实路径：`Console.submit` 持久登记后由 receive 钩子调度；制备用
`ShadowPlanner.tick()`（内部是真实 `CandidatePlanner` + `candidate_bridge`）。
不手工 enqueue/run_once/adopt，不插表。
"""
import json
import time
import unittest

import test_console as support


class OrdinaryCandidateProductionTests(unittest.TestCase):
    setUp = support.LedgerTests.setUp

    def console(self, enabled, adapter=None):
        from acma.console_service import Console
        from acma.control import Store
        self.ledger.setting('ordinary_candidate_stage_enabled', value=enabled)
        console = Console(self.ledger, Store(self.path / 'control'))
        self.addCleanup(console.close)
        console.candidate_adapter = adapter
        return console

    def tables(self):
        with self.ledger.db() as db:
            return {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}

    def events(self, task):
        with self.ledger.db() as db:
            return [json.loads(row[0]) for row in db.execute(
                'SELECT data FROM events WHERE task_id=? ORDER BY seq', (task,))]

    def stage_events(self, task):
        return [e for e in self.events(task) if e.get('kind') == 'ordinary_candidate_stage']

    def wait(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    # ---- 关闭：零写、零库、零调度 ----
    def test_disabled_writes_nothing(self):
        console = self.console(False, adapter=lambda context: None)
        task = console.submit('普通任务：关闭态')
        self.assertTrue(task)
        time.sleep(0.3)
        self.assertNotIn('candidate_jobs', self.tables())
        self.assertNotIn('candidate_ready_steps', self.tables())
        self.assertEqual(self.stage_events(task), [])

    # ---- 开启但无合格 adapter：fail-closed，不产生模型请求 ----
    def test_enabled_without_adapter_fails_closed(self):
        console = self.console(True, adapter=None)
        task = console.submit('普通任务：没有 adapter')
        self.assertTrue(self.wait(lambda: bool(self.stage_events(task))))
        events = self.stage_events(task)
        self.assertEqual(events[-1].get('status'), 'no_adapter', events)
        self.assertNotIn('candidate_ready_steps', self.tables())

    # ---- 开启且有 adapter：真实 submit 触发异步制备（不阻塞 submit） ----
    def test_enabled_schedules_async_stage_without_blocking_submit(self):
        calls = []

        def adapter(context):
            calls.append(context)
            return {'steps': [{'id': 'cand-1', 'title': '只读核对',
                               'depends_on': [], 'estimated_cost': 1}]}

        console = self.console(True, adapter=adapter)
        started = time.monotonic()
        task = console.submit('普通任务：异步制备')
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, 'submit 不得被制备阻塞')
        self.assertTrue(task)
        self.assertTrue(self.wait(lambda: bool(self.stage_events(task))),
                        '异步制备没有留下任何 stage 事件')
        status = self.stage_events(task)[-1].get('status')
        # adapter 的返回形状由真实 planner 校验；这里只要求：要么被拒绝（记录原因），
        # 要么真正产生候选——两种情况都必须留下可审计结果，不得静默。
        self.assertIn(status, {'done', 'failed', 'idle', 'error:ValueError',
                              'error:TypeError', 'error:KeyError'}, status)

    # ---- 去重/有界/关闭 ----
    def test_dedupes_same_task_and_generation(self):
        calls = []

        def adapter(context):
            calls.append(context)
            return {'steps': [{'id': 'cand-1', 'title': '只读核对',
                               'depends_on': [], 'estimated_cost': 1}]}

        console = self.console(True, adapter=adapter)
        task = console.submit('去重：同一任务')
        console._schedule_ordinary_stage(task)      # 同 task/同代：不得再排队
        self.assertTrue(self.wait(lambda: bool(self.stage_events(task))))
        time.sleep(0.3)
        self.assertEqual(len([e for e in self.stage_events(task)]), 1,
                         '同一 task/代只允许一次制备')

    def test_queue_is_bounded_and_reports_overflow(self):
        console = self.console(True, adapter=lambda context: {'steps': []})
        console._candidate_queue_limit = 1
        first = console.submit('队列：第一个')
        self.assertTrue(self.wait(lambda: bool(self.stage_events(first))))
        second = console.submit('队列：第二个')
        events = self.stage_events(second)
        self.assertTrue(events, '队列满必须留下可审计事件')
        self.assertEqual(events[-1].get('status'), 'queue_full', events)

    def test_close_stops_further_staging(self):
        console = self.console(True, adapter=lambda context: {'steps': []})
        first = console.submit('关闭：准备')
        self.assertTrue(self.wait(lambda: bool(self.stage_events(first))))
        console.close()
        task = console.submit('关闭：之后')
        time.sleep(0.3)
        self.assertEqual(self.stage_events(task), [], '关闭后不得再派发制备')

    # ---- 闭环正例：staged → 首模型前唯一采纳（复用 RealStartHarnessTests 的隔离边界）----
    def _isolation(self):
        import threading
        import acma.console_service as service
        import acma.vm_tools as vm_tools
        from test_handoff_real_path import StubBackend, StubVMTools

        backend = StubBackend()
        original_worker, original_vm = service.Worker, vm_tools.VMTools
        self.addCleanup(lambda: (setattr(service, 'Worker', original_worker),
                                 setattr(vm_tools, 'VMTools', original_vm)))
        parent = original_worker

        class StubWorker(parent):
            def __init__(self, history, _backend=None, host_control=False):
                super().__init__(history, backend, host_control=host_control)

            def acquire(self):
                import acma.control as control_mod
                old = control_mod.VM_ID
                control_mod.VM_ID = 'TEST-ORDINARY-e42'
                try:
                    return super().acquire()
                finally:
                    control_mod.VM_ID = old

            def prepare_guest(self):
                return {'transport': 'stub'}

            def execute(self, action_id, spec):
                return 'succeeded', backend.cua(spec.get('tool') or spec.get('kind'),
                                                spec.get('arguments') or {})

        service.Worker = StubWorker
        vm_tools.VMTools = StubVMTools

    def test_staged_candidate_is_adopted_before_first_model(self):
        import json as _json
        from acma.console_service import Console
        from acma.control import Store
        from test_handoff_real_path import ScriptedModel

        def adapter(context):
            return {'steps': [{'id': 'cand-1', 'title': '只读核对',
                               'depends_on': [], 'estimated_cost': 1}]}

        self._isolation()     # 复用既有 StubWorker/StubVMTools/FakeBackend 边界
        self.ledger.setting('legacy_import_disabled', value=True)   # fixture：不导入旧 runtime
        self.ledger.setting('ordinary_candidate_stage_enabled', value=True)
        self.ledger.setting('ordinary_adopt_enabled', value=True)
        console = Console(self.ledger, Store(self.path / 'control'))
        self.candidate_console = console

        def _stop():
            try:
                console.stopping.set()
                console.close()
            except Exception:
                pass
            time.sleep(0.8)

        self.addCleanup(_stop)
        console.candidate_adapter = adapter
        console.start()
        self.assertTrue(self.wait(lambda: console.worker_ready, 20))
        self.assertTrue(self.wait(lambda: console.control.mode() == 'paused', 10))

        try:
            task = console.submit('闭环：普通任务')
        except ValueError as error:
            diag = {}
            with self.ledger.db() as db:
                rows = [dict(r) for r in db.execute(
                    "SELECT seq, task_id, data FROM events WHERE kind='plan_updated' "
                    'ORDER BY seq')]
            for row in rows:
                payload = _json.loads(row['data'])
                diag.setdefault('rows', []).append({
                    'seq': row['seq'], 'event_task_id': row['task_id'],
                    'value_task_id': (payload.get('value') or {}).get('task_id')})
            with self.ledger.db() as db:
                diag['tasks'] = [dict(r) for r in db.execute('SELECT id, goal FROM tasks')]
                diag['routes'] = [dict(r) for r in db.execute(
                    'SELECT task_id, active_run FROM task_routes')]
            raise AssertionError('submit raised %s; diag=%r' % (error, diag))

        def ready():
            with self.ledger.db() as db:
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if 'candidate_ready_steps' not in tables:
                    return False
                return db.execute('SELECT COUNT(*) FROM candidate_ready_steps WHERE goal_id=?',
                                  (task,)).fetchone()[0] > 0
        self.assertTrue(self.wait(ready, 15), '候选未真正 staged')

        seen = []
        class Recorder(ScriptedModel):
            def _generate(inner, messages, *args, **kwargs):
                seen.append('\n'.join(str(getattr(m, 'content', '')) for m in messages))
                return super()._generate(messages, *args, **kwargs)

        console._model_for = lambda scope, cfg=None: Recorder(
            scripts={task: ['收到，开始执行。']}, cursors={}, calls=[])
        console.control.control('resume_requested')
        self.assertTrue(self.wait(lambda: (self.ledger.task(task) or {}).get('state') in
                                   {'answered', 'verified', 'needs_review', 'error'}, 90))
        with self.ledger.db() as db:
            events = [_json.loads(r[0]) for r in db.execute(
                'SELECT data FROM events WHERE task_id=? ORDER BY seq', (task,))]
            accept = [_json.loads(r[0]) for r in db.execute(
                "SELECT data FROM events WHERE kind='ordinary_candidate_accept' AND task_id=?",
                (task,))]
        plans = [e for e in events if e.get('kind') == 'plan_updated']
        self.assertTrue(plans, '账本里没有 plan_updated')
        self.assertIn('cand-1', _json.dumps(plans, ensure_ascii=False))
        self.assertEqual(len(plans), 1, 'create_plan 只允许一次')
        self.assertTrue(accept and accept[-1].get('result') in {'saved', 'idempotent'},
                        'accept 未成功：%r' % accept)
        self.assertTrue(seen)
        plan_seq = next(i for i, e in enumerate(events) if e.get('kind') == 'plan_updated')
        model_seq = next(i for i, e in enumerate(events)
                         if e.get('kind') in {'model_provider_selected', 'model_usage'})
        self.assertLess(plan_seq, model_seq, '计划必须在首个模型调用之前写入')



    def test_close_while_adapter_running_does_not_publish(self):
        import threading
        started = threading.Event()
        release = threading.Event()

        def adapter(context):
            started.set()
            release.wait(timeout=10)
            return {'steps': [{'id': 'cand-1', 'title': '只读核对',
                               'depends_on': [], 'estimated_cost': 1}]}

        console = self.console(True, adapter=adapter)
        console._ensure_step_projection()
        task = console.submit('关闭竞态：适配器运行中')
        self.assertTrue(started.wait(timeout=10), 'adapter 未启动')
        console._shutdown_candidate_worker()
        release.set()
        time.sleep(0.8)
        with self.ledger.db() as db:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            ready = (db.execute('SELECT COUNT(*) FROM candidate_ready_steps WHERE goal_id=?',
                                (task,)).fetchone()[0]
                     if 'candidate_ready_steps' in tables else 0)
        self.assertEqual(ready, 0, '关闭后迟到候选不得发布')
        statuses = [e.get('status') for e in self.stage_events(task)]
        self.assertIn('closed_before_publish', statuses, statuses)


if __name__ == '__main__':
    unittest.main()
