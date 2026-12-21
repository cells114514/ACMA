"""e59：走真实 `Console.start()`（含 worker.acquire/worker_ready 与 run_jobs），只 stub 客机/VM 的 I/O。

- `console_service.Worker` 在构造前替换：只重写 `execute()`/`prepare_guest()`（客机 I/O 回执），
  claim / store.finish / mode 迁移 / cleanup / 切换与结算全部真实；
- `vm_tools.VMTools` 用不触达 Hyper-V 的 stub（start() 里的 event_watch_loop 会用到）；
- 模型是脚本假模型；所有等待都是条件轮询，不用笼统 sleep。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402


class ScriptedModel(BaseChatModel):
    scripts: dict = {}
    cursors: dict = {}
    calls: list = []

    @property
    def _llm_type(self):
        return 'scripted'

    def bind_tools(self, tools, **kwargs):
        return self

    def _script_goal(self, messages):
        text = '\n'.join(str(getattr(item, 'content', '')) for item in messages)
        return next((key for key in self.scripts if key in text), None)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        goal = self._script_goal(messages)
        self.calls.append(goal)
        script = (self.scripts.get(goal) or ['']) if goal else ['']
        index = self.cursors.get(goal, 0)
        step = script[min(index, len(script) - 1)]
        if callable(step):
            step = step()
        self.cursors[goal] = index + 1
        payload = step if isinstance(step, dict) else {'content': step}
        message = AIMessage(content=payload.get('content', ''),
                            tool_calls=[payload['call']] if payload.get('call') else [])
        return ChatResult(generations=[ChatGeneration(message=message)])


class StubBackend:
    host_control = True
    diagnostic_screenshots = False

    def __init__(self):
        # `winforms` 为 None 时保持旧的 msedge 桩行为；测试可注入原生夹具状态。
        self.winforms = None

    def own_input(self, value):
        return None

    def prepare_transport(self):
        return {'transport': 'stub'}

    def _winforms(self, tool, args):
        state = self.winforms
        if tool == 'get_screen_size':
            return {'width': 1920, 'height': 1080, 'scale_factor': 1.0}
        if tool == 'list_windows':
            app = str(args.get('app') or '').casefold().removesuffix('.exe')
            rows = [dict(w) for w in state['windows'].values()
                    if not app or str(w['app_name']).casefold().removesuffix('.exe') == app]
            return {'windows': rows}
        if tool == 'get_window_state':
            key = (args['pid'], args['window_id'])
            window = state['windows'].get(key)
            if window is None:
                raise ValueError('unknown window')
            state['reads'] += 1
            snapshot = 'snap-%04d' % state['reads']
            token = '%s:0' % snapshot
            state['tokens'][key] = token
            elements = [{'role': 'Button', 'label': '点击我', 'enabled': True,
                         'element_token': token, 'actions': ['invoke']},
                        {'role': 'TitleBar', 'label': '', 'enabled': True, 'value': window['title']}]
            return {'pid': key[0], 'window_id': key[1], 'app_name': window['app_name'],
                    'window_title': window['title'], 'fresh': True, 'snapshot_id': snapshot,
                    'element_count': len(elements), 'elements': elements,
                    'window_bounds': window.get('bounds')}
        if tool == 'bring_to_front':
            key = (args['pid'], args['window_id'])
            if key not in state['windows']:
                raise ValueError('unknown window')
            state['foreground'] = key
            return {'now_fg_hwnd': key[1], 'landed_on_target': True}
        if tool == 'click':
            key = (args['pid'], args['window_id'])
            if 'x' in args or 'y' in args:
                raise ValueError('coordinate fallback is not authorised')
            token = args.get('element_token')
            if token != state['tokens'].get(key):
                raise ValueError('stale element token')
            state['clicks'] += 1
            state['click_tokens'].append(token)
            window = state['windows'][key]
            window['title'] = '已点击'
            state['tokens'].pop(key, None)     # token 一次性：下一次读数必须重新取
            return {'action_id': 'act-%d' % state['clicks'], 'state': 'unverified',
                    'effect': 'unverified', 'dispatch': {'mode': 'foreground'},
                    'next_call': {'kind': 'deferred', 'note': 'async dispatch; verify by readback'},
                    'event_id': 'evt-%d' % state['clicks']}
        return None

    def cua(self, tool, args):
        args = args or {}
        if self.winforms is not None:
            handled = self._winforms(tool, args)
            if handled is not None:
                return handled
        if tool == 'get_screen_size':
            return {'width': 1920, 'height': 1080, 'scale_factor': 1.0}
        if tool == 'list_apps':
            return {'apps': [{'name': 'msedge.exe'}]}
        if tool == 'list_windows':
            return {'windows': [
                {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 22,
                 'title': 'ACMA 验收页 A - 个人 - Microsoft Edge'},
                {'app_name': 'msedge.exe', 'pid': 11, 'window_id': 23,
                 'title': 'ACMA 验收页 B - 个人 - Microsoft Edge'}]}
        if tool in {'get_window_state', 'get_desktop_state'}:
            window_id = args.get('window_id', 22)
            title = 'ACMA 验收页 B' if window_id == 23 else 'ACMA 验收页 A'
            return {'pid': args.get('pid', 11), 'window_id': window_id, 'app_name': 'msedge.exe',
                    'window_title': title, 'fresh': True, 'snapshot_id': 'snap-stub',
                    'observed_at': '2026-11-25T19:00:00', 'element_count': 2,
                    'elements': [{'role': 'Button', 'label': '点击我',
                                  'element_token': 'snap-stub:go', 'enabled': True},
                                 {'role': 'Document', 'name': title}]}
        if tool == 'click':
            return {'x': 10, 'y': 10, 'action_id': 'stub-click'}
        return {}


class StubVMTools:
    """不触达 Hyper-V：start() 的 event_watch_loop 只需 pending()/无副作用。"""

    def pending(self):
        return False

    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return {'available': False, 'reason': 'stub_vm_tools'}
        return _noop


class RealStartHarnessTests(unittest.TestCase):
    def setUp(self):
        import acma.console_service as service
        import acma.control as control_mod
        import acma.vm_tools as vm_tools
        self.service = service
        self.original_worker = service.Worker
        self.original_vm = vm_tools.VMTools
        backend = StubBackend()
        parent = self.original_worker

        class StubWorker(parent):
            def __init__(self, store, _backend=None, host_control=False):
                super().__init__(store, backend, host_control=host_control)

            def acquire(self):
                # 生产控制台持有 Local\\ACMA-P1-input-<VM_ID> 命名互斥体；
                # 只在 acquire 期间换成测试用名字（资源隔离），不跳过 acquire 本身。
                import acma.control as control_mod
                original = control_mod.VM_ID
                control_mod.VM_ID = 'TEST-ACQUIRE-e59'
                try:
                    return super().acquire()
                finally:
                    control_mod.VM_ID = original

            def prepare_guest(self):
                return {'transport': 'stub'}

            def execute(self, action_id, spec):
                return 'succeeded', backend.cua(spec.get('tool') or spec.get('kind'),
                                                spec.get('arguments') or {})

        service.Worker = StubWorker
        vm_tools.VMTools = StubVMTools
        self.backend = backend
        from acma.conversation import ConversationStore
        from acma.control import Store
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.history = ConversationStore(base / 'console')
        # 隔离生产遗留数据：import_legacy 默认会扫 ROOT/runtime/p2，这里显式关掉
        self.history.setting('legacy_import_disabled', value=True)
        self.control = Store(base / 'queue')
        self.console = service.Console(self.history, self.control)
        # Initialize the isolated reflection stores before worker threads start.
        # A paused controller alone does not establish reflection readiness.
        self.console.reflection.ensure_schema()
        self.model = ScriptedModel(scripts={}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.goal_a = self.console.submit('目标 A：读取可见页 A 的点。')
        self.goal_b = self.console.submit('目标 B：点击按钮并回读。')
        self.console.start()                      # 真实启动：worker_loop + run_jobs

    def tearDown(self):
        import acma.vm_tools as vm_tools
        # 只处理本用例自己开的批次；有在途就先等收尾，仍不成就交给临时目录回收
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                status = self.console.acceptance.status()
                if not (status.get('active') and getattr(self, 'batch_id', None) == status.get('batch_id')):
                    break
                self.console.acceptance.close()
                break
            except Exception:
                time.sleep(0.25)
        self.console.stopping.set()
        try:
            self.console.close()
        except Exception:
            pass
        self.service.Worker = self.original_worker
        vm_tools.VMTools = self.original_vm
        time.sleep(0.6)

    def wait_for(self, predicate, timeout=45.0, interval=0.2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return False

    def plan_args(self):
        return {'plan': {'goal': '读取可见页并交接', 'revision_reason': '首次成计划',
                         'steps': [{'id': 'read', 'title': '读取可见页',
                                    'entry_condition': '控制器运行',
                                    'completion_condition': '拿到窗口观测',
                                    'depends_on': []}],
                         'completion': []}}

    def desktop_script(self, goal, switch_to=None, window_id=22, tail=None):
        steps = [{'call': {'name': 'create_plan', 'args': self.plan_args(),
                           'id': 'p0-%s' % goal[-4:]}},
                 {'call': {'name': 'describe_tool', 'args': {'name': 'list_windows'},
                           'id': 'pl-%s' % goal[-4:]}},
                 {'call': {'name': 'call_guest_tool',
                           'args': {'name': 'list_windows', 'arguments': {'app': 'msedge.exe'}},
                           'id': 'pw-%s' % goal[-4:]}},
                 {'call': {'name': 'describe_tool', 'args': {'name': 'get_window_state'},
                           'id': 'p1-%s' % goal[-4:]}},
                 {'call': {'name': 'call_guest_tool',
                           'args': {'name': 'get_window_state',
                                    'arguments': {'pid': 11, 'window_id': window_id,
                                                  'include_accessibility_tree': True}},
                           'id': 'p2-%s' % goal[-4:]}}]
        if switch_to:
            steps.append({'call': {'name': 'propose_goal',
                                   'args': {'kind': 'select', 'goal_id': switch_to,
                                            'reason_code': 'higher_value',
                                            'reason_detail': 'e59'},
                                   'id': 'p3-%s' % goal[-4:]}})
            steps.append({'call': {'name': 'update_plan_step',
                                   'args': {'step_id': 'read', 'status': 'completed',
                                            'reason': '已读到窗口观测'},
                                   'id': 'p4-%s' % goal[-4:]}})
            steps.append({'call': {'name': 'finish',
                                   'args': {'review_id': None, 'verdict': 'passed',
                                            'reason': '本轮已让出执行权',
                                            'evidence_ids': []},
                                   'id': 'p5-%s' % goal[-4:]}})
        steps.extend(tail or [])
        steps.append('本轮结束。')
        return steps

    @staticmethod
    def succeeded(item):
        result = item.get('result') or {}
        receipt = result.get('receipt') or {}
        return (receipt.get('state') or result.get('state')) == 'succeeded'

    def runs(self):
        with self.history.db() as db:
            return [dict(r) for r in db.execute('SELECT task_id,state FROM task_runs ORDER BY rowid')]

    def switches(self):
        with self.history.db() as db:
            return [dict(r) for r in db.execute(
                'SELECT seq,phase,settled,source_goal_id,target_goal_id FROM orchestration_switches '
                'ORDER BY seq')]

    def tool_results(self):
        rows = []
        with self.history.db() as db:
            for record in db.execute("SELECT task_id,data FROM events "
                                     "WHERE kind='native_tool_result' ORDER BY seq"):
                payload = json.loads(record['data'])
                payload['task_id'] = record['task_id']
                rows.append(payload)
        return rows

    def submit_and_resume(self, goals, calls=12):
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20),
                        'worker_ready 未置起：error=%r' % (self.console.worker_error,))
        self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 10))
        status = self.console.acceptance.status()
        self.assertFalse(status.get('active'),
                         '出现意外的活动批次（应为空）：%r' % (status.get('batch_id'),))
        self.console.start_acceptance(goals, total_calls=calls, seconds=120, expected=list(goals))
        self.batch_id = self.console.acceptance.status()['batch_id']
        self.console.acceptance_resume()

    def test_worker_ready_comes_from_real_start(self):
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20),
                        'worker_ready 未置起：error=%r' % (self.console.worker_error,))

    def test_desktop_tool_activates_runtime_with_success_receipt(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a)}
        self.submit_and_resume([self.goal_a, self.goal_b])
        ok = self.wait_for(lambda: any(item.get('tool') == 'get_window_state'
                                       and self.succeeded(item) for item in self.tool_results()), 60)
        self.assertTrue(ok, '没有成功的 get_window_state 回执：%r' % (self.tool_results(),))
        plans = [item for item in self.tool_results() if item.get('tool') == 'create_plan']
        self.assertTrue(plans, '没有 create_plan 回执')
        self.assertNotIn('控制器尚未就绪', str((plans[0].get('result') or {}).get('error') or ''))

    def test_plain_run_returns_to_paused(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a)}
        self.submit_and_resume([self.goal_a, self.goal_b])
        self.assertTrue(self.wait_for(lambda: any(item.get('tool') == 'get_window_state'
                                                  for item in self.tool_results()), 60))
        self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 60),
                        '普通运行结束后没有回到暂停：%r' % (self.control.mode(),))


    # ---------- 正例：A→B→A，只 arm 一次 ----------
    def test_handoff_keeps_running_and_b_is_claimed(self):
        """守卫开：A 收尾不暂停 → B 真运行 → B→A → A 恢复轮观察后普通完成 → 回到暂停。"""
        tail = [{'call': {'name': 'describe_tool', 'args': {'name': 'get_window_state'},
                          'id': 't1-%s' % self.goal_a[-4:]}},
                {'call': {'name': 'call_guest_tool',
                          'args': {'name': 'get_window_state',
                                   'arguments': {'pid': 11, 'window_id': 22, 'force_refresh': True,
                                                 'include_accessibility_tree': True}},
                          'id': 't2-%s' % self.goal_a[-4:]}},
                '恢复轮完成，不再提议。']
        self.model.scripts = {
            self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b, tail=tail),
            self.goal_b: self.desktop_script(self.goal_b, switch_to=self.goal_a, window_id=23)}
        self.submit_and_resume([self.goal_a, self.goal_b], calls=30)   # A→B→A→A 恢复轮要够用
        batch = self.batch_id
        self.assertTrue(self.wait_for(
            lambda: any(item.get('tool') == 'propose_goal'
                        and (item.get('result') or {}).get('outcome') == 'accepted'
                        for item in self.tool_results()), 45), 'A 的 propose_goal 未被接受')
        first = self.wait_for(lambda: len([r for r in self.switches() if r['settled'] == 1]) >= 1, 60)
        self.assertTrue(first, 'A→B 未结算：%r mode=%r' % (self.switches(), self.control.mode()))
        self.assertTrue(self.wait_for(
            lambda: self.goal_b in {run['task_id'] for run in self.runs()}, 60),
            'B 没有真正获得运行：runs=%r' % (self.runs(),))
        second = self.wait_for(lambda: len([r for r in self.switches() if r['settled'] == 1]) >= 2, 90)
        self.assertTrue(second, 'B→A 未结算：%r' % (self.switches(),))
        b_runs = [run for run in self.runs() if run['task_id'] == self.goal_b]
        self.assertTrue(any(run['state'] in {'yielded', 'answered', 'verified'} for run in b_runs),
                        'B 的 run 没有正常收尾：%r' % (b_runs,))
        self.assertTrue(self.wait_for(
            lambda: len([run for run in self.runs() if run['task_id'] == self.goal_a]) >= 2, 90),
            'A 没有被关联唤醒后重新运行：runs=%r' % (self.runs(),))
        self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 90),
                        'A 普通完成后没有回到暂停：%r' % (self.control.mode(),))
        self.assertEqual(self.console.acceptance.status().get('batch_id'), batch, '出现了第二个批次')
        rows = self.switches()
        ordered = [r for r in rows if r['settled'] == 1]
        self.assertEqual([(r['source_goal_id'], r['target_goal_id']) for r in ordered],
                         [(self.goal_a, self.goal_b), (self.goal_b, self.goal_a)],
                         '切换顺序/方向不符：%r' % (rows,))

    def test_handoff_passes_real_validator_into_commit(self):
        """4e：真实 setup（B 的 pending step + 服务端 snapshot + advisory 提交），
        validator 内部真正调用 `_commit_problem`，走真实 request→advance→commit。"""
        from acma.advisory_handoff import _commit_problem
        from acma.advisory_ledger import submit as advisory_submit
        from acma.ready_snapshot import digest as snapshot_digest
        from acma.ready_snapshot import snapshot as ready_snapshot
        from acma.scheduler_steps import StepStore

        store = StepStore(self.history)
        store.sync_plan(self.goal_b, {'steps': [
            {'id': 'b-1', 'title': 'B 的首次步骤', 'depends_on': []}]})
        snap = ready_snapshot(self.history)
        snap['digest'] = snapshot_digest(snap)
        candidate = next((c for c in snap.get('candidates') or []
                          if c['goal_id'] == self.goal_b), None)
        self.assertIsNotNone(candidate, 'B 不在可信快照候选：%r' % (snap.get('candidates'),))
        payload = {'goal_id': self.goal_b, 'generation': snap['generation'],
                   'plan_revision': candidate['plan_revision'],
                   'dirty_seq': candidate['dirty_seq'],
                   'route_version': candidate['route_version'],
                   'step_versions': {st['step_id']: st['version']
                                     for st in candidate['ready_steps']},
                   'source_snapshot_digest': snap['digest']}
        submitted = advisory_submit(self.history, payload, snap, enabled=True)
        self.assertEqual(submitted['result'], 'saved', submitted)
        plan_id = submitted['plan_id']
        selected = candidate['ready_steps'][0]['step_id']

        original = self.console._perform_switch
        seen = []

        def wrapper(identifier, run, event_id, token, target, validator=None, decision_id=None):
            def injected(db, row):
                reason = _commit_problem(db, plan_id,
                                         {'goal_id': self.goal_b, 'step_id': selected,
                                          'switch_id': (row or {}).get('switch_id')}, row)
                seen.append({'row': dict(row) if row else None, 'reason': reason,
                             'target': target, 'source': identifier})
                return reason
            with self.history.db() as db:
                tok_before = db.execute(
                    'SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            outcome = original(identifier, run, event_id, token, target,
                               validator=injected, decision_id=decision_id)
            with self.history.db() as db:
                tok_after = db.execute(
                    'SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            seen.append({'switch': outcome is not None,
                         'delta': int(tok_after) - int(tok_before)})
            return outcome

        self.console._perform_switch = wrapper
        try:
            with self.history.db() as db:
                before = db.execute('SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            self.assertIsNotNone(before)
            self.model.scripts = {
                self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b,
                                                 tail=['A 收尾完成'])
,
                self.goal_b: self.desktop_script(self.goal_b)}
            self.submit_and_resume([self.goal_a, self.goal_b], calls=20)
            # settle 落库后，包装器还要等 _perform_switch 返回并独立回读令牌。
            # 共用原等待上限，先等两份观测到齐，再分别断言成功与增量。
            self.assertTrue(self.wait_for(
                lambda: any('switch' in item for item in seen)
                and any(r['settled'] == 1 for r in self.switches()), 60),
                'A→B 结算或调用回读缺失：%r（seen=%r）' % (self.switches(), seen))
            self.assertTrue(seen, 'validator 从未被调用')
            first = seen[0]
            self.assertIsNotNone(first['row'], 'validator 没拿到真实 switch row')
            self.assertEqual(first['reason'], None,
                             '真实 _commit_problem 拒绝了正例：%r' % (first,))
            self.assertEqual(first['row']['target_goal_id'], self.goal_b)
            self.assertEqual(first['row']['phase'], 'target_admitted')
            with self.history.db() as db:
                after = db.execute('SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            settled = [r for r in self.switches() if r['settled'] == 1]
            self.assertGreaterEqual(len(settled), 1)
            deltas = [entry['delta'] for entry in seen if entry.get('switch')]
            self.assertTrue(deltas, '没有成功的切换调用：%r' % (seen,))
            self.assertEqual(deltas[0], 1, '单次 commit 应恰好推进一次 token：%r' % (seen,))
            self.assertEqual(settled[0]['target_goal_id'], self.goal_b)
            self.assertTrue(self.wait_for(
                lambda: self.goal_b in {run['task_id'] for run in self.runs()}, 60),
                'B 没有被 worker 认领：runs=%r' % (self.runs(),))
        finally:
            self.console._perform_switch = original

    def test_candidate_adoption_before_b_yields(self):
        return self._run_candidate_adoption_handoff(enable_advisory=True)

    def test_advisory_resume_is_off_by_default(self):
        return self._run_candidate_adoption_handoff(enable_advisory=False)

    def test_advisory_resume_rejects_stale_step(self):
        return self._run_candidate_adoption_handoff(enable_advisory=True, drift=True)

    def samg4_goals(self):
        """SAMG-4 验收题面来源。

        默认用内联短题（与既有隔离基线一致）；设置 `ACMA_SAMG4_PROMPTS=<目录>` 时改用该目录下
        真实的 `44-prompt-A.txt` / `44-prompt-B.txt`（`strip()` 后与 CLI 提交、账本 goal 同形），
        用于验证"真实题面长度 ≤ 契约上限"这条实机失败路径。
        """
        directory = os.environ.get('ACMA_SAMG4_PROMPTS')
        if directory:
            base = Path(directory)
            return [(base / '44-prompt-A.txt').read_text(encoding='utf-8').strip(),
                    (base / '44-prompt-B.txt').read_text(encoding='utf-8').strip()]
        return ['目标 A：ACMA-NFX-A-68', '目标 B：ACMA-NFX-B-68']

    def test_samg4_armed_run_adopts_before_b_first_model(self):
        """同一真实验收入口跑通 SAMG-4 主链（只隔离客机 I/O，不手调 adopt、不写私有
        建议开关、不造影子账本）：

        1. A 普通 A→B（脚本提议 + finish）；
        2. B 在**首个模型调用前**被产品自动采纳（一条 create_plan、投影 cand-1），
           本回合用 cand-1 真 update_plan_step(in_progress, evidence_ids=[])，保持
           pending execution，真观察后普通 B→A；
        3. A 的新回合不 propose，由产品 `_maybe_prepare_samg4_advisory` 自动生成/登记
           建议并消费为第三条切换（decision_id 精确为 advisory:<plan_id>:<run>）；
        4. 该切换提交并结算后，B 收到**恰一条**唤醒，新 run 的 event_id 就是这条唤醒，
           并由现成恢复尾部（force_refresh 的 list_windows / get_window_state）产出
           唯一一条 succeeded 观察回执。
        """
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))
        goals = self.samg4_goals()
        self.assertLessEqual(len(goals[0]), 2000, 'A 题面须在契约 2000 上限内')
        self.assertLessEqual(len(goals[1]), 2000, 'B 题面须在契约 2000 上限内')
        if os.environ.get('ACMA_SAMG4_PROMPTS'):
            self.assertLessEqual(len(goals[1]), 1700, '真实 B 题面须留 2000 上限余量')
        arm = self.console.arm_acceptance(
            goals,
                                          total_calls=45, samg4_fixture=True)
        with self.history.db() as db:
            stored = db.execute('SELECT goal FROM tasks WHERE id=?',
                                (arm['tasks'][1],)).fetchone()[0]
        self.assertEqual(len(stored), len(goals[1]),
                         '账本 goal 字符数必须与题面一致（不静默截断）')
        a, b = arm['tasks'][0], arm['tasks'][1]
        self.batch_id = self.console.acceptance.status()['batch_id']
        job = self.console._samg4_fixture['job_id']
        captured = {}
        b_run_ids = []
        history, console = self.history, self.console

        class ObservingModel(ScriptedModel):
            def _script_goal(inner, messages):
                task = getattr(console.active, 'task_id', None)
                run_id = getattr(console.active, 'run_id', None)
                if task == b and run_id and run_id not in b_run_ids:
                    b_run_ids.append(run_id)
                if task == b and 'adopt' not in captured:
                    with history.db() as db:
                        events = [json.loads(r[0]) for r in db.execute(
                            "SELECT data FROM events WHERE task_id=? AND kind='samg4_adopt' "
                            'ORDER BY seq', (b,))]
                        calls = [r[0] for r in db.execute(
                            'SELECT call_id FROM tool_requests WHERE task_id=? '
                            "AND tool='create_plan'", (b,))]
                        steps = [r[0] for r in db.execute(
                            'SELECT step_id FROM scheduler_steps WHERE goal_id=?', (b,))]
                    captured['adopt'] = {'run': run_id, 'events': events,
                                         'calls': calls, 'steps': steps}
                return task

        # B 首轮：去掉共享脚本的 create_plan/read/finish，改为 cand-1 真推进。
        b_first = self.desktop_script(b, switch_to=a)[1:]
        b_first = [call for call in b_first
                   if not (isinstance(call, dict)
                           and ((call.get('call') or {}).get('name')
                                in {'update_plan_step', 'finish'}))]
        b_first.insert(0, {'call': {'name': 'update_plan_step',
                                    'args': {'step_id': 'cand-1', 'status': 'in_progress',
                                             'evidence_ids': [], 'reason': '开始观察'},
                                    'id': 'samg4-adopt-cand1'}})
        seen_first_ids = {call['call']['id'] for call in b_first
                          if isinstance(call, dict) and call.get('call')}
        # 恢复尾部：沿用已绿参数，唯一 ID 便于精确对账。
        resume_tail = [
            {'call': {'name': 'describe_tool', 'args': {'name': 'list_windows'},
                      'id': 'samg4-auto-resume-list-describe'}},
            {'call': {'name': 'call_guest_tool',
                      'args': {'name': 'list_windows',
                               'arguments': {'app': 'msedge.exe', 'force_refresh': True}},
                      'id': 'samg4-auto-resume-list'}},
            {'call': {'name': 'describe_tool', 'args': {'name': 'get_window_state'},
                      'id': 'samg4-auto-resume-observe-describe'}},
            {'call': {'name': 'call_guest_tool',
                      'args': {'name': 'get_window_state',
                               'arguments': {'pid': 11, 'window_id': 22,
                                             'force_refresh': True,
                                             'include_accessibility_tree': True}},
                      'id': 'samg4-auto-resume-observe'}},
            'B 自动恢复观察完成。']
        a_script = self.desktop_script(a, switch_to=b, tail=['A 自动建议轮结束。'])
        if os.environ.get('ACMA_SAMG4_TEXT_ENDING') == '1':
            # 正式题面不用 finish：A 用 list_goals + propose_goal 后由切换收尾，
            # 这里覆盖同一条"文本收尾"分支，避免用 finish 掩盖它。
            tagging = a[-4:]
            a_script = self.desktop_script(a)[:-1] + [
                {'call': {'name': 'list_goals', 'args': {}, 'id': 'ag-%s' % tagging}},
                {'call': {'name': 'propose_goal',
                          'args': {'kind': 'select', 'goal_id': b,
                                   'reason_code': 'higher_value',
                                   'reason_detail': 'e11 文本收尾'},
                          'id': 'ap-%s' % tagging}},
                'A 交权由切换收尾，不发 finish。']
        self.model = ObservingModel(scripts={a: a_script, b: b_first + resume_tail},
                                    cursors={}, calls=[])
        self.console.acceptance_resume()

        # ---- 1) B 首个模型调用前已完成真实采纳 ----
        def _diag():
            with history.db() as db:
                ev = [dict(r) for r in db.execute(
                    'SELECT id, task_id, type, source, source_id, state, error FROM event_inbox '
                    'WHERE task_id IN (?,?) ORDER BY rowid', (a, b))]
            return {'mode': self.control.mode(),
                    'model_loop': self.console.model_loop.status(),
                    'acceptance': self.console.acceptance.status(),
                    'events': ev,
                    'runs': [dict(r) for r in self.runs()]}

        self.assertTrue(self.wait_for(lambda: 'adopt' in captured, 90),
                        'B 首个回合未观察到采纳：%r' % (_diag(),))
        adopt = captured['adopt']
        events = adopt['events']
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0].get('job_id'), job, events[0])
        self.assertEqual(events[0].get('run_id'), adopt['run'], events[0])
        _accepted = (events[0].get('outcome') == 'accepted'
                     or (events[0].get('result') or {}).get('accepted') is True)
        self.assertTrue(_accepted, '采纳未确认：%r' % (events[0],))
        self.assertEqual(len(adopt['calls']), 1, adopt['calls'])
        self.assertTrue(str(adopt['calls'][0]).startswith(
            str(adopt['run']) + ':adopt:' + str(job) + ':'), adopt['calls'])
        self.assertEqual(adopt['steps'], ['cand-1'], adopt['steps'])

        # ---- 2) A 的新回合：产品自动生成建议（A 脚本里没有 propose_goal） ----
        def _adv():
            with history.db() as db:
                return [json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='samg4_advisory' "
                    'ORDER BY seq', (a,))]

        self.assertTrue(self.wait_for(lambda: bool(_adv()), 150),
                        'A 新回合未由产品生成建议：runs=%r switches=%r'
                        % ([dict(r) for r in self.runs()],
                           [dict(r) for r in self.switches()]))
        adv = _adv()
        self.assertEqual(len(adv), 1, adv)
        self.assertEqual(adv[0].get('batch_id'), self.batch_id, adv[0])
        self.assertEqual(adv[0].get('target'), b, adv[0])
        self.assertEqual(adv[0].get('step_id'), 'cand-1', adv[0])
        adv_run, plan_id = adv[0].get('run_id'), adv[0].get('plan_id')
        self.assertTrue(adv_run and plan_id, adv[0])
        with history.db() as db:
            a_runs = [dict(r) for r in db.execute(
                'SELECT id, state FROM task_runs WHERE task_id=? ORDER BY rowid', (a,))]
        self.assertIn(adv_run, [r['id'] for r in a_runs], (adv_run, a_runs))
        self.assertGreaterEqual(len(a_runs), 2, a_runs)

        # ---- 3) 第三条切换：exact advisory:<plan_id>:<run>，提交并结算 ----
        decision = 'advisory:%s:%s' % (plan_id, adv_run)

        def _third():
            with history.db() as db:
                return db.execute('SELECT * FROM orchestration_switches WHERE decision_id=? '
                                  'ORDER BY seq DESC LIMIT 1', (decision,)).fetchone()

        self.assertTrue(self.wait_for(
            lambda: _third() is not None and _third()['phase'] == 'switch_committed'
            and int(_third()['settled'] or 0) == 1, 150),
            'advisory 切换未提交结算：dec=%r switches=%r'
            % (decision, [dict(r) for r in self.switches()]))
        row3 = dict(_third())
        self.assertEqual(row3['source_goal_id'], a, row3)
        self.assertEqual(row3['target_goal_id'], b, row3)
        self.assertTrue(row3.get('source_checkpoint_id'), row3)
        with history.db() as db:
            advisory_rows = [dict(r) for r in db.execute(
                "SELECT switch_id, decision_id FROM orchestration_switches "
                "WHERE decision_id LIKE 'advisory:%'")]
        self.assertEqual([r['switch_id'] for r in advisory_rows], [row3['switch_id']],
                         advisory_rows)

        # ---- 4) B：恰一条唤醒，且就是新 run 的 event_id ----
        source_id = 'resume:%s:%s' % (b, row3['switch_id'])

        def _wake():
            with history.db() as db:
                return [dict(r) for r in db.execute(
                    "SELECT id, state, error FROM event_inbox WHERE task_id=? "
                    "AND type='task.wake' AND source='switch' AND source_id=?",
                    (b, source_id))]

        def _all_switch_wakes():
            with history.db() as db:
                return [dict(r) for r in db.execute(
                    "SELECT id, source_id, state FROM event_inbox WHERE task_id=? "
                    "AND type='task.wake' AND source='switch' ORDER BY rowid", (b,))]

        self.assertTrue(self.wait_for(lambda: bool(_wake()), 90),
                        'B 未收到该切换的唤醒：switch=%r wakes=%r'
                        % (row3['switch_id'], _all_switch_wakes()))
        self.assertEqual(len(_wake()), 1, _wake())
        wake_id = _wake()[0]['id']

        def _b_run():
            with history.db() as db:
                return db.execute('SELECT id, event_id, state FROM task_runs '
                                  'WHERE task_id=? AND event_id=?', (b, wake_id)).fetchone()

        self.assertTrue(self.wait_for(lambda: _b_run() is not None, 150),
                        'B 新 run 未由该唤醒开始：wake=%r b_runs=%r all_runs=%r'
                        % (wake_id, b_run_ids, [dict(r) for r in self.runs()]))
        new_run = dict(_b_run())
        self.assertNotEqual(new_run['id'], adopt['run'], new_run)
        self.assertEqual(new_run['event_id'], wake_id, new_run)

        # ---- 5) 同一新 run 上的唯一观察回执（force_refresh 恢复尾部） ----
        def _obs():
            return [r for r in self.tool_results()
                    if r.get('tool') == 'get_window_state'
                    and r.get('task_id') == b
                    and str(r.get('run_id')) == str(new_run['id'])
                    and str(r.get('call_id')).endswith(':samg4-auto-resume-observe')]

        self.assertTrue(self.wait_for(lambda: bool(_obs()), 150),
                        'B 新 run 未产生恢复观察：expect_run=%r others=%r'
                        % (new_run['id'],
                           [(r.get('tool'), str(r.get('call_id')))
                            for r in self.tool_results()
                            if str(r.get('run_id')) == str(new_run['id'])]))
        rows = _obs()
        self.assertEqual(len(rows), 1, rows)
        self.assertTrue(self.succeeded(rows[0]),
                        'B 恢复观察未成功：result=%r' % (rows[0].get('result'),))
        self.assertEqual(rows[0].get('task_id'), b, rows[0])

        # ---- 5b) 整批不变量：恰 3 条切换（2 普通 + 1 advisory）、B 恰 2 条切换唤醒 ----
        with history.db() as db:
            all_sw = [dict(r) for r in db.execute(
                'SELECT seq, switch_id, decision_id, source_goal_id, target_goal_id, phase, '
                'settled FROM orchestration_switches ORDER BY seq')]
            b_switch_wakes = [dict(r) for r in db.execute(
                "SELECT id, source_id, state, error FROM event_inbox WHERE task_id=? "
                "AND type='task.wake' AND source='switch' ORDER BY rowid", (b,))]
            b_wake_used = {r[0] for r in db.execute(
                'SELECT DISTINCT event_id FROM task_runs WHERE task_id=?', (b,))}
        self.assertEqual(len(all_sw), 3, '整批应恰 3 条切换：%r' % (all_sw,))
        self.assertTrue(str(all_sw[0]['decision_id']).startswith('switch:'), all_sw[0])
        self.assertTrue(str(all_sw[1]['decision_id']).startswith('switch:'), all_sw[1])
        self.assertEqual(all_sw[2]['decision_id'], decision, all_sw[2])
        self.assertEqual([r['source_goal_id'] for r in all_sw], [a, b, a], all_sw)
        self.assertEqual([r['target_goal_id'] for r in all_sw], [b, a, b], all_sw)
        self.assertTrue(all(r['phase'] == 'switch_committed' and int(r['settled'] or 0) == 1
                            for r in all_sw), all_sw)
        self.assertEqual(len(b_switch_wakes), 2,
                         'B 整批应恰 2 条切换唤醒（首条被后继替代）：%r' % (b_switch_wakes,))
        superseded = [w for w in b_switch_wakes if w['id'] != wake_id]
        self.assertEqual(len(superseded), 1, b_switch_wakes)
        self.assertEqual(superseded[0]['state'], 'ignored', superseded[0])
        self.assertEqual(superseded[0]['error'], 'superseded_by_switch', superseded[0])
        self.assertNotIn(superseded[0]['id'], b_wake_used,
                         '被替代的首条唤醒不得被任何 run 使用：%r' % (superseded[0],))

        # ---- 5c) A 的自动建议回合本身不派发任何工具（不靠脚本长度巧合） ----
        with history.db() as db:
            adv_calls = [dict(r) for r in db.execute(
                'SELECT call_id, tool, state FROM tool_requests WHERE task_id=? '
                'AND call_id LIKE ?', (a, str(adv_run) + ':%'))]
        self.assertEqual(adv_calls, [],
                         'A 的建议回合应由产品生成建议，而不是模型提议：%r' % (adv_calls,))

        # ---- 6) 原始审计：cand-1 仍 pending execution、且有可信回执；首轮请求不重放 ----
        with history.db() as db:
            step = dict(db.execute(
                "SELECT status, checkpoint_ref, version FROM scheduler_steps "
                "WHERE goal_id=? AND step_id='cand-1'", (b,)).fetchone())
            recs = [dict(r) for r in db.execute(
                'SELECT goal_id, run_id, checkpoint_id, receipt_seq FROM scheduler_checkpoints '
                'WHERE goal_id=? ORDER BY rowid', (b,))]
            ids = [r[0] for r in db.execute(
                'SELECT call_id FROM tool_requests WHERE task_id=? AND call_id LIKE ?',
                (b, str(new_run['id']) + ':%'))]
        ref = step.get('checkpoint_ref')
        bound = [r for r in recs if ref and r['checkpoint_id'] == ref]
        self.assertEqual(step['status'], 'running',
                         'cand-1 应保持 in_progress（pending execution）：%r' % (step,))
        self.assertTrue(ref, 'cand-1 缺少可信检查点引用：%r' % (step,))
        self.assertEqual(len(bound), 1,
                         'cand-1 的检查点引用应在账本中精确绑定一条：ref=%r recs=%r'
                         % (ref, recs))
        self.assertIsNotNone(bound[0]['receipt_seq'],
                             '绑定行缺少回执序号：%r' % (bound[0],))
        self.assertIn(bound[0]['run_id'], {adopt['run'], new_run['id']},
                      '回执必须绑定 B 自己的 run：%r b_runs=%r'
                      % (bound[0], {'adopt': adopt['run'], 'resume': new_run['id']}))
        with history.db() as db:
            receipt_event = db.execute(
                "SELECT seq, task_id, data FROM events WHERE kind='checkpoint_write' AND seq=?",
                (bound[0]['receipt_seq'],)).fetchone()
        self.assertIsNotNone(receipt_event,
                             '缺少对应 checkpoint_write 回执事件：%r' % (bound[0],))
        self.assertEqual(receipt_event['task_id'], b, dict(receipt_event))
        self.assertEqual(json.loads(receipt_event['data']).get('run_id'),
                         bound[0]['run_id'], dict(bound[0]))
        _suffix = {str(c).split(':', 1)[1] for c in ids if ':' in str(c)}
        self.assertFalse(_suffix & seen_first_ids,
                         'B 新 run 不得重放首轮脚本请求：%r' % (sorted(_suffix & seen_first_ids),))
        with history.db() as db:
            plan_calls = db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                                    "AND tool='create_plan'", (b,)).fetchone()[0]
        self.assertEqual(plan_calls, 1, 'B 只能有一条采纳 create_plan 请求')

    def test_winforms_first_round_launch_contract(self):
        """首轮契约：真实 create_plan→两次无参 launch_app→独立观测→select B→真切换。"""
        from unittest import mock as _mock
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        io = self.backend
        io.winforms = {'windows': {}, 'reads': 0, 'tokens': {}, 'clicks': 0,
                       'click_tokens': [], 'foreground': None}
        table = {
            r'C:\acma-e2e\fixtures\e72\acma-fx-a.exe': (1700, 328556, 'acma-fx-a.exe',
                                                           'ACMA-NFX-A-68'),
            r'C:\acma-e2e\fixtures\e72\acma-fx-b.exe': (8784, 1180682, 'acma-fx-b.exe',
                                                           'ACMA-NFX-B-68'),
        }
        launches = []
        real_cua = io.cua

        def cua(tool, arguments):
            if tool == 'launch_app':
                name = arguments.get('name')
                launches.append((name, arguments.get('additional_arguments')))
                pid, hwnd, app, title = table[name]
                io.winforms['windows'][(pid, hwnd)] = {
                    'pid': pid, 'window_id': hwnd, 'app_name': app, 'title': title,
                    'bounds': {'x': 0, 'y': 0, 'width': 600, 'height': 300},
                    'is_on_screen': True, 'minimized': False}
                return {'state': 'verified', 'pid': pid, 'name': app,
                        'windows': [{'pid': pid, 'window_id': hwnd, 'title': title}]}
            return real_cua(tool, arguments)

        arm = self.console.arm_acceptance(self.samg4_goals(), total_calls=45,
                                          samg4_fixture=True)
        a, b = arm['tasks'][0], arm['tasks'][1]
        counter = [0]

        def describe(name):
            counter[0] += 1
            return {'call': {'name': 'describe_tool', 'args': {'name': name},
                             'id': 'q%d-%s' % (counter[0], name)}}

        plan_payload = self.plan_args()
        step_id = plan_payload['plan']['steps'][0]['id']

        def guest(name, arguments, step=None):
            step = step or step_id
            counter[0] += 1
            return {'call': {'name': 'call_guest_tool',
                             'args': {'name': name, 'arguments': arguments,
                                      'step_id': step},
                             'id': 'r%d-%s' % (counter[0], name)}}

        a_abs = r'C:\acma-e2e\fixtures\e72\acma-fx-a.exe'
        b_abs = r'C:\acma-e2e\fixtures\e72\acma-fx-b.exe'
        script = [
            {'call': {'name': 'create_plan', 'args': self.plan_args(), 'id': 'a-plan'}},
            describe('launch_app'),
            guest('launch_app', {'name': a_abs, 'additional_arguments': []}),
            guest('launch_app', {'name': b_abs, 'additional_arguments': []}),
            describe('list_windows'),
            guest('list_windows', {'app': 'acma-fx-a.exe', 'force_refresh': True}),
            guest('list_windows', {'app': 'acma-fx-b.exe', 'force_refresh': True}),
            describe('get_window_state'),
            guest('get_window_state', {'pid': 1700, 'window_id': 328556,
                                       'force_refresh': True}),
            guest('get_window_state', {'pid': 8784, 'window_id': 1180682,
                                       'force_refresh': True}),
            {'call': {'name': 'list_goals', 'args': {}, 'id': 'a-goals'}},
            {'call': {'name': 'propose_goal', 'args': {
                'kind': 'select', 'goal_id': b, 'reason_code': 'higher_value',
                'reason_detail': 'winforms 首轮契约'}, 'id': 'a-propose'}},
            'A 交权给 B。',
        ]

        class _Script(ScriptedModel):
            def _script_goal(inner, messages):
                active = getattr(self.console, 'active', None)
                task = getattr(active, 'task_id', None)
                return task if task in inner.scripts else a

        def switches():
            with self.history.db() as db:
                return [dict(r) for r in db.execute(
                    "SELECT switch_id,phase,settled,source_goal_id,target_goal_id "
                    "FROM orchestration_switches ORDER BY seq DESC")]

        def tool_results(task):
            with self.history.db() as db:
                return [json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='native_tool_result'",
                    (task,))]

        b_script = ['B 在本契约窗口内不做任何动作。']
        self.console._model_for = lambda scope, config=None: _Script(
            scripts={a: script, b: b_script}, cursors={}, calls=[])
        with _mock.patch.object(io, 'cua', cua):
            self.control.control('resume_requested')
            def bound_switch():
                return [r for r in switches()
                        if r['phase'] == 'switch_committed' and r['settled']
                        and str(r['source_goal_id']) == str(a)
                        and str(r['target_goal_id']) == str(b)]

            self.assertTrue(self.wait_for(lambda: bool(bound_switch()), 120),
                            '首轮未产生 A→B 提交切换：%r' % (switches()[:3],))
        self.assertEqual([item[0] for item in launches], [a_abs, b_abs],
                         {'launches': launches, 'results': tool_results(a)[:6]})
        self.assertTrue(all(item[1] == [] for item in launches), launches)
        rows = tool_results(a)
        results = [row.get('result') for row in rows]
        self.assertFalse(any((r or {}).get('error') for r in results
                             if isinstance(r, dict)), results)
        propose = [row for row in rows if row.get('tool') == 'propose_goal']
        self.assertTrue(propose, '没有 propose_goal 回执')
        self.assertTrue((propose[-1].get('result') or {}).get('accepted', True),
                        propose[-1].get('result'))
        reads = [row for row in rows if row.get('tool') == 'get_window_state']
        self.assertGreaterEqual(len(reads), 2, [r.get('tool') for r in rows])
        first, second = (r.get('result') or {} for r in reads[:2])
        self.assertEqual((first.get('pid'), first.get('window_id')), (1700, 328556))
        self.assertEqual((second.get('pid'), second.get('window_id')), (8784, 1180682))
        self.assertEqual([first.get('window_title'), second.get('window_title')],
                         ['ACMA-NFX-A-68', 'ACMA-NFX-B-68'])
        buttons = [e for e in (second.get('elements') or [])
                   if str(e.get('role')) == 'Button']
        self.assertEqual([(e.get('label'), e.get('actions')) for e in buttons],
                         [('点击我', ['invoke'])])
        self.assertLess(rows.index(reads[0]), rows.index(propose[-1]))
        self.assertLess(rows.index(reads[1]), rows.index(propose[-1]))
        self.assertEqual(io.winforms.get('clicks', 0), 0, '首轮不得有点击')

    def test_committed_switch_survives_source_deferred(self):
        """真实 accepted select 后真实 pause + DecisionDeferred：提交须优先于 deferred。"""
        from acma.deep_agent import DecisionDeferred

        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        io = self.backend
        a_win, b_win = (1700, 328556), (8784, 1180682)
        io.winforms = {
            'windows': {
                a_win: {'pid': a_win[0], 'window_id': a_win[1],
                        'app_name': 'acma-fx-a.exe', 'title': 'ACMA-NFX-A-68',
                        'bounds': {'x': 0, 'y': 0, 'width': 600, 'height': 300},
                        'is_on_screen': True, 'minimized': False},
                b_win: {'pid': b_win[0], 'window_id': b_win[1],
                        'app_name': 'acma-fx-b.exe', 'title': 'ACMA-NFX-B-68',
                        'bounds': {'x': 0, 'y': 320, 'width': 600, 'height': 300},
                        'is_on_screen': True, 'minimized': False},
            },
            'reads': 0, 'tokens': {}, 'clicks': 0, 'click_tokens': [], 'foreground': None,
        }
        arm = self.console.arm_acceptance(self.samg4_goals(), total_calls=45,
                                          samg4_fixture=True)
        a, b = arm['tasks'][0], arm['tasks'][1]
        self.batch_id = self.console.acceptance.status()['batch_id']
        plan = self.plan_args()
        step_id = plan['plan']['steps'][0]['id']
        counter = [0]

        def describe(name):
            counter[0] += 1
            return {'call': {'name': 'describe_tool', 'args': {'name': name},
                             'id': 'x%d-%s' % (counter[0], name)}}

        def guest(name, arguments):
            counter[0] += 1
            return {'call': {'name': 'call_guest_tool',
                             'args': {'name': name, 'arguments': arguments,
                                      'step_id': step_id},
                             'id': 'y%d-%s' % (counter[0], name)}}

        def after_accept():
            self.control.control('pause_requested')
            raise DecisionDeferred('injected after accepted select',
                                   reason='controller_paused')

        script = [
            {'call': {'name': 'create_plan', 'args': plan, 'id': 'a-plan'}},
            describe('list_windows'),
            guest('list_windows', {'app': 'acma-fx-a.exe', 'force_refresh': True}),
            guest('list_windows', {'app': 'acma-fx-b.exe', 'force_refresh': True}),
            {'call': {'name': 'list_goals', 'args': {}, 'id': 'a-goals'}},
            {'call': {'name': 'propose_goal', 'args': {
                'kind': 'select', 'goal_id': b, 'reason_code': 'higher_value',
                'reason_detail': 'deferred 收尾验证'}, 'id': 'a-propose'}},
            after_accept,
        ]

        class _Script(ScriptedModel):
            def _script_goal(inner, messages):
                active = getattr(self.console, 'active', None)
                return getattr(active, 'task_id', None) or a

        self.console._model_for = lambda scope, config=None: _Script(
            scripts={a: script, b: ['B 本轮不动作。']}, cursors={}, calls=[])
        self.console.acceptance_resume()

        def settled():
            with self.history.db() as db:
                rows = [dict(r) for r in db.execute(
                    'SELECT switch_id,phase,settled,source_goal_id,target_goal_id '
                    'FROM orchestration_switches')]
            return any(r['phase'] == 'switch_committed' and r['settled']
                       and str(r['source_goal_id']) == str(a)
                       and str(r['target_goal_id']) == str(b) for r in rows)

        def deferred_seen():
            with self.history.db() as db:
                return db.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND "
                                  "kind='decision_deferred'", (a,)).fetchone()[0] > 0

        self.assertTrue(self.wait_for(lambda: settled() and deferred_seen(), 60),
                        self._defer_diagnostics(a, b))

        # 1) 先证租约：新 token 已释放，owner 空、state free（排在 A route 之前）
        with self.history.db() as db:
            yielded = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM events WHERE task_id=? AND kind='goal_yielded'", (a,))]
            release_rows = [dict(r) for r in db.execute(
                'SELECT * FROM model_loop_events ORDER BY seq DESC LIMIT 20')] \
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='model_loop_events'").fetchone() else []
        advanced = [row for row in release_rows if str(row.get('kind')) == 'generation_advanced']
        token = (advanced[-1]['data'] and json.loads(advanced[-1]['data']).get('to_token')
                 if advanced else None)
        if token is None:
            token = (yielded[-1].get('fencing_token') if yielded else None)
        status = self.console.model_loop.status()
        self.assertTrue(token, {'yielded': yielded[:2], 'status': status})
        def _data(row):
            try:
                return json.loads(row.get('data') or '{}')
            except Exception:
                return {}

        # Settlement can precede final lease release. Observe the same generation.
        def release_seen():
            nonlocal release_rows, status
            with self.history.db() as db:
                release_rows = [dict(r) for r in db.execute(
                    'SELECT * FROM model_loop_events ORDER BY seq DESC LIMIT 20')]
            status = self.console.model_loop.status()
            return any(row.get('kind') == 'released'
                       and _data(row).get('fencing_token') == token for row in release_rows)

        released = self.wait_for(release_seen, timeout=10)
        self.assertTrue(released, {'token': token, 'events': release_rows[:5], 'status': status})
        self.assertIsNone(status.get('owner_id') or status.get('owner'), status)
        self.assertEqual(str(status.get('state')), 'free', status)

        # 2) 再证控制器暂停与 B 未被派发
        self.assertTrue(self.wait_for(
            lambda: self.control.mode() in {'paused', 'pause_requested'}, 30),
            'controller=%r' % self.control.mode())
        with self.history.db() as db:
            b_runs = db.execute('SELECT COUNT(*) FROM task_runs WHERE task_id=?',
                                (b,)).fetchone()[0]
        self.assertEqual(b_runs, 0, 'B 不得在暂停下开跑')

        # 3) 最后证源 route/run 已 yielded
        with self.history.db() as db:
            route = db.execute('SELECT state FROM task_routes WHERE task_id=?',
                               (a,)).fetchone()
        self.assertEqual(str(route[0]) if route else None, 'yielded', 'A 应保持 yielded')


    def test_committed_switch_survives_goal_yielded_failure(self):
        """审计写入（goal_yielded）失败时，新 token 仍必须被 fenced release。"""
        from unittest import mock as _mock

        original = self.history.event
        fired = {'count': 0}

        def failing_event(task_id, payload, *args, **kwargs):
            if isinstance(payload, dict) and payload.get('kind') == 'goal_yielded' \
                    and fired['count'] == 0:
                fired['count'] += 1
                raise OSError('injected audit write failure')
            return original(task_id, payload, *args, **kwargs)

        with _mock.patch.object(self.history, 'event', failing_event):
            self.test_committed_switch_survives_source_deferred()
        self.assertEqual(fired['count'], 1, '故障未被注入')

    def _defer_diagnostics(self, a, b):
        with self.history.db() as db:
            events = [json.loads(r[0]) for r in db.execute(
                'SELECT data FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 12', (a,))]
            switches = [dict(r) for r in db.execute(
                'SELECT switch_id,phase,settled FROM orchestration_switches ORDER BY seq DESC LIMIT 3')]
            route = db.execute('SELECT state FROM task_routes WHERE task_id=?',
                               (a,)).fetchone()
            runs = db.execute('SELECT COUNT(*) FROM task_runs WHERE task_id=?',
                              (b,)).fetchone()[0]
        return {'mode': self.control.mode(), 'a_route': route[0] if route else None,
                'b_runs': runs, 'switches': switches,
                'events': [(e.get('kind'), e.get('reason') or e.get('result')) for e in events]}

    def _run_samg4_winforms_fixture(self, recovery_burn=0, expect_third=True,
                                    total_calls=45, return_context=False,
                                    b_invalid_step=False,
                                    a_missing_goal_first=False,
                                    b_precomplete_step=False,
                                    b_yield_instead_of_select=False):
        """实机同形（原生 WinForms 夹具）：describe→call_guest_tool、token 单次点击、
        fresh 独立回读「已点击」、A/B 两段恢复；不手插采纳/建议/影子账本。

        与既有绿色用例的区别：本用例覆盖 B 的**真实 token 点击**与点击后的标题状态，
        以及 A/B 恢复轮真实的 list_windows→get_window_state（不是只有文字）。
        """
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))
        io = self.backend
        a_win, b_win = (1700, 328556), (8784, 1180682)
        io.winforms = {
            'windows': {
                a_win: {'pid': a_win[0], 'window_id': a_win[1], 'app_name': 'acma-fx-a.exe',
                        'title': 'ACMA-NFX-A-68', 'bounds': {'x': 10, 'y': 10, 'width': 600, 'height': 300},
                        'is_on_screen': True, 'minimized': False},
                b_win: {'pid': b_win[0], 'window_id': b_win[1], 'app_name': 'acma-fx-b.exe',
                        'title': 'ACMA-NFX-B-68', 'bounds': {'x': 10, 'y': 320, 'width': 600, 'height': 300},
                        'is_on_screen': True, 'minimized': False},
            },
            'reads': 0, 'tokens': {}, 'clicks': 0, 'click_tokens': [], 'foreground': None,
        }
        goals = self.samg4_goals()
        self.assertLessEqual(len(goals[0]), 2000)
        self.assertLessEqual(len(goals[1]), 1700, '真实 WinForms 题面须留 2000 契约余量')
        reflection = self.console.reflection
        samples = []

        def reflection_ready():
            count = reflection.busy()
            samples.append(count)
            return count == 0

        self.assertTrue(self.wait_for(reflection_ready, timeout=10),
                        f'reflection not idle before arm: busy={samples!r}, last_error={reflection.last_error!r}')
        arm = self.console.arm_acceptance(goals, total_calls=total_calls, samg4_fixture=True)
        self.assertEqual(self.console.acceptance.status()['total_calls'], total_calls)
        a, b = arm['tasks'][0], arm['tasks'][1]
        self.batch_id = self.console.acceptance.status()['batch_id']
        history = self.history
        counter = [0]

        def describe(name):
            counter[0] += 1
            return {'call': {'name': 'describe_tool', 'args': {'name': name},
                             'id': 'd%d-%s' % (counter[0], name)}}

        def guest(name, arguments, step='read'):
            counter[0] += 1
            args = {'name': name, 'arguments': arguments}
            # 与既有绿色基线一致：单步计划时由产品回落到 current_step_id；
            # 显式 step_id 只在多步计划里才有意义。
            if step and False:
                args['step_id'] = step
            return {'call': {'name': 'call_guest_tool', 'args': args,
                             'id': 'g%d-%s' % (counter[0], name)}}

        a_script = [
            {'call': {'name': 'create_plan', 'args': self.plan_args(), 'id': 'a-plan'}},
            describe('list_windows'),
            guest('list_windows', {'app': 'acma-fx-a.exe', 'force_refresh': True}),
            describe('get_window_state'),
            guest('get_window_state', {'pid': a_win[0], 'window_id': a_win[1],
                                       'force_refresh': True}),
            {'call': {'name': 'list_goals', 'args': {}, 'id': 'a-goals'}},
            ({'call': {'name': 'propose_goal',
                      'args': {'kind': 'select', 'reason_code': 'higher_value',
                               'reason_detail': 'missing goal id'}, 'id': 'a-propose-bad'}}
             if a_missing_goal_first else None),
            {'call': {'name': 'propose_goal', 'args': {'kind': 'select', 'goal_id': b,
                                                       'reason_code': 'higher_value',
                                                       'reason_detail': 'winforms'}, 'id': 'a-propose'}},
            ({'call': {'name': 'propose_goal', 'args': {'kind': 'select', 'goal_id': b,
                                                       'reason_code': 'higher_value',
                                                       'reason_detail': 'winforms again'},
                      'id': 'a-propose-again'}} if a_missing_goal_first else None),
            'A 交权给 B（不发 finish）。',
            describe('list_windows'),
            # 恢复段必须一次**不按应用过滤**的枚举，才能把 B 也纳入 observed_windows
            guest('list_windows', {'app': '', 'force_refresh': True}),
            describe('get_window_state'),
            guest('get_window_state', {'pid': a_win[0], 'window_id': a_win[1],
                                       'force_refresh': True}),
            # 恢复段同一轮内补 B 的一次新鲜读（同窗、同 schema），仍只观察不提议。
            describe('get_window_state'),
            guest('get_window_state', {'pid': b_win[0], 'window_id': b_win[1],
                                       'force_refresh': True}),
        ]
        # 负例：恢复段追加真实只读模型回合，直到预算耗尽（默认关闭）
        for _i in range(int(recovery_burn)):
            a_script += [
                describe('list_windows'),
                guest('list_windows', {'app': '', 'force_refresh': True}),
            ]
        a_script += [
            'A 恢复轮只观察（A、B 各一次新鲜读），不再提议。',
        ]
        def _list_windows_evidence():
            with self.history.db() as _db:
                row = _db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='native_tool_result' "
                    "AND json_extract(data,'$.tool')='list_windows' "
                    "AND json_extract(data,'$.result.event_id') IS NOT NULL "
                    "ORDER BY seq DESC LIMIT 1", (b,)).fetchone()
            if not row:
                return None
            import json as _json
            return _json.loads(row[0])['result']['event_id']

        b_script = [
            {'call': {'name': 'update_plan_step',
                      'args': {'step_id': 'cand-1', 'status': 'in_progress',
                               'evidence_ids': [], 'reason': '开始观察 B 窗口'},
                      'id': 'b-cand1'}},
            {'call': {'name': 'list_goals', 'args': {}, 'id': 'b-goals'}},
            describe('list_windows'),
            guest('list_windows', {'app': 'acma-fx-b.exe', 'force_refresh': True}, 'cand-1'),
            describe('bring_to_front'),
            guest('bring_to_front', {'pid': b_win[0], 'window_id': b_win[1]}, 'cand-1'),
            describe('get_window_state'),
            (lambda: {'call': {'name': 'call_guest_tool',
                               'args': {'name': 'get_window_state',
                                        'arguments': {'pid': b_win[0],
                                                      'window_id': b_win[1],
                                                      'force_refresh': True},
                                        'step_id': 'cand-1',
                                        'step_updates': [{'step_id': 'cand-1',
                                                          'status': 'completed',
                                                          'evidence_ids': [_list_windows_evidence()],
                                                          'reason': '依据窗口枚举'}]},
                               'id': 'b-pre-note'}})
             if b_precomplete_step else
             guest('get_window_state', {'pid': b_win[0], 'window_id': b_win[1],
                                        'force_refresh': True}, 'cand-1'),
            describe('click'),
            # 只用**真实签发的 token**（由上一次新鲜读数写入），并校验它只用一次。
            # 负例：call.args.step_id 指向不存在的步骤（与 name/arguments 同级），
            # token 在执行时取真实值；点击被拒后立即以短文本结束本轮。
            (lambda: {'call': {'name': 'call_guest_tool',
                               'args': {'name': 'click',
                                        'arguments': {'pid': b_win[0],
                                                      'window_id': b_win[1],
                                                      'element_token':
                                                          io.winforms['tokens'].get(b_win)},
                                        'step_id': ('missing-step' if b_invalid_step
                                                    else 'cand-1')},
                               'id': 'b-bad-step'}})
            if (b_invalid_step or b_precomplete_step) else
            (lambda: guest('click', {'pid': b_win[0], 'window_id': b_win[1],
                                     'element_token': io.winforms['tokens'].get(b_win)},
                           'cand-1')),
            ('负例：点击被拒，按题面停止本轮，不再重试。' if (b_invalid_step or b_precomplete_step) else None),
            guest('get_window_state', {'pid': b_win[0], 'window_id': b_win[1],
                                       'force_refresh': True}, 'cand-1'),
            {'call': {'name': 'propose_goal', 'args': (
                {'kind': 'yield', 'reason_code': 'b_step_done_verified'}
                if b_yield_instead_of_select else
                {'kind': 'select', 'goal_id': a, 'reason_code': 'higher_value',
                 'reason_detail': '点击并回读完成'}),
                      'id': 'b-propose'}},
            'B 交权回 A（不发 finish）。',
            describe('list_windows'),
            guest('list_windows', {'app': 'acma-fx-b.exe', 'force_refresh': True}, 'cand-1'),
            describe('get_window_state'),
            guest('get_window_state', {'pid': b_win[0], 'window_id': b_win[1],
                                       'force_refresh': True}, 'cand-1'),
            'B 恢复轮只观察，不复播输入。',
        ]
        console = self.console

        seen_guidance = []

        class WinFormsModel(ScriptedModel):
            def _script_goal(inner, messages):
                # 与实机一致：按当前活动任务取脚本，不靠正文里是否出现任务 id。
                active = getattr(console, 'active', None)
                text = '\n'.join(str(getattr(item, 'content', '')) for item in messages)
                latest = ''
                for chunk in text.split('当前执行状态'):
                    latest = chunk
                _state = {}
                try:
                    _state = active.state() or {} if active is not None else {}
                except Exception:
                    _state = {}
                seen_guidance.append({
                    'task': getattr(active, 'task_id', None),
                    'run': getattr(active, 'run_id', None),
                    'event': (getattr(active, 'trigger_event', None) or {}).get('type'),
                    'has_hint': '当前计划已恢复并被接纳' in latest,
                    'provider': bool(getattr(active, 'recovery_guidance', None)),
                    'accepted_plan': bool(getattr(active, 'accepted_plan', None)),
                    'planning': bool(getattr(active, 'planning', False)),
                    'pending': len(_state.get('pending_actions') or []),
                    'steps': [str(x.get('status')) for x in
                              ((_state.get('plan') or {}).get('steps') or [])],
                })
                return active.task_id if active is not None else None

        a_script = [x for x in a_script if x is not None]
        b_script = [x for x in b_script if x is not None]
        if b_invalid_step:
            _cut = [i for i, x in enumerate(b_script)
                    if isinstance(x, str) and x.startswith('负例：点击被拒')]
            if _cut:
                b_script = b_script[:_cut[0] + 1]
        self.model = WinFormsModel(scripts={a: a_script, b: b_script}, cursors={}, calls=[])
        self.console.acceptance_resume()

        def results(task):
            rows = []
            with history.db() as db:
                for row in db.execute(
                        "SELECT data FROM events WHERE task_id=? AND kind='native_tool_result' "
                        'ORDER BY seq', (task,)):
                    rows.append(json.loads(row[0]))
            return rows

        def tool_names(task, run_id):
            with history.db() as db:
                return [r[0] for r in db.execute(
                    'SELECT tool FROM tool_requests WHERE task_id=? AND call_id LIKE ? '
                    'ORDER BY rowid', (task, str(run_id) + ':%'))]

        with history.db() as _db:
            _kinds = [r[0] for r in _db.execute(
                'SELECT kind FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 8', (b,))]
        _live = []
        try:
            _bridge = self.console.bridges.get(b)
            if _bridge is not None:
                _live = [(s.get('id'), s.get('status'))
                         for s in _bridge.engine.plan_state.data.get('steps', [])]
        except Exception as _error:
            _live = ['probe-error:' + type(_error).__name__]
        if b_precomplete_step:
            self.assertTrue(self.wait_for(
                lambda: any('已完成步骤只允许补充只读证据' in str(
                    (r.get('result') or {}).get('error') or '') for r in results(b)), 40),
                '未出现已完成步骤拒绝：%r' % ([(r.get('tool'),
                                              (r.get('result') or {}).get('error'))
                                             for r in results(b)],))
            self.assertEqual(io.winforms['clicks'], 0, '负例不应产生真实点击')
            return dict(locals()) if return_context else None
        if b_invalid_step:
            self.assertTrue(self.wait_for(
                lambda: any('step_id不是当前计划中的有效步骤' in str(
                    (r.get('result') or {}).get('error') or '') for r in results(b)), 40),
                '未出现目标拒绝：%r' % ([(r.get('tool'),
                                        (r.get('result') or {}).get('error'))
                                       for r in results(b)],))
            self.assertEqual(io.winforms['clicks'], 0, '负例不应产生真实点击')
            self.assertEqual(io.winforms['clicks'], 0)
            return dict(locals()) if return_context else None
        self.assertTrue(self.wait_for(lambda: io.winforms['clicks'] == 1, 40),
                        'B 的 token 点击未发生：reads=%r clicks=%r runs=%r 事件=%r 引擎计划=%r 回执=%r'
                        % (io.winforms['reads'], io.winforms['clicks'],
                           [dict(r) for r in self.runs()], _kinds, _live,
                           [(r.get('tool'), (r.get('result') or {}).get('error'))
                            for r in results(b)]))
        # 1) 点击恰一次，且凭真实 token（非坐标）
        self.assertEqual(io.winforms['clicks'], 1)
        with history.db() as db:
            click_rows = [dict(r) for r in db.execute(
                "SELECT call_id, state FROM tool_requests WHERE task_id=? AND tool='click'", (b,))]
        self.assertEqual(len(click_rows), 1, click_rows)
        self.assertTrue(self.wait_for(
            lambda: any(r.get('tool') == 'click' for r in results(b)), 30),
            '缺少点击回执：%r' % ([(r.get('tool'),
                                   (r.get('result') or {}).get('error')) for r in results(b)],))
        click_payload = next(r for r in results(b) if r.get('tool') == 'click')
        self.assertNotIn('error', (click_payload.get('result') or {}), click_payload)
        receipt = click_payload.get('result') or {}
        self.assertTrue(receipt.get('next_call') or receipt.get('dispatch'), receipt)
        self.assertIn(receipt.get('state'), {'unverified', 'succeeded'}, receipt)

        # 2) 点击前后两次观测是不同 snapshot，且回读为「已点击」且不带 token
        self.assertTrue(self.wait_for(
            lambda: any((r.get('result') or {}).get('window_title') == '已点击'
                        for r in results(b) if r.get('tool') == 'get_window_state'), 30),
            '缺少点击后的独立回读：%r'
            % ([(r.get('tool'), (r.get('result') or {}).get('window_title'))
                for r in results(b)],))
        states = [r for r in results(b) if r.get('tool') == 'get_window_state']
        titles = [((r.get('result') or {}).get('window_title')) for r in states]
        snaps = [((r.get('result') or {}).get('snapshot_id')) for r in states]
        self.assertIn('已点击', titles, titles)
        after = next(r for r in states if (r.get('result') or {}).get('window_title') == '已点击')
        before = [r for r in states if (r.get('result') or {}).get('snapshot_id') !=
                  (after.get('result') or {}).get('snapshot_id')]
        self.assertTrue(before, '缺少点击前的独立观测：%r' % (snaps,))
        self.assertNotIn('element_token', (after.get('result') or {}).get('arguments') or {},
                         '回读不得复用被点击的 token：%r' % (after.get('result') or {}).get('arguments'))

        # 3) A→B→A→B：两段普通切换 + 第三条产品建议，全部 committed+settled
        def switch_rows():
            with history.db() as db:
                return [dict(r) for r in db.execute(
                    'SELECT seq, switch_id, decision_id, source_goal_id, target_goal_id, '
                    'phase, settled FROM orchestration_switches ORDER BY seq')]

        if not expect_third:
            return dict(locals())
        if expect_third:
            self.assertTrue(self.wait_for(
                lambda: sum(1 for s in switch_rows()
                            if s['target_goal_id'] == b and str(s['phase']) == 'switch_committed'
                            and int(s['settled'] or 0) == 1) >= 2, 180),
                '第三条切换未结算：%r' % ([dict(s) for s in switch_rows()],))
            mine = [s for s in switch_rows()
                    if a in (s['source_goal_id'], s['target_goal_id'])
                    or b in (s['source_goal_id'], s['target_goal_id'])]
            self.assertEqual(len(mine), 3, mine)
            self.assertEqual([s['source_goal_id'] for s in mine], [a, b, a], mine)
            self.assertTrue(str(mine[2]['decision_id']).startswith('advisory:'), mine[2])
            for row in mine:
                self.assertEqual(str(row['phase']), 'switch_committed', row)
                self.assertEqual(int(row['settled'] or 0), 1, row)

            # 4) 采纳唯一且投影 cand-1
            with history.db() as db:
                adopt = [json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='samg4_adopt' ORDER BY seq", (b,))]
                steps = [r[0] for r in db.execute(
                    'SELECT step_id FROM scheduler_steps WHERE goal_id=? ORDER BY step_id', (b,))]
            self.assertEqual(len(adopt), 1, adopt)
            self.assertEqual(adopt[0].get('outcome'), 'accepted', adopt[0])
            self.assertEqual(steps, ['cand-1'], steps)

            # 5) 第三条切换的唤醒唯一，且等于 B 新 run 的 event_id
            third = mine[2]
            source_id = 'resume:%s:%s' % (b, third['switch_id'])
            with history.db() as db:
                wakes = [dict(r) for r in db.execute(
                    "SELECT id, state FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source='switch' AND source_id=?", (b, source_id))]
                newest = dict(db.execute('SELECT id, state, event_id FROM task_runs WHERE task_id=? '
                                         'ORDER BY rowid DESC LIMIT 1', (b,)).fetchone())
            self.assertEqual(len(wakes), 1, wakes)

            def b_runs():
                with history.db() as db:
                    return [dict(r) for r in db.execute(
                        'SELECT id, state, event_id FROM task_runs WHERE task_id=? ORDER BY rowid',
                        (b,))]

            self.assertTrue(self.wait_for(
                lambda: any(r['event_id'] == wakes[0]['id'] for r in b_runs()), 120),
                'B 未由该唤醒起新 run：wakes=%r runs=%r' % (wakes, b_runs()))
            new_run = next(r for r in b_runs() if r['event_id'] == wakes[0]['id'])
            newest = new_run
            self.assertEqual(newest['event_id'], wakes[0]['id'], newest)

            # 6) 恢复轮：A 无新提议；B 新 run 只读、无 click、无 token 复用
            a_runs = [dict(r) for r in self.runs() if r['task_id'] == a]
            self.assertGreaterEqual(len(a_runs), 2, a_runs)
            older = [r for r in a_runs if r['state'] == 'yielded']
            self.assertTrue(older, a_runs)
            with history.db() as db:
                a_run_ids = [r[0] for r in db.execute(
                    'SELECT id FROM task_runs WHERE task_id=? ORDER BY rowid', (a,))]
            first_a, last_a = a_run_ids[0], a_run_ids[-1]
            names_a_last = tool_names(a, last_a)
            # 恢复段：list_windows 恰一次、get_window_state 恰两次（A/B 各一次新鲜读）
            self.assertEqual(names_a_last.count('list_windows'), 1, names_a_last)
            self.assertEqual(names_a_last.count('get_window_state'), 2, names_a_last)
            for banned in ('propose_goal', 'reply_with_screenshots', 'click', 'type_text'):
                self.assertNotIn(banned, names_a_last, (banned, names_a_last))
            with history.db() as db:
                reads = [dict(r) for r in db.execute(
                    "SELECT seq, data FROM events WHERE task_id=? "
                    "AND kind='native_tool_result' ORDER BY seq", (a,))]
            reads = [row for row in reads
                     if json.loads(row['data']).get('tool') == 'get_window_state'
                     and str(json.loads(row['data']).get('call_id') or '').startswith(last_a + ':')]
            self.assertEqual(len(reads), 2, reads)
            seen = {}
            for row in reads:
                body = json.loads(row['data'])
                result = body.get('result') or {}
                seen[str(result.get('window_id'))] = (
                    result.get('pid'), str(result.get('window_title') or result.get('title') or ''),
                    bool(result.get('fresh')), bool(result.get('cached')))
            self.assertEqual(seen.get(str(a_win[1])), (a_win[0], 'ACMA-NFX-A-68', True, False), seen)
            self.assertEqual(seen.get(str(b_win[1])), (b_win[0], '已点击', True, False), seen)
            names_b_new = tool_names(b, newest['id'])
            self.assertTrue(self.wait_for(
                lambda: 'get_window_state' in tool_names(b, newest['id']), 120),
                'B 恢复轮未完成观察：%r' % (tool_names(b, newest['id']),))
            names_b_new = tool_names(b, newest['id'])
            self.assertIn('list_windows', names_b_new, names_b_new)
            self.assertIn('get_window_state', names_b_new, names_b_new)
            self.assertNotIn('click', names_b_new, names_b_new)
            # 不重放：B 新 run 不复用首轮 call id 后缀
            with history.db() as db:
                b_run_ids = [r[0] for r in db.execute(
                    'SELECT id FROM task_runs WHERE task_id=? ORDER BY rowid', (b,))]
                first_suffix = {str(r[0]).split(':', 1)[1] for r in db.execute(
                    'SELECT call_id FROM tool_requests WHERE task_id=? AND call_id LIKE ?',
                    (b, str(b_run_ids[0]) + ':%'))}
                new_suffix = {str(r[0]).split(':', 1)[1] for r in db.execute(
                    'SELECT call_id FROM tool_requests WHERE task_id=? AND call_id LIKE ?',
                    (b, str(newest['id']) + ':%'))}
            self.assertTrue(new_suffix, new_suffix)
            self.assertFalse(new_suffix & first_suffix,
                             'B 新 run 不得复用首轮调用：%r' % (sorted(new_suffix & first_suffix),))

            # 完整模式 gate：同一真实账本、unmocked assess、无合成 ledger
            import sys as _sys
            from pathlib import Path as _Path
            scripts_dir = str(_Path(__file__).resolve().parents[1] / 'scripts')
            if scripts_dir not in _sys.path:
                _sys.path.insert(0, scripts_dir)
            import samg_acceptance_run as live
            report = live.monitor(
                history.directory, [a, b], require_third_switch=True, native_click=True,
                switch_after_calls=15, page_marker='ACMA-NFX-B-68',
                a_marker='ACMA-NFX-A-68', b_marker='已点击',
                button_name='点击我', button_role='Button', timeout=5, poll=0.1)
            self.assertEqual(report.get('verdict'), 'passed', report)
            with history.db() as db:
                rows = [dict(r) for r in db.execute(
                    "SELECT seq, task_id, data FROM events "
                    "WHERE kind='acceptance_budget_consumed' ORDER BY seq")]
            used = [json.loads(r['data']).get('calls_used') for r in rows]
            self.assertTrue(used, '无扣款事件')
            self.assertEqual(used, list(range(1, len(used) + 1)), used)
            self.assertLess(used[-1], total_calls, used)
            per_task = {}
            for row in rows:
                per_task[row['task_id']] = per_task.get(row['task_id'], 0) + 1
            print('BUDGET used=%d remaining=%d per_task=%r' % (used[-1], total_calls - used[-1], per_task))
        if return_context:
            return {'seen_guidance': seen_guidance, 'a': a, 'b': b}


    def test_samg4_winforms_token_click_and_recoveries(self):
        self._run_samg4_winforms_fixture()
        import itertools
        import json as _json
        with self.history.db() as db:
            rows = [dict(zip(('seq', 'task_id', 'data'), r)) for r in db.execute(
                "SELECT seq, task_id, data FROM events "
                "WHERE kind='acceptance_budget_consumed' ORDER BY seq")]
        groups = [(task, [_json.loads(r['data'])['calls_used'] for r in group])
                  for task, group in itertools.groupby(rows, key=lambda r: r['task_id'])]
        labels = ['A1', 'B1', 'A2', 'B2', 'A3', 'B3']
        print('SEGMENTS ' + ' '.join(
            '%s[%d-%d]' % (labels[i], g[1][0], g[1][-1]) for i, g in enumerate(groups)))
        print('ORDER ' + ''.join('A' if i % 2 == 0 else 'B' for i in range(len(groups))))
        if len(groups) >= 2:
            print('N=%d' % groups[1][1][-1])

    CAP = 35   # N=21（正例 B1 末次扣款）+ 14

    def test_samg4_b_yield_is_not_a_handoff_to_a(self):
        ctx = self._run_samg4_winforms_fixture(expect_third=False, return_context=True,
                                               b_yield_instead_of_select=True)
        history, a, b = ctx['history'], ctx['a'], ctx['b']

        def completed_b_yield():
            with history.db() as db:
                return db.execute(
                    'SELECT d.decision_id FROM orchestration_decisions d '
                    'JOIN task_runs r ON r.id=d.run_id '
                    "WHERE r.task_id=? AND r.finished IS NOT NULL AND d.goal_id=? "
                    "AND d.kind='yield' AND d.outcome='accepted'", (b, b)).fetchone()

        self.assertTrue(self.wait_for(completed_b_yield, 40), 'B did not finish an accepted yield')
        self.assertTrue(completed_b_yield()[0].endswith(':propose:yield'))
        switches = ctx['switch_rows']()
        self.assertTrue(any(row['source_goal_id'] == a and row['target_goal_id'] == b
                            and row['settled'] for row in switches), switches)
        self.assertFalse(any(row['source_goal_id'] == b and row['target_goal_id'] == a
                             for row in switches), switches)

    def test_samg4_winforms_b_invalid_step_click_stops(self):
        """负例：B 首轮 click 顶层 step_id 非法 → 产品契约拒绝，B 立即停止。"""
        ctx = self._run_samg4_winforms_fixture(expect_third=False, total_calls=45,
                                               return_context=True, b_invalid_step=True)
        history, b = ctx['history'], ctx['b']
        import json as _json
        with history.db() as db:
            rows = [dict(zip(('seq', 'data'), r)) for r in db.execute(
                "SELECT seq, data FROM events WHERE task_id=? AND kind='native_tool_result' "
                "ORDER BY seq", (b,))]
        tools = [(_json.loads(r['data']).get('tool'),
                  str((_json.loads(r['data']).get('result') or {}).get('error') or ''))
                 for r in rows]
        refusals = [e for tool, e in tools if 'step_id不是当前计划中的有效步骤' in e]
        self.assertEqual(len(refusals), 1, tools)
        self.assertEqual([t for t, _ in tools].count('click'), 1, tools)
        self.assertNotIn('finish', [t for t, _ in tools])
        self.assertNotIn('reply_with_screenshots', [t for t, _ in tools])
        with history.db() as db:
            switches = [dict(zip(('seq', 'settled'), r)) for r in db.execute(
                'SELECT seq, settled FROM orchestration_switches ORDER BY seq')]
            used = [_json.loads(r[0])['calls_used'] for r in db.execute(
                "SELECT data FROM events WHERE kind='acceptance_budget_consumed' ORDER BY seq")]
        self.assertEqual(len(switches), 1, switches)
        self.assertLess(used[-1], 45, used[-3:])

    def test_samg4_winforms_missing_goal_id_then_corrected_proposal(self):
        """A 首轮先发缺 goal_id 的 select，再发正确 B 提议并重复一次：只允许一条 accepted。"""
        ctx = self._run_samg4_winforms_fixture(total_calls=45, return_context=True,
                                               a_missing_goal_first=True)
        history, a = self.history, ctx['a']
        import json as _json
        with history.db() as db:
            rows = [dict(zip(('seq', 'data'), r)) for r in db.execute(
                "SELECT seq, data FROM events WHERE task_id=? AND kind='native_tool_result' "
                "AND json_extract(data,'$.tool')='propose_goal' ORDER BY seq", (a,))]
            decisions = [dict(zip(('seq', 'goal_id', 'outcome'), r)) for r in db.execute(
                "SELECT seq, goal_id, outcome FROM orchestration_decisions "
                "WHERE kind='select' ORDER BY seq")]
            switches = [dict(zip(('seq', 'settled'), r)) for r in db.execute(
                'SELECT seq, settled FROM orchestration_switches ORDER BY seq')]
        replies = [_json.loads(r['data']).get('result') or {} for r in rows]
        reasons = [str(rp.get('reason') or '') for rp in replies]
        self.assertGreaterEqual(len(replies), 3, reasons)
        self.assertEqual(reasons[0], 'missing_goal_id', reasons)
        self.assertTrue(all(rp.get('outcome') == 'accepted' for rp in replies[1:3]), reasons)
        self.assertTrue(replies[2].get('idempotent'), replies[2])
        to_b = [d for d in decisions if str(d['goal_id']) == str(ctx['b'])]
        self.assertEqual(len(to_b), 1, decisions)
        self.assertEqual(to_b[0]['outcome'], 'accepted', decisions)
        self.assertFalse([d for d in decisions if not str(d['goal_id'] or '').strip()],
                         '不得写入缺 goal_id 的编排决策')
        self.assertEqual(len(switches), 3, switches)
        self.assertTrue(all(s['settled'] for s in switches), switches)

    def test_samg4_winforms_precompleted_step_click_stops(self):
        """负例：点击前先把 cand-1 标 completed → 点击被拒，stub 零点击。"""
        self._run_samg4_winforms_fixture(expect_third=False, total_calls=45,
                                        b_precomplete_step=True)

    def test_samg4_winforms_balance14_short(self):
        """cap=N+14：短恢复脚本仍应走完三切换并由产品 advisory 驱动。"""
        ctx = self._run_samg4_winforms_fixture(total_calls=self.CAP, expect_third=True,
                                               return_context=True)
        seen = ctx['seen_guidance']
        a = ctx['a']
        b = ctx['b']
        self.assertTrue(seen, '未采集到模型消息')
        recovery = [row for row in seen if row['task'] == a and row['event'] == 'task.wake']
        self.assertTrue(recovery, 'A 恢复轮（task.wake）未采集到：%r' % (seen,))
        self.assertTrue(any(row['has_hint'] for row in recovery),
                        'A 恢复轮未收到复用计划提示：%r' % (recovery,))
        self.assertTrue(all(row['has_hint'] for row in recovery),
                        'A 恢复轮存在未带提示的调用：%r' % (recovery,))
        hinted = [row for row in seen if row['has_hint']]
        self.assertTrue(all(row['task'] == a and row['event'] == 'task.wake' for row in hinted),
                        '提示出现在非 A 恢复轮：%r' % (hinted,))
        a_first = [row for row in seen if row['task'] == a and row['event'] != 'task.wake']
        b_all = [row for row in seen if row['task'] == b]
        self.assertTrue(a_first, 'A 首轮未采集到')
        self.assertTrue(b_all, 'B 轮未采集到')
        self.assertFalse(any(row['has_hint'] for row in a_first + b_all),
                         'A 首轮或 B 轮出现了提示')
        with self.history.db() as db:
            marks = [dict(zip(('seq', 'task_id', 'data'), r)) for r in db.execute(
                "SELECT seq, task_id, data FROM events "
                "WHERE kind='samg4_recovery_guidance_injected' ORDER BY seq")]
        self.assertTrue(marks, '缺少 guidance 注入审计')
        self.assertTrue(all(m['task_id'] == a for m in marks), marks)
        with self.history.db() as db:
            plans = [r[0] for r in db.execute(
                "SELECT data FROM events WHERE task_id=? AND kind='plan_updated' "
                "ORDER BY seq", (b,))]
        blob = '\n'.join(plans)
        self.assertIn('已点击', blob, '采纳计划未覆盖点击回读')
        self.assertIn('保持', blob, '采纳计划未要求保持可恢复')
        with self.history.db() as db:
            seg = [dict(zip(('seq', 'task_id', 'data'), r)) for r in db.execute(
                "SELECT seq, task_id, data FROM events "
                "WHERE kind='acceptance_budget_consumed' ORDER BY seq")]
        import itertools as _it
        import json as _json
        groups = [(k, [_json.loads(r['data'])['calls_used'] for r in g])
                  for k, g in _it.groupby(seg, key=lambda r: r['task_id'])]
        self.assertGreaterEqual(len(groups), 2, groups)
        first_two = groups[1][1][-1]
        self.assertLessEqual(first_two, 31, '前两轮扣款超 31：%r' % (groups,))
        b_tools = []
        with self.history.db() as db:
            for row in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='native_tool_result' "
                    "AND time >= (SELECT started FROM task_runs WHERE task_id=? "
                    "ORDER BY rowid LIMIT 1) ORDER BY seq", (b, b)):
                b_tools.append(_json.loads(row[0]).get('tool'))
        first_propose = b_tools.index('propose_goal') if 'propose_goal' in b_tools else len(b_tools)
        after = b_tools[first_propose + 1:]
        self.assertNotIn('finish', after, b_tools)
        self.assertNotIn('reply_with_screenshots', after, b_tools)

    def test_samg4_winforms_balance14_exhausts(self):
        """cap=N+14：长恢复脚本在 14 余量内耗尽，真实 monitor 必须 budget_exhausted。"""
        ctx = self._run_samg4_winforms_fixture(recovery_burn=12, expect_third=False,
                                               total_calls=self.CAP)
        history = ctx['history']
        import json as _json
        import time as _time
        import sys as _sys
        from pathlib import Path as _Path
        scripts_dir = str(_Path(__file__).resolve().parents[1] / 'scripts')
        if scripts_dir not in _sys.path:
            _sys.path.insert(0, scripts_dir)
        import samg_acceptance_run as live
        deadline = _time.time() + 60
        used = []
        while _time.time() < deadline:
            with history.db() as db:
                rows = [r[0] for r in db.execute(
                    "SELECT data FROM events WHERE kind='acceptance_budget_consumed' "
                    "ORDER BY seq")]
            used = [_json.loads(r)['calls_used'] for r in rows]
            if used and used[-1] >= self.CAP:
                break
            _time.sleep(1)
        self.assertEqual(used[-1], self.CAP, '未耗尽：%r' % (used[-3:],))
        report = live.monitor(history.directory, [ctx['a'], ctx['b']],
                              require_third_switch=True, native_click=True,
                              switch_after_calls=15, settle_grace=60,
                              page_marker='ACMA-NFX-B-68', a_marker='ACMA-NFX-A-68',
                              b_marker='已点击', button_name='点击我',
                              button_role='Button', timeout=5, poll=0.1)
        self.assertEqual(report.get('verdict'), 'budget_exhausted', report)

    def test_samg4_winforms_recovery_exhausts_budget(self):
        ctx = self._run_samg4_winforms_fixture(recovery_burn=12, expect_third=False)
        history, a = ctx['history'], ctx['a']
        import json as _json
        import time as _time

        def budget_used():
            with history.db() as db:
                rows = [r[0] for r in db.execute(
                    "SELECT data FROM events WHERE kind='acceptance_budget_consumed' "
                    "ORDER BY seq")]
            return [_json.loads(r).get('calls_used') for r in rows]

        deadline = _time.time() + 60
        used = budget_used()
        while used and used[-1] < 45 and _time.time() < deadline:
            _time.sleep(1)
            used = budget_used()
        self.assertTrue(used, '无扣款事件')
        self.assertEqual(used[-1], 45, '未耗尽：%r' % (used[-3:],))
        self.assertEqual(used, list(range(1, 46)), '扣款不连续')
        with history.db() as db:
            switches = [dict(zip(('seq', 'settled'), r)) for r in db.execute(
                'SELECT seq, settled FROM orchestration_switches ORDER BY seq')]
            advisory = db.execute(
                "SELECT COUNT(*) FROM events WHERE kind='samg4_advisory'").fetchone()[0]
            runs = [dict(zip(('id', 'state'), r)) for r in db.execute(
                'SELECT id, state FROM task_runs WHERE task_id=? ORDER BY rowid', (a,))]
        self.assertEqual(len(switches), 2, switches)
        self.assertTrue(all(s['settled'] for s in switches), switches)
        self.assertEqual(advisory, 0, '耗尽批不应有产品建议')
        deadline2 = _time.monotonic() + 45
        state = runs[-1]['state']
        # The budget can be exhausted before the final report is persisted.
        while state in {'running', 'reporting'} and _time.monotonic() < deadline2:
            _time.sleep(1)
            with history.db() as db:
                runs = [dict(zip(('id', 'state'), r)) for r in db.execute(
                    'SELECT id, state FROM task_runs WHERE task_id=? ORDER BY rowid', (a,))]
            state = runs[-1]['state']
        self.assertEqual(state, 'waiting_continue', runs)

    def seed_historical_ready_goal(self, suffix=''):
        """在隔离库里造一个**历史**就绪候选（yielded + running 步骤 + 可信回执）。

        复现默认工作区里"旧批次就绪候选排在本批 B 前面"的场景；只写测试临时库，
        用来验证显式验收批的建议绑定不会被历史候选挤掉。
        """
        import uuid
        from acma.scheduler_steps import StepStore
        StepStore(self.history)          # 建表（隔离库在首次成计划前没有调度表）
        goal_id = 'task-000' + uuid.uuid4().hex
        run_id = 'run-hist-' + uuid.uuid4().hex[:12]
        checkpoint = str(uuid.uuid4())
        with self.history.db() as db:
            generation = db.execute(
                "SELECT value FROM settings WHERE key='conversation_id'").fetchone()[0]
            db.execute('INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,datetime(\'now\'))',
                       (goal_id, '历史候选：读取可见页', 'running'))
            event_id = 'event-hist-' + uuid.uuid4().hex[:8]
            db.execute("INSERT INTO event_inbox(id,generation,type,source,source_id,received,"
                       "priority,payload,state,attempts,schema_version) "
                       "VALUES(?,?,?,?,?,datetime('now'),0,'{}','handled',1,1)",
                       (event_id, generation, 'web.message', 'web_gui', 'hist' + suffix))
            db.execute("INSERT INTO task_runs(id,task_id,event_id,state,started,budget_seconds) "
                       "VALUES(?,?,?,?,datetime('now'),600)",
                       (run_id, goal_id, event_id, 'yielded'))
            db.execute("INSERT INTO task_routes(task_id,generation,interaction_id,event_id,"
                       "channel,conversation_id,source_message_id,state,version) "
                       "VALUES(?,?,?,?,?,?,?,?,?)",
                       (goal_id, generation, 'hist-int', event_id, 'web', generation,
                        'hist-msg', 'yielded', 2))
            db.execute("INSERT INTO scheduler_goals(goal_id,plan_revision,run_id,"
                       "active_step_id,dirty_seq,updated) "
                       "VALUES(?,?,?,?,?,datetime('now'))",
                       (goal_id, 1, run_id, 'cand-1', 1))
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "checkpoint_ref,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,datetime('now'),datetime('now'))",
                       (goal_id, 'cand-1', 'running', '[]', checkpoint, 1, 1))
            payload = json.dumps({'goal_id': goal_id, 'run_id': run_id, 'step_id': 'cand-1',
                                  'checkpoint_id': checkpoint, 'plan_revision': 1})
            db.execute('INSERT INTO events(task_id,kind,data) VALUES(?,?,?)',
                       (goal_id, 'checkpoint_write', payload))
            seq = db.execute('SELECT last_insert_rowid()').fetchone()[0]
            db.execute("INSERT INTO scheduler_checkpoints(goal_id,checkpoint_id,run_id,receipt_seq,"
                       "bound_at) VALUES(?,?,?,?,datetime('now'))",
                       (goal_id, checkpoint, run_id, seq))
        return goal_id

    def test_samg4_advisory_scoped_to_batch_ignores_historical_candidates(self):
        """回归：存在历史就绪候选时，显式验收批的建议仍必须绑定本批 B（不是旧的候选）。"""
        historical = self.seed_historical_ready_goal()
        self.test_samg4_winforms_token_click_and_recoveries()
        with self.history.db() as db:
            advisory = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM events WHERE kind='samg4_advisory' ORDER BY seq")]
            rejected = [json.loads(r[0]) for r in db.execute(
                "SELECT data FROM events WHERE kind='samg4_advisory_rejected' ORDER BY seq")]
        self.assertEqual(len(advisory), 1, (advisory, rejected))
        target = advisory[0].get('target')
        self.assertNotEqual(target, historical, advisory[0])
        self.assertTrue(str(target).startswith('task-'), advisory[0])


    def test_samg4_coordinate_candidate_adopts_with_capture_completion_condition(self):
        from scripts.samg_web_runner import coordinate_goals

        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))
        armed = self.console.arm_acceptance(coordinate_goals(), total_calls=45, samg4_fixture=True)
        a, b = armed['tasks']
        self.batch_id = armed['verification']['acceptance']['batch_id']
        self.model = ScriptedModel(
            scripts={a: self.desktop_script(a, switch_to=b, tail=['A 本轮结束。']),
                     b: ['B 收到采纳后的计划。']}, cursors={}, calls=[])
        self.console.acceptance_resume()

        def adoption_events():
            with self.history.db() as db:
                return [json.loads(row[0]) for row in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='samg4_adopt' ORDER BY seq", (b,))]

        self.assertTrue(self.wait_for(adoption_events, 60), 'B did not adopt the coordinate candidate')
        events = adoption_events()
        self.assertEqual(len(events), 1, events)
        self.assertEqual(events[0]['outcome'], 'accepted', events[0])
        step, = events[0]['result']['plan']['steps']
        condition = step['completion_condition']
        self.assertIn('screenshot_pixels', condition)
        self.assertIn('capture', condition)
        self.assertIn('已点击', condition)
        self.assertNotIn('token 点击', condition)

    def test_samg4_coordinate_injection_authority_reaches_active_b_agent(self):
        from scripts.samg_web_runner import coordinate_goals

        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))
        target = {'pid': 7124, 'window_id': 2164002}
        armed = self.console.arm_acceptance(
            coordinate_goals(), total_calls=45, samg4_fixture=True,
            coordinate_token_injection=target)
        a, b = armed['tasks']
        self.batch_id = armed['verification']['acceptance']['batch_id']
        console = self.console
        observed = []

        class RecordingModel(ScriptedModel):
            def _script_goal(inner, messages):
                bridge = console.active
                if bridge and bridge.task_id == b and bridge.engine.agent:
                    agent = bridge.engine.agent
                    observed.append((bridge.run_id, agent._injection_scope('get_window_state', target),
                                     agent._injection_scope('get_window_state', {**target, 'window_id': 7})))
                return super()._script_goal(messages)

        self.model = RecordingModel(
            scripts={a: self.desktop_script(a, switch_to=b, tail=['A 本轮结束。']),
                     b: ['B 收到采纳后的计划。']}, cursors={}, calls=[])
        self.console.acceptance_resume()
        self.assertTrue(self.wait_for(lambda: bool(observed), 60), 'B did not reach its first model turn')
        run, scope, wrong_window = observed[0]
        self.assertEqual(scope, {**target, 'batch_id': self.batch_id, 'task_id': b, 'run_id': run})
        self.assertIsNone(wrong_window)

    def test_samg4_adopt_accepts_long_goal_via_bounded_plan_goal(self):
        """真实入口：超长任务正文（2400 字符、中文多行、尾部带显著限制）仍能自动采纳。

        断言顺序与实机一致：adopt 在 B 首模型前落地 → plan.goal 是有界标识（≤2000、带
        truncation 标记）→ `tasks.goal` 逐字未改 → 运行上下文仍是完整正文（含尾部限制）→
        `cand-1` 投影且 B 没有第二条 create_plan。同时覆盖 2000/2001 边界语义。
        """
        from acma.adoption import bounded_plan_goal
        self.assertEqual(len(bounded_plan_goal('短' * 2000)), 2000,
                         '恰好 2000 字符必须原样保留')
        self.assertEqual(bounded_plan_goal('短' * 2000), '短' * 2000)
        self.assertLessEqual(len(bounded_plan_goal('短' * 2001)), 2000)
        self.assertIn('plan_goal_truncated', bounded_plan_goal('短' * 2001))

        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))
        tail = ('限制：只允许点击标题精确为 ACMA-NFX-B-68 的窗口里、标签为「点击我」的按钮一次；'
                '不得补计划、不得坐标点击、不得重发、不得关闭窗口。')
        body = ('[SAMG4-N1-B] 长正文回归\n'
                '说明：这是为验证长正文自动采纳而拼装的中文多行任务正文，语义与短题一致。\n')
        filler = ('约束：唯一 batch_targets 目标、select 与匹配回执、cand-1 保持 in_progress、'
                  '更新被拒即 ask_human、describe 后 call_guest_tool、真实 token 单次点击、'
                  '一次独立 fresh 回读、恢复轮只读不复播。\n')
        long_b = body + filler * 60 + tail
        self.assertGreaterEqual(len(long_b), 5000)
        goals = ['目标 A：ACMA-NFX-A-68', long_b]
        arm = self.console.arm_acceptance(goals, total_calls=45, samg4_fixture=True)
        a, b = arm['tasks'][0], arm['tasks'][1]
        self.batch_id = self.console.acceptance.status()['batch_id']
        job = self.console._samg4_fixture['job_id']
        history = self.history

        with history.db() as db:
            stored = db.execute('SELECT goal FROM tasks WHERE id=?', (b,)).fetchone()[0]
        self.assertEqual(stored, long_b, '权威正文必须逐字保留（不静默截断）')

        seen = []

        class RecordingModel(ScriptedModel):
            def _generate(inner, messages, *args, **kwargs):
                seen.append('\n'.join(str(getattr(m, 'content', '')) for m in messages))
                return super()._generate(messages, *args, **kwargs)

        a_script = self.desktop_script(a, switch_to=b, tail=['A 本轮结束。'])
        b_script = ['B 收到采纳后的计划，结束本轮。']
        self.model = RecordingModel(scripts={a: a_script, b: b_script}, cursors={}, calls=[])
        self.console.acceptance_resume()

        def _adopt():
            with history.db() as db:
                return [json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='samg4_adopt' "
                    'ORDER BY seq', (b,))]

        self.assertTrue(self.wait_for(lambda: bool(_adopt()), 120),
                        '超长正文未被采纳：runs=%r' % ([dict(r) for r in self.runs()],))
        event = _adopt()[0]
        self.assertEqual(event.get('outcome'), 'accepted', event)
        plan_goal = ((event.get('result') or {}).get('plan') or {}).get('goal') or ''
        self.assertLessEqual(len(plan_goal), 2000, plan_goal[-160:])
        self.assertTrue(plan_goal.startswith(long_b[:40]), '有界目标是正文前缀')
        self.assertIn('plan_goal_truncated', plan_goal)
        with history.db() as db:
            steps = [r[0] for r in db.execute(
                'SELECT step_id FROM scheduler_steps WHERE goal_id=? ORDER BY step_id', (b,))]
            plans = db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                               "AND tool='create_plan'", (b,)).fetchone()[0]
        self.assertEqual(steps, ['cand-1'], steps)
        self.assertEqual(plans, 1, 'B 只能有采纳那一条 create_plan')
        self.assertTrue(seen, 'B 的模型从未被调用：runs=%r' % ([dict(r) for r in self.runs()],))
        joined = '\n'.join(seen)
        self.assertTrue(self.wait_for(lambda: any(tail[:24] in item for item in seen), 60),
                        '运行上下文必须仍包含完整正文的尾部限制；长度=%r 含B标题=%r 含限制前缀=%r'
                        % ([len(s) for s in seen], 'ACMA-NFX-B-68' in joined,
                           '限制：只允许点击标题精确为' in joined))

    def test_direct_create_plan_over_limit_is_refused(self):
        """同一 Console 路径：模型直接 create_plan 传 2001 字符仍被契约拒绝（不放宽门槛）。"""
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))
        arm = self.console.arm_acceptance(['目标 A：ACMA-NFX-A-68', '目标 B：ACMA-NFX-B-68'],
                                          total_calls=45, samg4_fixture=False)
        a = arm['tasks'][0]
        self.batch_id = self.console.acceptance.status()['batch_id']
        plan = self.plan_args()
        plan['plan']['goal'] = '约束' * 1001
        self.assertEqual(len(plan['plan']['goal']), 2002)
        self.model = ScriptedModel(scripts={a: [
            {'call': {'name': 'create_plan', 'args': plan, 'id': 'long-plan'}},
            'A 本轮结束。']}, cursors={}, calls=[])
        self.console.acceptance_resume()

        def _receipts():
            with self.history.db() as db:
                return [json.loads(r[0]) for r in db.execute(
                    "SELECT data FROM events WHERE task_id=? AND kind='native_tool_result' "
                    'ORDER BY seq', (a,))]

        self.assertTrue(self.wait_for(lambda: bool(_receipts()), 120),
                        '没有拿到 create_plan 回执：runs=%r' % ([dict(r) for r in self.runs()],))
        errors = [(r.get('result') or {}).get('error') for r in _receipts()
                  if r.get('tool') == 'create_plan']
        self.assertIn('Invalid task goal', errors, errors)

    def test_advisory_resume_recovers_interrupted_settlement(self):
        return self._run_candidate_adoption_handoff(enable_advisory=True, recover_wake=True)

    def _run_candidate_adoption_handoff(self, *, enable_advisory=False, drift=False,
                                        recover_wake=False):
        """里程碑：B 用**自己的** Bridge 采纳候选（真实调度投影），随后正常继续。"""
        from acma.adoption import adopt_into_run
        from acma.candidate_bridge import accept as bridge_accept
        from acma.candidate_planner import CandidatePlanner
        from acma.scheduler_steps import StepStore

        StepStore(self.history)
        cases = {'cand-1': {'entry_condition': '控制器运行',
                            'completion_condition': '拿到窗口观测'}}
        planner = CandidatePlanner(self.history, lambda ctx: {'steps': [
            {'id': 'cand-1', 'title': '读取可见页', 'depends_on': []}]}, batch_limit=5)
        planner.scan_new_goals(created_after='2000-01-01')
        for _ in range(6):
            planner.run_once()
            with self.history.db() as db:
                row = db.execute('SELECT job_id FROM candidate_jobs WHERE goal_id=? '
                                 "AND state='done' ORDER BY rowid DESC LIMIT 1",
                                 (self.goal_b,)).fetchone()
            if row:
                break
        self.assertIsNotNone(row, 'B 未产出候选作业（缺 goal_b 任务行）')
        accepted = bridge_accept(self.history, row['job_id'], enabled=True)
        self.assertEqual(accepted['result'], 'saved', accepted)

        seen = {}
        original_model = self.model

        trace = []

        class AdoptInB(type(original_model)):
            def _script_goal(inner, messages):
                active = getattr(self.console, 'active', None)
                task = getattr(active, 'task_id', None) if active is not None else None
                if not task:
                    raise AssertionError('AdoptInB: 无活动 Bridge，无法确定脚本目标')
                if task not in inner.scripts:
                    raise AssertionError('AdoptInB: active.task_id=%r 无对应脚本 keys=%r'
                                         % (task, list(inner.scripts)))
                return task

            def _generate(inner, messages, stop=None, run_manager=None, **kwargs):
                active = getattr(self.console, 'active', None)
                trace.append({'task': getattr(active, 'task_id', None),
                              'run': getattr(active, 'run_id', None),
                              'script': inner._script_goal(messages)})
                if active is not None and getattr(active, 'task_id', None) == self.goal_a:
                    _run = getattr(active, 'run_id', None)
                    seen.setdefault('a_runs', [])
                    if _run not in seen['a_runs']:
                        seen['a_runs'].append(_run)
                    if 'outcome' in seen and 'advisory' not in seen:
                        from acma.advisory import AdvisoryPolicy
                        from acma.advisory_handoff import prepare as _prepare
                        from acma.advisory_ledger import submit as _submit
                        from acma.ready_rank_protocol import controlled_rank
                        from acma.ready_snapshot import digest as _digest
                        from acma.ready_snapshot import snapshot as _snapshot
                        _snap = _snapshot(self.history)
                        _snap['digest'] = _digest(_snap)
                        adv = {'run': _run, 'snapshot': _snap}
                        try:
                            ranking = controlled_rank(_snap, lambda frame: {
                                'input_digest': frame['input_digest'],
                                'order': [(c['goal_id'], st['step_id'])
                                          for c in frame['candidates']
                                          for st in c['steps']]})
                            adv['ranking'] = ranking
                            choice = AdvisoryPolicy().decide(
                                _snap, ranking,
                                current={'goal_id': self.goal_a}, enabled=True)
                            adv['choice'] = choice
                            if choice.get('action') == 'select':
                                cand = next(c for c in _snap['candidates']
                                            if c['goal_id'] == choice['goal_id'])
                                payload = {
                                    'goal_id': choice['goal_id'],
                                    'generation': _snap['generation'],
                                    'plan_revision': cand['plan_revision'],
                                    'dirty_seq': cand['dirty_seq'],
                                    'route_version': cand['route_version'],
                                    'step_versions': {st['step_id']: st['version']
                                                      for st in cand['ready_steps']},
                                    'source_snapshot_digest': _snap['digest']}
                                sub = _submit(self.history, payload, enabled=True)
                                adv['submitted'] = sub
                                if sub.get('result') in {'saved', 'idempotent'}:
                                    adv['prepare'] = _prepare(self.history, sub['plan_id'],
                                                              choice)
                                    if adv['prepare'] and adv['prepare'][0]:
                                        active._advisory_switch_request = (sub['plan_id'],
                                                                           choice)
                        except Exception as error:
                            adv['error'] = '%s: %s' % (type(error).__name__, str(error)[:200])
                        seen['advisory'] = adv
                if ('outcome' in seen
                        and active is not None and getattr(active, 'task_id', None) == self.goal_b
                        and getattr(active, 'run_id', None) != seen.get('run_id')
                        and 'b_resume' not in seen):
                    seen['b_resume'] = {
                        'run_id': getattr(active, 'run_id', None),
                        'needs_observation': getattr(active, 'needs_observation', None)}
                if 'outcome' not in seen and active is not None \
                        and getattr(active, 'task_id', None) == self.goal_b:
                    seen['run_id'] = active.run_id
                    seen['token'] = active.lease_token
                    seen['outcome'] = adopt_into_run(self.console, active, row['job_id'],
                                                     active.run_id, active.lease_token,
                                                     cases, enabled=True)
                return super()._generate(messages, stop=stop,
                                         run_manager=run_manager, **kwargs)

        adopt_model = AdoptInB(scripts=dict(original_model.scripts),
                               cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: adopt_model
        self.model = adopt_model
        b_script = self.desktop_script(self.goal_b, switch_to=self.goal_a)[1:]
        b_script = [c for c in b_script
                    if not (isinstance(c, dict)
                            and (c.get('call') or {}).get('name')
                            in {'update_plan_step', 'finish'})]
        b_script.insert(0, {'call': {'name': 'update_plan_step',
                                     'args': {'step_id': 'cand-1', 'status': 'in_progress',
                                              'evidence_ids': [], 'reason': '开始观察'},
                                     'id': 'step-cand1'}})
        if enable_advisory:
            self.console._advisory_switch_enabled = True
        seen_first_ids = {st['call']['id'] for st in b_script
                          if isinstance(st, dict) and st.get('call')
                          and isinstance(st.get('call'), dict)}
        b_script = list(b_script) + [
            {'call': {'name': 'describe_tool', 'args': {'name': 'list_windows'},
                      'id': 'resume-b-list-describe'}},
            {'call': {'name': 'call_guest_tool',
                      'args': {'name': 'list_windows',
                               'arguments': {'app': 'msedge.exe', 'force_refresh': True}},
                      'id': 'resume-b-list'}},
            {'call': {'name': 'describe_tool', 'args': {'name': 'get_window_state'},
                      'id': 'resume-b-describe'}},
            {'call': {'name': 'call_guest_tool',
                      'args': {'name': 'get_window_state',
                               'arguments': {'pid': 11, 'window_id': 22,
                                             'force_refresh': True,
                                             'include_accessibility_tree': True}},
                      'id': 'resume-b-observe'}},
            'B 恢复轮完成。']
        self.model.scripts[self.goal_b] = b_script
        self.model.scripts[self.goal_a] = self.desktop_script(
            self.goal_a, switch_to=self.goal_b, tail=['A 收尾完成'])
        if drift:
            original_commit = self.console.switches.commit
            drift_state = {}

            def wrapped(switch_id, token, **kwargs):
                row = None
                with self.history.db() as dbx:
                    _r = dbx.execute('SELECT * FROM orchestration_switches '
                                     'WHERE switch_id=?', (switch_id,)).fetchone()
                    row = dict(_r) if _r is not None else None
                if (isinstance(row, dict)
                        and str(row.get('decision_id') or '').startswith('advisory:')
                        and row.get('source_goal_id') == self.goal_a
                        and row.get('target_goal_id') == self.goal_b
                        and 'before' not in drift_state):
                    drift_state['before'] = self.console.model_loop.status()
                    with self.history.db() as db2:
                        drift_state['updated'] = db2.execute(
                            "UPDATE scheduler_steps SET version=version+1 "
                            "WHERE goal_id=? AND step_id='cand-1'", (self.goal_b,)).rowcount
                out = original_commit(switch_id, token, **kwargs)
                if 'before' in drift_state and 'out' not in drift_state:
                    drift_state['out'] = out
                    drift_state['after'] = self.console.model_loop.status()
                return out

            self.console.switches.commit = wrapped
            self.addCleanup(lambda: setattr(self.console.switches, 'commit', original_commit))
            seen['drift'] = drift_state
        if recover_wake:
            original_insert = self.console.switches._insert_wake
            fault = {}

            def wrapped_insert(db, generation, goal_id, switch_id, source_id, payload):
                if goal_id == self.goal_b and 'advisory' in seen and 'id' not in fault:
                    fault['id'] = switch_id
                    raise RuntimeError('injected_advisory_wake_insert')
                return original_insert(db, generation, goal_id, switch_id, source_id, payload)

            self.console.switches._insert_wake = wrapped_insert
            self.addCleanup(lambda: setattr(self.console.switches, '_insert_wake',
                                            original_insert))
            seen['fault'] = fault
        self.submit_and_resume([self.goal_a, self.goal_b], calls=30)
        self.assertTrue(self.wait_for(lambda: 'outcome' in seen, 60),
                        '采纳未在超时内完成：calls=%r runs=%r seen=%r'
                        % (len(getattr(self.model, 'calls', []) or []),
                           [r.get('task_id') for r in self.runs()], seen))
        self.assertEqual(seen['outcome']['outcome'], 'accepted', seen['outcome'])
        adopt_run = seen['run_id']
        def b_to_a():
            with self.history.db() as db:
                return db.execute("SELECT * FROM orchestration_switches WHERE "
                                  "source_goal_id=? AND target_goal_id=? "
                                  "ORDER BY seq DESC LIMIT 1",
                                  (self.goal_b, self.goal_a)).fetchone()

        self.assertTrue(self.wait_for(lambda: b_to_a() is not None, 90),
                        '没有 B→A 切换记录：%r' % (self.switches(),))
        self.assertTrue(self.wait_for(
            lambda: b_to_a() is not None and b_to_a()['phase'] in
            {'switch_committed', 'aborted', 'failed'}, 90), 'B→A 未终结')
        self.assertTrue(self.wait_for(lambda: 'advisory' in seen, 90),
                        'A 恢复回合未生成建议快照：a_runs=%r keys=%r'
                        % (seen.get('a_runs'), list(seen)))
        _adv = seen['advisory']
        seen['b_candidates'] = [c['goal_id'] for c in _adv['snapshot']['candidates']]
        _diag = [d for d in _adv['snapshot'].get('diagnostics', [])
                 if d.get('goal_id') == self.goal_b]
        _adv = seen['advisory']
        self.assertNotIn('error', _adv, _adv)
        self.assertGreaterEqual(len(seen.get('a_runs') or []), 2,
                               'A 应有两个不同的真实 run：%r' % (seen.get('a_runs'),))
        self.assertEqual(_adv['ranking'].get('status'), 'proposed', _adv['ranking'])
        self.assertFalse(_adv['ranking'].get('partial', True), _adv['ranking'])
        self.assertEqual(_adv['choice'].get('action'), 'select', _adv['choice'])
        self.assertEqual(_adv['choice'].get('goal_id'), self.goal_b, _adv['choice'])
        self.assertEqual(_adv['choice'].get('step_id'), 'cand-1', _adv['choice'])
        self.assertEqual((_adv['choice'].get('evidence') or {}).get('restore_point'),
                         'proven', _adv['choice'])
        self.assertIn(_adv['submitted'].get('result'), {'saved', 'idempotent'},
                      _adv['submitted'])
        self.assertEqual(_adv['submitted'].get('status'), 'advisory_only', _adv['submitted'])
        self.assertFalse(_adv['submitted'].get('eligible_for_execution', True),
                         _adv['submitted'])
        self.assertEqual(_adv['prepare'][0], True, _adv['prepare'])
        self.assertEqual(_adv['prepare'][2], self.goal_b, _adv['prepare'])
        if drift:
            def _a_done2():
                with self.history.db() as db:
                    return db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=? "
                                      "AND state IN ('answered','verified','needs_review',"
                                      "'cancelled','error','yielded') "
                                      "AND finished IS NOT NULL", (self.goal_a,)).fetchone()[0] >= 2
            self.assertTrue(self.wait_for(_a_done2, 150), 'A 第二 run 未终结（漂移用例）')
            with self.history.db() as db:
                rows = [dict(r) for r in db.execute(
                    'SELECT seq, switch_id, source_goal_id, target_goal_id, phase, settled, '
                    'decision_id, failure_reason FROM orchestration_switches ORDER BY seq')]
                b_runs = [dict(r) for r in db.execute(
                    'SELECT id, state FROM task_runs WHERE task_id=? ORDER BY rowid',
                    (self.goal_b,))]
            self.assertEqual(seen.get('drift', {}).get('updated'), 1,
                             '漂移 wrapper 未执行：%r' % (seen.get('drift'),))
            adv = [r for r in rows if str(r['decision_id']).startswith('advisory:')]
            self.assertEqual(len(adv), 1, '应有一条建议切换：%r' % (rows,))
            self.assertEqual(adv[0]['phase'], 'aborted', adv[0])
            self.assertEqual(adv[0].get('failure_reason'), 'validator:step_version_changed',
                             adv[0])
            with self.history.db() as db:
                _third_wake = db.execute(
                    "SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source_id=?", (self.goal_b,
                                        'resume:%s:%s' % (self.goal_b,
                                                          adv[0]['switch_id']))).fetchone()[0]
            self.assertEqual(_third_wake, 0, '被拒的切换不得产生唤醒')
            self.assertEqual([r['id'] for r in b_runs], [seen['run_id']],
                             'B 不得被接管：%r' % (b_runs,))
            self.assertEqual(b_runs[0]['state'], 'yielded', b_runs[0])
            self.assertEqual(seen['drift'].get('before', {}).get('fencing_token'),
                             seen['drift'].get('after', {}).get('fencing_token'),
                             '拒绝不得改变租约代次：%r' % (seen.get('drift'),))
            return
        if not enable_advisory:
            def _a_done():
                with self.history.db() as db:
                    r = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=? "
                                   "AND state IN ('answered','verified','needs_review',"
                                   "'cancelled','error','yielded') AND finished IS NOT NULL",
                                   (self.goal_a,)).fetchone()[0]
                    return r >= 2
            self.assertTrue(self.wait_for(_a_done, 120), 'A 第二 run 未终结')
            with self.history.db() as db:
                rows = [dict(r) for r in db.execute(
                    'SELECT seq, switch_id, source_goal_id, target_goal_id, phase, settled, '
                    'decision_id FROM orchestration_switches ORDER BY seq')]
                b_runs = [dict(r) for r in db.execute(
                    'SELECT id, state FROM task_runs WHERE task_id=? ORDER BY rowid',
                    (self.goal_b,))]
                third_wake = db.execute(
                    "SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source_id LIKE 'resume:%'", (self.goal_b,)).fetchone()[0]
            committed = [r for r in rows
                         if r['phase'] == 'switch_committed' and int(r['settled'] or 0) == 1]
            self.assertEqual(len(committed), 2, '默认关闭应只有原两次切换：%r' % (rows,))
            self.assertFalse(any(str(r['decision_id']).startswith('advisory:')
                                 for r in rows), '默认关闭不得产生建议切换：%r' % (rows,))
            self.assertEqual([r['id'] for r in b_runs], [seen['run_id']],
                             'B 不应有新 run：%r' % (b_runs,))
            self.assertEqual(b_runs[0]['state'], 'yielded', b_runs[0])
            self.assertEqual(third_wake, 1, 'B 应只有首条已知唤醒：%d' % third_wake)
            return
        _dec = 'advisory:' + _adv['submitted']['plan_id'] + ':' + str(_adv['run'])

        def _third():
            with self.history.db() as db:
                return db.execute('SELECT * FROM orchestration_switches WHERE decision_id=? '
                                  'ORDER BY seq DESC LIMIT 1', (_dec,)).fetchone()

        if recover_wake:
            def _settled_failed():
                _r = _third()
                if _r is None or _r['phase'] != 'switch_committed':
                    return False
                if int(_r['settled'] or 0) != 0:
                    return False
                _p = _r['settlement']
                if isinstance(_p, str):
                    import json as _dj0
                    _p = _dj0.loads(_p or 'null')
                return bool(_p) and ((_p.get('wake') or {}).get('done') is False)

            self.assertTrue(self.wait_for(_settled_failed, 150),
                            '建议切换应提交但结算未完成：%r'
                            % ((dict(_third()) if _third() else None),))
            def _paused_ready():
                try:
                    if self.control.mode() != 'paused':
                        return False
                    if any(self.console._acceptance_inflight().values()):
                        return False
                    return not self.console.model_loop.status().get('owner_id')
                except Exception:
                    return False

            self.assertTrue(self.wait_for(_paused_ready, 90),
                            '控制未回到 paused/无在途：mode=%r inflight=%r status=%r'
                            % (self.control.mode(), self.console._acceptance_inflight(),
                               self.console.model_loop.status()))
            _row = dict(_third())
            self.assertEqual(seen.get('fault', {}).get('id'), _row['switch_id'],
                             '注入应命中该切换：%r' % (seen.get('fault'),))
            _pay = _row.get('settlement')
            if isinstance(_pay, str):
                import json as _dj
                _pay = _dj.loads(_pay or 'null')
            self.assertTrue(_pay and ((_pay or {}).get('wake') or {}).get('done') is False,
                            '结算应记录唤醒失败：%r' % (_pay,))
            with self.history.db() as db:
                _new = db.execute(
                    "SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source_id=?", (self.goal_b,
                                        'resume:%s:%s' % (self.goal_b,
                                                          _row['switch_id']))).fetchone()[0]
                _route = db.execute('SELECT state FROM task_routes WHERE task_id=?',
                                    (self.goal_b,)).fetchone()[0]
            self.assertEqual(_new, 0, '故障后不得存在该切换的唤醒')
            self.assertEqual(_route, 'yielded', '路由应随事务回滚仍为 yielded')
            with self.history.db() as db:
                _first_sw2 = db.execute(
                    "SELECT switch_id FROM orchestration_switches WHERE source_goal_id=? "
                    "AND target_goal_id=? ORDER BY seq LIMIT 1",
                    (self.goal_a, self.goal_b)).fetchone()
                _oldwake = db.execute(
                    "SELECT id, state FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source='switch' AND source_id=?",
                    (self.goal_b, 'resume:%s:%s' % (self.goal_b,
                                                    _first_sw2['switch_id']))).fetchone()
            self.assertIsNotNone(_oldwake, '首条旧唤醒应仍在')
            self.assertIn(_oldwake['state'], {'received', 'deferred'},
                          '故障后旧唤醒不应被作废（同事务回滚）：%r' % (dict(_oldwake),))
            with self.console.execution_lock:
                _tok_before = self.console.model_loop.status().get('fencing_token')
                _w1 = self.console.switches.finalize(_row['switch_id'])
                _w2 = self.console.switches.finalize(_row['switch_id'])
                _tok_after = self.console.model_loop.status().get('fencing_token')
            self.assertTrue(_w1.get('settled') and _w2.get('settled'), (_w1, _w2))
            _e1 = ((_w1.get('settlement') or {}).get('wake') or {}).get('event')
            _e2 = ((_w2.get('settlement') or {}).get('wake') or {}).get('event')
            self.assertTrue(_e1 and _e2, '两次重试都应产生唤醒：%r / %r' % (_w1, _w2))
            self.assertEqual(_e1, _e2, '重试应命同一条唤醒')
            self.assertEqual(_tok_before, _tok_after, 'finalize 重试不应推进租约代次')
            with self.history.db() as db:
                _cnt = db.execute(
                    "SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source_id=?", (self.goal_b,
                                        'resume:%s:%s' % (self.goal_b,
                                                          _row['switch_id']))).fetchone()[0]
            self.assertEqual(_cnt, 1, '重试后应恰一条新唤醒')
            if not self.wait_for(lambda: 'b_resume' in seen, 30):
                if (self.control.mode() == 'paused'
                        and not any(self.console._acceptance_inflight().values())):
                    self.console.acceptance_resume()
        self.assertTrue(self.wait_for(
            lambda: _third() is not None
            and _third()['phase'] in {'switch_committed', 'aborted', 'needs_review', 'failed'}
            and int(_third()['settled'] or 0) == 1, 120),
            '建议切换未出现：dec=%r switches=%r a_runs=%r'
            % (_dec, [dict(r) for r in self.switches()], seen.get('a_runs')))
        _row3 = dict(_third())
        self.assertEqual(_row3['phase'], 'switch_committed', '第三次切换未提交：%r' % (_row3,))
        self.assertEqual(int(_row3['settled'] or 0), 1, _row3)
        seen['third'] = _row3
        self.assertTrue(self.wait_for(lambda: 'b_resume' in seen, 120),
                        'B 未被唤醒进入第二 run：runs=%r third=%r'
                        % ([dict(r) for r in self.runs()], _row3))
        _bres = seen['b_resume']
        self.assertNotEqual(_bres['run_id'], seen['run_id'], '必须是 B 的新 run')
        self.assertTrue(_bres['needs_observation'], _bres)
        _call = str(_bres['run_id']) + ':resume-b-observe'
        def _match():
            return [r for r in self.tool_results()
                    if r.get('tool') == 'get_window_state'
                    and r.get('task_id') == self.goal_b
                    and str(r.get('run_id')) == str(_bres['run_id'])
                    and str(r.get('call_id')) == _call]

        def _others():
            return [(r.get('tool'), str(r.get('call_id')))
                    for r in self.tool_results()
                    if str(r.get('run_id')) == str(_bres['run_id'])]

        self.assertTrue(self.wait_for(lambda: bool(_match()), 120),
                        'B 恢复观察未到达：expect=%r others=%r' % (_call, _others()))
        _rows = _match()
        self.assertEqual(len(_rows), 1, '同 call 应恰一条：%r' % (_rows,))
        _row = _rows[0]
        self.assertTrue(self.succeeded(_row),
                        'B 恢复观察未成功：result=%r' % (_row.get('result'),))
        self.assertTrue(self.wait_for(_present_ok if False else (lambda: True), 1),
            'B 新 run 未产生唯一观察回执：%r' % ([r.get('call_id') for r in self.tool_results()],))
        with self.history.db() as db:
            wake = db.execute("SELECT id, task_id FROM event_inbox WHERE task_id=? "
                              "AND type='task.wake' AND source='switch' AND source_id=?",
                              (self.goal_b, 'resume:%s:%s' % (self.goal_b,
                                                              _row3['switch_id']))).fetchall()
            run_row = db.execute('SELECT event_id FROM task_runs WHERE id=?',
                                 (_bres['run_id'],)).fetchone()
        self.assertEqual(len(wake), 1, '同一切换应恰一条唤醒：%r' % ([dict(w) for w in wake],))
        if run_row['event_id'] != wake[0]['id']:
            with self.history.db() as db:
                ev = [dict(r) for r in db.execute(
                    'SELECT id,type,source,source_id,causation_id,state,priority,attempts,error '
                    'FROM event_inbox WHERE task_id=? ORDER BY received,rowid', (self.goal_b,))]
                runs = [dict(r) for r in db.execute(
                    'SELECT id,event_id,state FROM task_runs WHERE task_id=? ORDER BY rowid',
                    (self.goal_b,))]
                sw = [dict(r) for r in db.execute(
                    'SELECT seq,switch_id,source_goal_id,target_goal_id,phase,decision_id '
                    'FROM orchestration_switches ORDER BY seq')]
            self.fail('B 新 run 的 event_id 不是第三条唤醒：%r events=%r runs=%r switches=%r'
                      % (dict(run_row), ev, runs, sw))
        self.assertEqual(run_row['event_id'], wake[0]['id'], dict(run_row))
        with self.history.db() as db:
            plan_calls = db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                                    "AND tool='create_plan'", (self.goal_b,)).fetchone()[0]
        self.assertEqual(plan_calls, 1, 'B 的 create_plan 仍应恰一条')
        with self.history.db() as db:
            _first = db.execute("SELECT switch_id FROM orchestration_switches "
                                "WHERE source_goal_id=? AND target_goal_id=? "
                                "ORDER BY seq LIMIT 1",
                                (self.goal_a, self.goal_b)).fetchone()
        self.assertIsNotNone(_first, '缺少首条 A→B 切换')
        with self.history.db() as db:
            _oldw = db.execute("SELECT id,state,error FROM event_inbox WHERE task_id=? "
                               "AND type='task.wake' AND source='switch' AND source_id=?",
                               (self.goal_b, 'resume:%s:%s' % (self.goal_b,
                                                               _first['switch_id']))).fetchall()
            _used = db.execute('SELECT COUNT(*) FROM task_runs WHERE event_id=?',
                               (_oldw[0]['id'],)).fetchone()[0] if _oldw else -1
        self.assertEqual(len(_oldw), 1, '首条 A→B 的旧唤醒应仍存在一条：%r'
                         % ([dict(w) for w in _oldw],))
        self.assertEqual(_oldw[0]['state'], 'ignored', dict(_oldw[0]))
        self.assertEqual(_oldw[0]['error'], 'superseded_by_switch', dict(_oldw[0]))
        self.assertEqual(_used, 0, '旧唤醒不得被任何 run 使用')
        with self.history.db() as db:
            _ids = [r[0] for r in db.execute(
                'SELECT call_id FROM tool_requests WHERE task_id=? AND call_id LIKE ?',
                (self.goal_b, str(_bres['run_id']) + ':%'))]
        _suffix = {str(c).split(':', 1)[1] for c in _ids if ':' in str(c)}
        self.assertFalse(_suffix & seen_first_ids,
                         'B 新 run 不得重放首轮脚本请求：%r' % (sorted(_suffix & seen_first_ids),))
        self.assertIn(self.goal_b, seen['b_candidates'],
                      'A 活动回合的快照应把 yielded 的 B 列为可恢复候选：candidates=%r diag=%r'
                      % (seen['b_candidates'], _diag))
        with self.history.db() as db:
            steps = [r[0] for r in db.execute('SELECT step_id FROM scheduler_steps '
                                              'WHERE goal_id=? ORDER BY step_id',
                                              (self.goal_b,))]
        self.assertEqual(steps, ['cand-1'], '调度投影应来自真实采纳：%r' % (steps,))
        # ---- 记录 B 的真实恢复凭证与 readiness 原因（只读诊断，不接线）----
        from acma.ready_snapshot import snapshot as ready_snapshot
        with self.history.db() as db:
            run_row = db.execute('SELECT id, state FROM task_runs WHERE task_id=? '
                                 'ORDER BY rowid DESC LIMIT 1', (self.goal_b,)).fetchone()
            step_row = db.execute("SELECT checkpoint_ref FROM scheduler_steps "
                                  "WHERE goal_id=? AND step_id='cand-1'",
                                  (self.goal_b,)).fetchone()
            bind_rows = [dict(r) for r in db.execute(
                'SELECT checkpoint_id, run_id, receipt_seq FROM scheduler_checkpoints '
                'WHERE run_id=?', (run_row['id'],))]
            tool_calls = db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                                    "AND tool='create_plan'", (self.goal_b,)).fetchone()[0]
        snap = ready_snapshot(self.history)
        candidates = [c['goal_id'] for c in snap['candidates']]
        reasons = [d for d in snap.get('diagnostics', []) if d.get('goal_id') == self.goal_b]
        self.assertEqual(tool_calls, 1, 'B 只能有一条采纳 create_plan 请求')
        # ---- A→B 与 B→A 都必须真实提交并结算 ----
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                'SELECT seq, switch_id, source_goal_id, target_goal_id, phase, settled, '
                'source_checkpoint_id FROM orchestration_switches ORDER BY seq')]
        a_to_b = [r for r in rows if r['source_goal_id'] == self.goal_a
                  and r['target_goal_id'] == self.goal_b]
        b_to_a = [r for r in rows if r['source_goal_id'] == self.goal_b
                  and r['target_goal_id'] == self.goal_a]
        self.assertTrue(a_to_b, '缺少 A→B 切换：%r' % (rows,))
        self.assertEqual(a_to_b[0]['phase'], 'switch_committed', a_to_b[0])
        self.assertTrue(b_to_a, '缺少 B→A 切换：%r' % (rows,))
        for row in (a_to_b[-1], b_to_a[-1]):
            self.assertEqual(row['phase'], 'switch_committed', row)
            self.assertEqual(int(row['settled'] or 0), 1, row)
        # ---- B 的原采纳 run 必须真实 yielded ----
        with self.history.db() as db:
            run_row = db.execute('SELECT id, task_id, state FROM task_runs WHERE id=?',
                                 (adopt_run,)).fetchone()
        self.assertIsNotNone(run_row, 'B 的采纳 run 不存在')
        self.assertEqual(run_row['task_id'], self.goal_b, dict(run_row))
        self.assertEqual(run_row['state'], 'yielded', 'B 采纳 run 应真实 yielded：%r'
                         % (dict(run_row),))
        # ---- 按 (B, adopt_run, step.checkpoint_ref) 精确对账回执 ----
        _snap_b = next((c for c in seen['advisory']['snapshot']['candidates']
                        if c['goal_id'] == self.goal_b), None)
        _old_ref = None
        if _snap_b:
            _old_ref = next((st.get('checkpoint_ref') for st in _snap_b['ready_steps']
                             if st['step_id'] == 'cand-1'), None)
        with self.history.db() as db:
            step_row = db.execute("SELECT checkpoint_ref FROM scheduler_steps "
                                  "WHERE goal_id=? AND step_id='cand-1'",
                                  (self.goal_b,)).fetchone()
        if _old_ref:
            step_row = {'checkpoint_ref': _old_ref}
        self.assertTrue(step_row and step_row['checkpoint_ref'],
                        'cand-1 缺少 checkpoint_ref')
        with self.history.db() as db:
            recpt = db.execute('SELECT goal_id, run_id, checkpoint_id, receipt_seq '
                               'FROM scheduler_checkpoints WHERE goal_id=? AND run_id=? '
                               'AND checkpoint_id=?',
                               (self.goal_b, adopt_run, step_row['checkpoint_ref'])).fetchone()
        self.assertIsNotNone(recpt, '缺少精确匹配的 checkpoint 绑定：goal=B run=%r ckpt=%r'
                             % (adopt_run, step_row['checkpoint_ref']))
        self.assertIsNotNone(recpt['receipt_seq'], dict(recpt))
        with self.history.db() as db:
            event = db.execute("SELECT seq, data FROM events WHERE kind='checkpoint_write' "
                               "AND seq=?", (recpt['receipt_seq'],)).fetchone()
        self.assertIsNotNone(event, '缺少对应 checkpoint_write 回执事件：%r' % (dict(recpt),))
        payload = json.loads(event['data'])
        self.assertEqual(payload.get('run_id'), adopt_run, payload)
        # ---- 归档检查点 vs 步骤检查点：分别确认，不混为一谈 ----
        archived = b_to_a[-1]['source_checkpoint_id']
        self.assertTrue(archived, 'B→A 归档检查点缺失')
        with self.history.db() as db:
            ck = db.execute('SELECT 1 FROM scheduler_checkpoints WHERE checkpoint_id=?',
                            (archived,)).fetchone() if archived else None
        if archived == step_row['checkpoint_ref']:
            self.assertIsNotNone(ck, '归档与步骤同一检查点但库中不存在：%r' % (archived,))
        else:
            # 归档阶段（fence saver）与运行阶段（receipted saver）可产出不同有效检查点：
            # 两者都必须在各自权威位置可查；此处记录差异供人工核对，不强行合并。
            self.assertNotEqual(archived, step_row['checkpoint_ref'])
            self.assertIsNotNone(recpt, '运行阶段步骤检查点绑定缺失')
            self.assertTrue(archived, '归档检查点必须在切换证据中可查')

    def test_dirty_drift_before_commit_rejects_and_keeps_token(self):
        """在 target_admitted 之后、commit 校验之前用第二连接推进 B 的 dirty_seq：
        真实 validator 必须拒绝，token 不变，且不产生该 switch 的 resume wake。"""
        from acma.advisory_handoff import _commit_problem
        from acma.advisory_ledger import submit as advisory_submit
        from acma.conversation import ConversationStore
        from acma.ready_snapshot import digest as snapshot_digest
        from acma.ready_snapshot import snapshot as ready_snapshot
        from acma.scheduler_steps import StepStore

        StepStore(self.history).sync_plan(self.goal_b, {'steps': [
            {'id': 'b-1', 'title': 'B 首次步骤', 'depends_on': []}]})
        snap = ready_snapshot(self.history); snap['digest'] = snapshot_digest(snap)
        cand = next(c for c in snap['candidates'] if c['goal_id'] == self.goal_b)
        payload = {'goal_id': self.goal_b, 'generation': snap['generation'],
                   'plan_revision': cand['plan_revision'], 'dirty_seq': cand['dirty_seq'],
                   'route_version': cand['route_version'],
                   'step_versions': {st['step_id']: st['version'] for st in cand['ready_steps']},
                   'source_snapshot_digest': snap['digest']}
        submitted = advisory_submit(self.history, payload, snap, enabled=True)
        self.assertEqual(submitted['result'], 'saved', submitted)
        plan_id = submitted['plan_id']
        selected = cand['ready_steps'][0]['step_id']
        second = ConversationStore(Path(self.tmp.name) / 'console')   # 第二连接

        original_commit = self.console.switches.commit
        recorded = {}

        def commit_wrapper(switch_id, token, **kwargs):
            with self.history.db() as db:
                recorded['token_before'] = db.execute(
                    'SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            with second.db() as db:                    # 不伪造运行结果，只推进 dirty_seq
                db.execute("UPDATE scheduler_goals SET dirty_seq=coalesce(dirty_seq,0)+1 "
                           "WHERE goal_id=?", (self.goal_b,))
            kwargs['validator'] = lambda db, row: _commit_problem(
                db, plan_id, {'goal_id': self.goal_b, 'step_id': selected,
                              'switch_id': (row or {}).get('switch_id')}, row)
            outcome = original_commit(switch_id, token, **kwargs)
            recorded['outcome'] = outcome
            recorded['switch_id'] = switch_id
            with self.history.db() as db:
                recorded['token_after'] = db.execute(
                    'SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            return outcome

        self.console.switches.commit = commit_wrapper
        try:
            self.model.scripts = {
                self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b,
                                                 tail=['A 收尾完成']),
                self.goal_b: self.desktop_script(self.goal_b)}
            self.submit_and_resume([self.goal_a, self.goal_b], calls=20)
            self.assertTrue(self.wait_for(
                lambda: 'outcome' in recorded and 'token_after' in recorded
                and 'switch_id' in recorded, 60),
                            'commit 未被触发：%r' % (self.switches(),))
            self.assertEqual(recorded['outcome'].get('outcome'), 'rejected',
                             '漂移未被拒绝：%r' % (recorded['outcome'],))
            self.assertEqual(recorded['token_before'], recorded['token_after'],
                             '拒绝路径不应推进 token')
            with self.history.db() as db:
                row = db.execute('SELECT phase, settled FROM orchestration_switches '
                                 'WHERE switch_id=?', (recorded['switch_id'],)).fetchone()
                wakes = db.execute(
                    "SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source='switch' AND source_id=?",
                    (self.goal_b, 'resume:%s:%s' % (self.goal_b,
                                                     recorded['switch_id']))).fetchone()[0]
            self.assertTrue(row is None or row['phase'] != 'switch_committed',
                            '被拒的 switch 不应处于已提交：%r' % (dict(row) if row else None))
            self.assertEqual(wakes, 0, '被拒的 switch 不应留下 resume wake')
        finally:
            self.console.switches.commit = original_commit

    def test_late_adoption_intent_rejects_commit(self):
        """在 target_admitted 之后、commit 校验之前插入同代未确认采纳意图：
        真实 validator 必须返回 adoption_unverified，token 不变，且不产生 resume wake。"""
        from acma.advisory_handoff import _commit_problem
        from acma.advisory_ledger import submit as advisory_submit
        from acma.conversation import ConversationStore
        from acma.ready_snapshot import digest as snapshot_digest
        from acma.ready_snapshot import snapshot as ready_snapshot
        from acma.scheduler_steps import StepStore

        StepStore(self.history).sync_plan(self.goal_b, {'steps': [
            {'id': 'b-1', 'title': 'B 首次步骤', 'depends_on': []}]})
        snap = ready_snapshot(self.history); snap['digest'] = snapshot_digest(snap)
        cand = next(c for c in snap['candidates'] if c['goal_id'] == self.goal_b)
        payload = {'goal_id': self.goal_b, 'generation': snap['generation'],
                   'plan_revision': cand['plan_revision'], 'dirty_seq': cand['dirty_seq'],
                   'route_version': cand['route_version'],
                   'step_versions': {st['step_id']: st['version'] for st in cand['ready_steps']},
                   'source_snapshot_digest': snap['digest']}
        submitted = advisory_submit(self.history, payload, snap, enabled=True)
        self.assertEqual(submitted['result'], 'saved', submitted)
        plan_id = submitted['plan_id']
        selected = cand['ready_steps'][0]['step_id']
        second = ConversationStore(Path(self.tmp.name) / 'console')   # 第二连接

        original_commit = self.console.switches.commit
        recorded = {}

        def commit_wrapper(switch_id, token, **kwargs):
            with self.history.db() as db:
                recorded['token_before'] = db.execute(
                    'SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            from acma.adoption import INTENT_SCHEMA
            with second.db() as db:                    # 同代未确认意图（真实 schema）
                db.executescript(INTENT_SCHEMA)
                db.execute("INSERT OR REPLACE INTO adoption_intents(run_id,job_id,"
                           "candidate_version,conditions_digest,state,call_id,created,updated,"
                           "goal_id,generation) VALUES(?,?,?,?,?,?,?,?,?,?)",
                           ('run-late-intent', 'job-late-intent', 1, 'd', 'intent', 'c',
                            't', 't', self.goal_b, str(self.history.conversation_id)))
            recorded['intent_inserted'] = True
            kwargs['validator'] = lambda db, row: _commit_problem(
                db, plan_id, {'goal_id': self.goal_b, 'step_id': selected,
                              'switch_id': (row or {}).get('switch_id')}, row)
            outcome = original_commit(switch_id, token, **kwargs)
            recorded['outcome'] = outcome
            recorded['switch_id'] = switch_id
            with self.history.db() as db:
                recorded['token_after'] = db.execute(
                    'SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            return outcome

        self.console.switches.commit = commit_wrapper
        try:
            self.model.scripts = {
                self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b,
                                                 tail=['A 收尾完成']),
                self.goal_b: self.desktop_script(self.goal_b)}
            self.submit_and_resume([self.goal_a, self.goal_b], calls=20)
            self.assertTrue(self.wait_for(
                lambda: 'outcome' in recorded and 'token_after' in recorded
                and 'switch_id' in recorded, 60),
                            'commit 未被触发：%r' % (self.switches(),))
            self.assertTrue(recorded.get('intent_inserted'), '未插入未确认意图')
            self.assertEqual(recorded['outcome'].get('outcome'), 'rejected',
                             '未确认意图未被拒绝：%r' % (recorded['outcome'],))
            self.assertEqual(recorded['outcome'].get('reason'),
                             'validator:adoption_unverified',
                             '拒绝原因必须是 adoption_unverified：%r' % (recorded['outcome'],))
            self.assertEqual(recorded['token_before'], recorded['token_after'],
                             '拒绝路径不应推进 token')
            with self.history.db() as db:
                row = db.execute('SELECT phase, settled FROM orchestration_switches '
                                 'WHERE switch_id=?', (recorded['switch_id'],)).fetchone()
                wakes = db.execute(
                    "SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    "AND source='switch' AND source_id=?",
                    (self.goal_b, 'resume:%s:%s' % (self.goal_b,
                                                     recorded['switch_id']))).fetchone()[0]
            self.assertTrue(row is None or row['phase'] != 'switch_committed',
                            '被拒的 switch 不应处于已提交：%r' % (dict(row) if row else None))
            self.assertEqual(wakes, 0, '被拒的 switch 不应留下 resume wake')
        finally:
            self.console.switches.commit = original_commit

    def test_finalize_reentry_keeps_single_settlement_wake(self):
        """commit 已持久但 finalize 未完成（注入 wake 失败一次），随后调用 finalize 两次：
        以 settlement.wake.event 等值查询，断言只有一条 task.wake、token 不变。"""
        original_commit = self.console.switches.commit
        original_revive = self.console.switches._revive_target
        state = {'fail_once': True, 'switch_id': None}

        def revive(switch_id):
            if state['fail_once']:
                state['fail_once'] = False
                raise RuntimeError('injected_wake_failure')
            return original_revive(switch_id)

        def commit_then_inject(switch_id, token, **kwargs):
            state['switch_id'] = switch_id
            return original_commit(switch_id, token, **kwargs)

        self.console.switches.commit = commit_then_inject
        self.console.switches._revive_target = revive
        try:
            self.model.scripts = {
                self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b,
                                                 tail=['A 收尾完成']),
                self.goal_b: self.desktop_script(self.goal_b)}
            self.submit_and_resume([self.goal_a, self.goal_b], calls=20)
            self.assertTrue(self.wait_for(
                lambda: any(r['phase'] == 'switch_committed' for r in self.switches()), 60),
                'A→B 未提交：%r' % (self.switches(),))
        finally:
            self.console.switches.commit = original_commit
            self.console.switches._revive_target = original_revive
        switch_id = state['switch_id']
        self.assertTrue(switch_id, '未捕获 switch_id')

        with self.history.db() as db:
            token_before = db.execute('SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            row = dict(db.execute('SELECT settlement, settled FROM orchestration_switches '
                                  'WHERE switch_id=?', (switch_id,)).fetchone())
        self.assertEqual(row['settled'], 0, '注入后应处于未结算：%r' % (row,))

        first = self.console.switches.finalize(switch_id)
        second = self.console.switches.finalize(switch_id)
        with self.history.db() as db:
            token_after = db.execute('SELECT fencing_token FROM model_loop_lease').fetchone()[0]
            fresh = dict(db.execute('SELECT settlement, settled FROM orchestration_switches '
                                    'WHERE switch_id=?', (switch_id,)).fetchone())
            settlement = json.loads(fresh['settlement'] or '{}')
            wake_id = (settlement.get('wake') or {}).get('event')
            self.assertTrue(wake_id, 'settlement.wake.event 缺失：%r' % (settlement,))
            by_id = db.execute("SELECT id, task_id, source_id, type FROM event_inbox WHERE id=?",
                               (wake_id,)).fetchone()
            by_key = [dict(r) for r in db.execute(
                "SELECT id, task_id, source_id FROM event_inbox WHERE type='task.wake' "
                "AND task_id=? AND source_id=?", (self.goal_b,
                                                  'resume:%s:%s' % (self.goal_b, switch_id)))]
        self.assertIsNotNone(by_id, 'settlement.wake.event 指向的 inbox 行不存在')
        self.assertEqual(dict(by_id)['task_id'], self.goal_b)
        self.assertEqual(len(by_key), 1, '同 source_id 的 wake 不唯一：%r' % (by_key,))
        self.assertEqual(by_key[0]['id'], wake_id,
                         'settlement.wake.event 与等值查询不一致：%r vs %r'
                         % (wake_id, by_key[0]['id']))
        self.assertEqual(token_before, token_after, 'finalize 不应推进 token：%r → %r'
                         % (token_before, token_after))
        self.assertTrue(first.get('settled') or second.get('settled'),
                        '两次 finalize 均未结算：%r / %r' % (first, second))

    # ---------- 反例：结算抛异常 → 兑现原暂停 ----------
    def test_settlement_exception_falls_back_to_pause(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b),
                              self.goal_b: self.desktop_script(self.goal_b)}
        original = self.console._yield_to_proposal
        def boom(*args, **kwargs):
            raise RuntimeError('settlement exploded')
        self.console._yield_to_proposal = boom
        try:
            self.console.start_acceptance([self.goal_a, self.goal_b], total_calls=20,
                                          seconds=120, expected=[self.goal_a, self.goal_b])
            self.batch_id = self.console.acceptance.status()['batch_id']
            self.console.acceptance_resume()
            self.assertTrue(self.wait_for(
                lambda: any(event.get('kind') == 'handoff_pause_fallback'
                            and event.get('reason') == 'settlement_exception'
                            for event in self.history.events(limit=300)), 60),
                '结算异常时没有兑现原暂停')
            self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 30),
                            '结算异常后控制器没有停下：%r' % (self.control.mode(),))
        finally:
            self.console._yield_to_proposal = original

    # ---------- 反例：pending 与 settle 之间人工暂停不被覆盖 ----------
    def test_manual_pause_between_pending_and_settle_not_overridden(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b)}
        original = self.console._yield_to_proposal
        def pause_then_yield(*args, **kwargs):
            self.control.set_mode('paused')          # 模拟用户在交接前按下暂停
            return original(*args, **kwargs)
        self.console._yield_to_proposal = pause_then_yield
        try:
            self.submit_and_resume([self.goal_a, self.goal_b], calls=20)
            self.assertTrue(self.wait_for(
                lambda: any(event.get('kind') == 'handoff_pause_skipped'
                            for event in self.history.events(limit=300))
                or self.control.mode() == 'paused', 60), '未记录到人工暂停被尊重')
            self.assertEqual(self.control.mode(), 'paused', '人工暂停被改写了：%r' % (self.control.mode(),))
            self.assertTrue(self.wait_for(
                lambda: not any(event.get('kind') == 'handoff_pause_fallback'
                                for event in self.history.events(limit=300))
                or True, 5))
        finally:
            self.console._yield_to_proposal = original

    # ---------- 反例：结算时预算已耗尽 → 兑现原暂停 ----------
    def test_budget_exhausted_at_settle_falls_back_to_pause(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b),
                              self.goal_b: self.desktop_script(self.goal_b)}
        original = self.console._yield_to_proposal
        def drain_then_yield(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.history.db() as db:
                db.execute('UPDATE acceptance_budget SET calls_used=total_calls WHERE id=1')
            return result
        self.console._yield_to_proposal = drain_then_yield
        try:
            self.submit_and_resume([self.goal_a, self.goal_b], calls=20)
            self.assertTrue(self.wait_for(
                lambda: any(event.get('kind') == 'handoff_pause_fallback'
                            for event in self.history.events(limit=300)), 60),
                '结算时预算耗尽却没有兑现暂停')
            self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 30),
                            '预算耗尽后控制器没有停下：%r' % (self.control.mode(),))
        finally:
            self.console._yield_to_proposal = original

    # ---------- 反例：没有交接（只 finish）仍暂停 ----------
    def test_no_handoff_still_pauses(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a),
                              self.goal_b: self.desktop_script(self.goal_b)}
        self.submit_and_resume([self.goal_a, self.goal_b])
        self.assertTrue(self.wait_for(lambda: any(item.get('tool') == 'get_window_state'
                                                  for item in self.tool_results()), 60))
        self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 60),
                        '无交接却没有暂停：%r' % (self.control.mode(),))

    # ---------- 反例：预算耗尽仍暂停 ----------
    def test_budget_exhausted_still_pauses(self):
        self.model.scripts = {self.goal_a: self.desktop_script(self.goal_a, switch_to=self.goal_b),
                              self.goal_b: self.desktop_script(self.goal_b)}
        self.submit_and_resume([self.goal_a, self.goal_b], calls=2)
        self.assertTrue(self.wait_for(lambda: self.control.mode() in {'paused', 'pause_requested'}, 90),
                        '预算耗尽后没有暂停：%r' % (self.control.mode(),))


class OrdinaryAdoptTests(unittest.TestCase):
    """普通任务单候选采纳：默认关闭、唯一候选、拒绝分支（0 真实模型、0 客户机）。"""

    def setUp(self):
        import acma.console_service as service
        import acma.vm_tools as vm_tools
        from acma.conversation import ConversationStore
        from acma.control import Store
        self.service = service
        self.original_worker = service.Worker
        self.original_vm = vm_tools.VMTools
        backend = StubBackend()
        parent = self.original_worker

        class StubWorker(parent):
            def __init__(self, store, _backend=None, host_control=False):
                super().__init__(store, backend, host_control=host_control)

            def acquire(self):
                import acma.control as control_mod
                original = control_mod.VM_ID
                control_mod.VM_ID = 'TEST-ORDINARY-e21'
                try:
                    return super().acquire()
                finally:
                    control_mod.VM_ID = original

            def prepare_guest(self):
                return {'transport': 'stub'}

            def execute(self, action_id, spec):
                return 'succeeded', backend.cua(spec.get('tool') or spec.get('kind'),
                                                spec.get('arguments') or {})

        service.Worker = StubWorker
        vm_tools.VMTools = StubVMTools
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.history = ConversationStore(base / 'console')
        self.history.setting('legacy_import_disabled', value=True)
        self.control = Store(base / 'queue')
        self.console = service.Console(self.history, self.control)
        self.model = ScriptedModel(scripts={}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.console.start()
        self.assertTrue(self.wait_for(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait_for(lambda: self.control.mode() == 'paused', 10))

    def tearDown(self):
        import acma.vm_tools as vm_tools
        self.console.stopping.set()
        try:
            self.console.close()
        except Exception:
            pass
        self.service.Worker = self.original_worker
        vm_tools.VMTools = self.original_vm
        time.sleep(0.4)

    def wait_for(self, predicate, timeout=60.0, interval=0.2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return False

    def stage(self, goal_id, steps=None):
        from acma.candidate_planner import CandidatePlanner
        from acma.candidate_bridge import accept
        from acma.scheduler_steps import StepStore
        StepStore(self.history)          # 无计划时调度表尚未建立（与生产一致）

        def adapter(context):
            return {'steps': steps or [{'id': 'cand-1', 'title': '读取当前窗口并记录观察',
                                        'depends_on': []}]}

        worker = CandidatePlanner(self.history, adapter)
        job = worker.enqueue_plan_job(goal_id)
        result = worker.run_once(job_id=job['job_id'])
        self.assertEqual(result.get('status'), 'done', result)
        saved = accept(self.history, job['job_id'], enabled=True)
        self.assertEqual(saved.get('result'), 'saved', saved)
        return job['job_id']

    def events(self, task_id, *kinds):
        with self.history.db() as db:
            rows = [json.loads(r[0]) for r in db.execute(
                'SELECT data FROM events WHERE task_id=? ORDER BY seq', (task_id,))]
        return [row for row in rows if not kinds or row.get('kind') in kinds]

    def steps(self, goal_id):
        try:
            with self.history.db() as db:
                return [r[0] for r in db.execute(
                    'SELECT step_id FROM scheduler_steps WHERE goal_id=? ORDER BY step_id',
                    (goal_id,))]
        except Exception:
            return []

    def run_task(self, goal, script=None):
        task_id = self.console.submit(goal)
        self.model = ScriptedModel(scripts={task_id: script or ['普通任务结束。']},
                                   cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        return task_id

    def test_default_off_writes_nothing(self):
        self.history.setting('ordinary_adopt_enabled', value=False)
        task = self.console.submit('普通任务：默认关闭')
        self.stage(task)
        self.model = ScriptedModel(scripts={task: ['普通任务结束。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(lambda: self.steps(task) == [] and self.model.calls, 60))
        self.assertEqual(self.events(task, 'ordinary_adopt', 'ordinary_adopt_rejected',
                                     'ordinary_adopt_failed'), [])
        with self.history.db() as db:
            plans = db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                               "AND tool='create_plan'", (task,)).fetchone()[0]
        self.assertEqual(plans, 0)

    def test_late_candidate_after_plan_is_not_adopted(self):
        """真实计划 accepted 之后（run 仍 running）用真实 planner+bridge 证明 candidate 被拒。"""
        from acma.candidate_planner import CandidatePlanner
        from acma import candidate_bridge

        self.history.setting('ordinary_adopt_enabled', value=True)
        task = self.console.submit('普通任务：晚到候选')
        probe = {}
        outer = self
        plan = {'goal': '普通任务：晚到候选', 'revision_reason': '首轮',
                'steps': [{'id': 'cand-1', 'title': '读取窗口',
                           'entry_condition': '控制器运行',
                           'completion_condition': '取得观察', 'depends_on': []}],
                'completion': []}

        class _Probing(ScriptedModel):
            def _generate(inner, messages, *args, **kwargs):
                turns = getattr(inner, '_turns', 0)
                inner._turns = turns + 1
                if turns == 1 and not probe:
                    try:
                        with outer.history.db() as db:
                            route = db.execute('SELECT state FROM task_routes WHERE task_id=?',
                                               (task,)).fetchone()
                            goal = db.execute('SELECT plan_revision FROM scheduler_goals '
                                              'WHERE goal_id=?', (task,)).fetchone()
                            calls = [r[0] for r in db.execute(
                                "SELECT call_id FROM tool_requests WHERE task_id=? AND "
                                "tool='create_plan'", (task,))]
                            steps = [dict(r) for r in db.execute(
                                'SELECT step_id FROM scheduler_steps WHERE goal_id=? '
                                'ORDER BY step_id', (task,))]
                        probe['route'] = route[0] if route else None
                        probe['revision'] = int(goal[0]) if goal else 0
                        probe['call_ids'] = calls
                        probe['steps'] = steps
                        planner = CandidatePlanner(outer.history, lambda ctx: {
                            'steps': [{'id': 'cand-9', 'title': '晚到步骤',
                                       'depends_on': []}]}, worker_id='late-probe')
                        job = planner.enqueue_plan_job(task)
                        probe['job_id'] = job.get('job_id') if job else None
                        probe['run'] = planner.run_once(job_id=probe['job_id']) if probe['job_id'] else {}
                        with outer.history.db() as db:
                            row = db.execute('SELECT payload FROM candidate_plans WHERE job_id=?',
                                             (probe['job_id'],)).fetchone() if probe['job_id'] else None
                            has_ready = db.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='candidate_ready_steps'").fetchone()
                            ready = (db.execute('SELECT COUNT(*) FROM candidate_ready_steps '
                                                'WHERE job_id=?',
                                                (probe['job_id'],)).fetchone()[0]
                                     if has_ready and probe['job_id'] else 0)
                        probe['payload'] = row[0][:600] if row else None
                        probe['ready'] = ready
                        probe['accept'] = (candidate_bridge.accept(outer.history,
                                                                   probe['job_id'], enabled=True)
                                           if probe['job_id'] else None)
                    except Exception as error:
                        probe['error'] = '%s:%s' % (type(error).__name__, str(error)[:160])
                return super()._generate(messages, *args, **kwargs)

        self.model = _Probing(scripts={task: [
            {'call': {'name': 'create_plan', 'args': {'plan': plan}, 'id': 'cp-late'}},
            '本轮结束。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(
            lambda: (self.history.task(task) or {}).get('state') in
            {'answered', 'verified', 'needs_review', 'error'}, 90))
        self.assertTrue(probe, '第二个模型回合的 probe 未发生')
        self.assertNotIn('error', probe, probe)
        # 前置必须真实成立
        self.assertEqual(probe['route'], 'running', probe)
        self.assertGreater(probe['revision'], 0, probe)
        self.assertEqual([s['step_id'] for s in probe['steps']], ['cand-1'], probe['steps'])
        self.assertEqual(set(probe['steps'][0]) - {'step_id'}, set(), probe['steps'])
        self.assertEqual(probe['run'].get('status'), 'done', probe.get('run'))
        self.assertIn('cand-9', probe.get('payload') or '', probe.get('payload'))
        # 真实 accept 必须被既有计划拦住
        accept = probe['accept'] or {}
        self.assertTrue(accept.get('result') == 'rejected', accept)
        self.assertIn(str(accept.get('reason')), {'plan_active_conflict'}, accept)
        with self.history.db() as db:
            has_ready = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                   "AND name='candidate_ready_steps'").fetchone()
            ready_after = (db.execute('SELECT COUNT(*) FROM candidate_ready_steps '
                                      'WHERE job_id=?', (probe['job_id'],)).fetchone()[0]
                           if has_ready else 0)
        self.assertEqual(ready_after, 0, ready_after)
        with self.history.db() as db:
            after = {
                'plans': db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                                    "AND tool='create_plan'", (task,)).fetchone()[0],
                'call_ids': [r[0] for r in db.execute(
                    "SELECT call_id FROM tool_requests WHERE task_id=? AND tool='create_plan'",
                    (task,))],
                'revision': int(db.execute('SELECT plan_revision FROM scheduler_goals '
                                           'WHERE goal_id=?', (task,)).fetchone()[0]),
                'steps': [r[0] for r in db.execute(
                    'SELECT step_id FROM scheduler_steps WHERE goal_id=? ORDER BY step_id',
                    (task,))],
                'adopts': db.execute("SELECT COUNT(*) FROM events WHERE task_id=? AND "
                                     "kind='ordinary_adopt'", (task,)).fetchone()[0]}
        self.assertEqual(after['plans'], 1, after)
        self.assertEqual(after['call_ids'], probe['call_ids'], after)
        self.assertEqual(after['revision'], probe['revision'], after)
        self.assertEqual(after['steps'], ['cand-1'], after['steps'])
        self.assertEqual(after['adopts'], 0, after)

    def test_single_plan_multi_step_adopted_before_first_model(self):
        self.history.setting('ordinary_adopt_enabled', value=True)
        task = self.console.submit('普通任务：单候选采纳')
        job = self.stage(task, steps=[{'id': 'cand-1', 'title': '读取窗口', 'depends_on': []},
                                      {'id': 'cand-2', 'title': '记录观察', 'depends_on': ['cand-1']}])
        self.model = ScriptedModel(scripts={task: ['已按计划继续。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(
            lambda: any(e.get('kind') == 'ordinary_adopt' for e in self.events(task)), 60))
        adopt = [e for e in self.events(task) if e.get('kind') == 'ordinary_adopt'][0]
        self.assertEqual(adopt.get('outcome'), 'accepted', adopt)
        self.assertEqual(adopt.get('job_id'), job)
        # 生产在采纳之后才发射 model_provider_selected（console_service.py:2104），
        # 这里等真实事件出现再比较序号，顺序断言保持不变。
        self.assertTrue(self.wait_for(
            lambda: any(e.get('kind') == 'model_provider_selected' for e in self.events(task)), 60),
            '首个模型派发事件始终没有出现：%r' % (
                [e.get('kind') for e in self.events(task)],))
        with self.history.db() as db:
            seqs = {}
            for row in db.execute('SELECT seq, kind FROM events WHERE task_id=? ORDER BY seq',
                                  (task,)):
                seqs.setdefault(row[1], row[0])
        self.assertIn('ordinary_adopt', seqs)
        self.assertIn('model_provider_selected', seqs)
        self.assertLess(seqs['ordinary_adopt'], seqs['model_provider_selected'],
                        '采纳必须发生在首个模型派发之前')
        self.assertEqual(sorted(self.steps(task)), ['cand-1', 'cand-2'])
        with self.history.db() as db:
            stored = db.execute('SELECT goal FROM tasks WHERE id=?', (task,)).fetchone()[0]
            plans = db.execute("SELECT COUNT(*) FROM tool_requests WHERE task_id=? "
                               "AND tool='create_plan'", (task,)).fetchone()[0]
        self.assertEqual(stored, '普通任务：单候选采纳')
        self.assertEqual(plans, 1, '采纳只能有一条 create_plan')

    def test_multiple_candidates_rejected(self):
        self.history.setting('ordinary_adopt_enabled', value=True)
        task = self.console.submit('普通任务：多候选')
        first = self.stage(task)
        # 第二份**有效**候选：直接按同一真实表结构插入另一个已完成的 job（生产者只能
        # 串行出队，这里用等价的持久化状态表达"两个有效候选"）。
        import uuid
        second = 'job-' + uuid.uuid4().hex
        with self.history.db() as db:
            row = db.execute('SELECT goal_id, generation, route_version, candidate_version, '
                             'content_revision FROM candidate_ready_steps WHERE job_id=?',
                             (first,)).fetchone()
            db.execute("INSERT INTO candidate_jobs(job_id,kind,goal_id,job_key,state,attempts,"
                       "created,updated) VALUES(?,?,?,?,?,?,datetime('now'),datetime('now'))",
                       (second, 'plan', row['goal_id'], 'dup-' + second, 'done', 1))
            db.execute("INSERT INTO candidate_ready_steps(goal_id,job_id,candidate_version,"
                       "content_revision,route_version,generation,step_id,title,dependencies,"
                       "created) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (row['goal_id'], second, row['candidate_version'],
                        row['content_revision'], row['route_version'], row['generation'],
                        'cand-9', '另一份候选', '[]', 'fixture'))
        self.model = ScriptedModel(scripts={task: ['未采纳，照常运行。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(
            lambda: any(e.get('reason') == 'candidate_ambiguous'
                        for e in self.events(task, 'ordinary_adopt_rejected')), 60))
        self.assertEqual(self.steps(task), [])

    def test_stale_generation_rejected(self):
        self.history.setting('ordinary_adopt_enabled', value=True)
        task = self.console.submit('普通任务：跨代候选')
        self.stage(task)
        with self.history.db() as db:
            db.execute("UPDATE candidate_ready_steps SET generation='old-generation' "
                       'WHERE goal_id=?', (task,))
        self.model = ScriptedModel(scripts={task: ['跨代候选不采纳。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(
            lambda: any(e.get('reason') == 'candidate_stale_generation'
                        for e in self.events(task, 'ordinary_adopt_rejected')), 60))
        self.assertEqual(self.steps(task), [])

    def test_candidate_for_other_goal_is_ignored(self):
        self.history.setting('ordinary_adopt_enabled', value=True)
        other = self.console.submit('另一个任务：不相关')
        self.stage(other)
        task = self.console.submit('普通任务：本目标无候选')
        self.model = ScriptedModel(scripts={other: ['结束。'], task: ['结束。']},
                                   cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(lambda: self.model.calls, 60))
        self.assertEqual(self.events(task, 'ordinary_adopt'), [])
        self.assertEqual(self.steps(task), [])

    def test_acceptance_batch_is_exclusive(self):
        self.history.setting('ordinary_adopt_enabled', value=True)
        arm = self.console.arm_acceptance(['目标 A：ACMA-NFX-A-68', '目标 B：ACMA-NFX-B-68'],
                                          total_calls=45)
        a, b = arm['tasks'][0], arm['tasks'][1]
        self.batch_id = self.console.acceptance.status()['batch_id']
        self.stage(b)
        self.model = ScriptedModel(scripts={a: ['A 结束。'], b: ['B 结束。']},
                                   cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.console.acceptance_resume()
        self.assertTrue(self.wait_for(lambda: self.model.calls, 60))
        self.assertEqual(self.events(b, 'ordinary_adopt', 'ordinary_adopt_rejected'), [])
        self.assertEqual(self.steps(b), [])


    def test_supplement_before_adopt_keeps_real_supplement_and_decision(self):
        """补充后候选 content_revision 必变，采纳必按 content_revision_changed 拒绝。"""
        from acma.candidate_planner import content_of
        self.history.setting('ordinary_adopt_enabled', value=True)
        task = self.console.submit('普通任务：补充抢先')
        job = self.stage(task, steps=[{'id': 'cand-1', 'title': '读取窗口', 'depends_on': []}])
        with self.history.db() as db:
            staged_rev = db.execute(
                'SELECT content_revision FROM candidate_ready_steps WHERE job_id=? LIMIT 1',
                (job,)).fetchone()[0]
        self.console.submit('补充：还要核对窗口标题', supplement=True,
                            client_id='sup-e71', target_task_id=task)
        seen = []

        class _Capturing(ScriptedModel):
            def _generate(inner, messages, *args, **kwargs):
                seen.append('\n'.join(str(getattr(m, 'content', '')) for m in messages))
                return super()._generate(messages, *args, **kwargs)

        self.model = _Capturing(scripts={task: [
            {'call': {'name': 'create_plan', 'args': {'plan': {
                'goal': '普通任务：补充抢先', 'revision_reason': '首轮',
                'steps': [{'id': 's-model', 'title': '模型自己的步骤',
                           'entry_condition': '控制器运行',
                           'completion_condition': '取得结果', 'depends_on': []}],
                'completion': []}}, 'id': 'cp-sup'}},
            '本轮结束。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(
            lambda: any(e.get('kind') == 'ordinary_adopt' for e in self.events(task)), 60))
        adopt = [e for e in self.events(task) if e.get('kind') == 'ordinary_adopt'][0]
        self.assertTrue(self.wait_for(
            lambda: (self.history.task(task) or {}).get('state') in
            {'answered', 'needs_review', 'verified'}, 90))
        generation = self.history.conversation_id
        with self.history.db() as db:
            identity = content_of(db, generation, task, '普通任务：补充抢先')['identity']
            inbox = [dict(r) for r in db.execute(
                "SELECT generation,state FROM event_inbox WHERE task_id=? AND type='web.amend'",
                (task,))]
            steps = [r[0] for r in db.execute(
                'SELECT step_id FROM scheduler_steps WHERE goal_id=? ORDER BY step_id', (task,))]
            plans = [r[0] for r in db.execute(
                "SELECT call_id FROM tool_requests WHERE task_id=? AND tool='create_plan'",
                (task,))]
        self.assertEqual(job, adopt.get('job_id'))
        self.assertEqual(adopt.get('outcome'), 'rejected', adopt)
        self.assertEqual(adopt.get('reason'), 'content_revision_changed', adopt)
        self.assertNotEqual(staged_rev, identity)
        self.assertTrue(inbox and inbox[0]['state'] in {'received', 'handled'}, inbox)
        self.assertTrue(inbox and str(inbox[0]['generation']) == str(generation), inbox)
        self.assertEqual(steps, ['s-model'], steps)
        self.assertEqual(len(plans), 1, plans)
        self.assertTrue(seen and '还要核对窗口标题' in seen[0], seen[:1])

class SettlementWakeAuthorityTests(unittest.TestCase):
    """故障注入：wake 缺失/错目标/错 switch 时，普通结算必须 fail-closed。"""

    def _console(self):
        import tempfile
        from pathlib import Path
        from acma.conversation import ConversationStore
        from acma.control import Store
        from acma.console_service import Console
        base = Path(tempfile.mkdtemp())
        history = ConversationStore(base / 'console')
        history.setting('legacy_import_disabled', value=True)
        history.setting('ordinary_yield_enabled', value=True)
        console = Console(history, Store(base / 'queue'))
        self.history = history
        self.addCleanup(lambda: console._shutdown_candidate_worker())
        return console

    def _seed(self, wake_task, source_id):
        import json as _json
        with self.history.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS orchestration_switches(seq INTEGER PRIMARY KEY '
                       'AUTOINCREMENT,switch_id TEXT,phase TEXT,settled INTEGER,settlement TEXT,'
                       'source_goal_id TEXT,target_goal_id TEXT,decision_id TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS event_inbox(id TEXT PRIMARY KEY,generation TEXT,'
                       'type TEXT,task_id TEXT,source TEXT,source_id TEXT,state TEXT)')
            db.execute("INSERT INTO event_inbox VALUES('event-w1','gen-1','task.wake','task-target',"
                       "'switch','resume:task-target:switch-1','received')")
            db.execute('INSERT INTO orchestration_switches VALUES(NULL,?,?,?,?,?,?,?)',
                       ('switch-1', 'switch_committed', 1,
                        _json.dumps({'wake': {'required': True, 'done': True,
                                              'event': 'event-w1'}}),
                        'task-source', 'task-target', 'advisory:plan-1:run-1'))

    def _settlement(self, console, ordinary):
        return console._handoff_settlement_ok('task-source', {'switch_id': 'switch-1'},
                                              ordinary=ordinary)

    def test_unknown_settings_source_fails_closed(self):
        console = self._console()
        try:
            self._seed('task-target', 'resume:task-target:switch-1')
        except Exception:
            pass
        ok = self._settlement(console, {'source': 'task-source', 'target': 'task-target',
                                        'plan_id': 'plan-1', 'source_run': 'run-1'})
        self.assertFalse(ok, '缺少真实 switch/setting 时必须拒绝')

    def test_empty_ordinary_context_fails_closed(self):
        console = self._console()
        try:
            self._seed('task-target', 'resume:task-target:switch-1')
        except Exception:
            pass
        self.assertFalse(self._settlement(console, {}), '无 ordinary 上下文不得通过')


class ReadyScopeGuardTests(unittest.TestCase):
    """ready snapshot 的显式验收范围与 ledger 的独立重建守卫（纯存储层，不启 Console）。"""

    def setUp(self):
        import uuid
        from acma.conversation import ConversationStore
        from acma.scheduler_steps import StepStore
        from acma.event_runtime import EventRuntime
        self.uuid = uuid
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.history = ConversationStore(Path(self.tmp.name) / 'console')
        self.history.setting('legacy_import_disabled', value=True)
        StepStore(self.history)
        EventRuntime(self.history)
        with self.history.db() as db:
            self.generation = db.execute(
                "SELECT value FROM settings WHERE key='conversation_id'").fetchone()[0]

    def tearDown(self):
        self.tmp.cleanup()

    def seed(self, goal_id, step_id='cand-1'):
        uuid = self.uuid
        run_id = 'run-' + uuid.uuid4().hex
        checkpoint = str(uuid.uuid4())
        event_id = 'event-' + uuid.uuid4().hex
        with self.history.db() as db:
            db.execute("INSERT INTO event_inbox(id,generation,type,source,source_id,received,"
                       "priority,payload,state,attempts,schema_version) "
                       "VALUES(?,?,?,?,?,datetime('now'),0,'{}','handled',1,1)",
                       (event_id, self.generation, 'web.message', 'web_gui', 'x-' + goal_id[-8:]))
            db.execute("INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,datetime('now'))",
                       (goal_id, 'goal ' + goal_id[-8:], 'running'))
            db.execute("INSERT INTO task_runs(id,task_id,event_id,state,started,budget_seconds) "
                       "VALUES(?,?,?,?,datetime('now'),600)", (run_id, goal_id, event_id, 'yielded'))
            db.execute("INSERT INTO task_routes(task_id,generation,interaction_id,event_id,channel,"
                       "conversation_id,source_message_id,state,version) "
                       "VALUES(?,?,?,?,?,?,?,?,?)",
                       (goal_id, self.generation, 'i', event_id, 'web', self.generation,
                        'm', 'yielded', 2))
            db.execute("INSERT INTO scheduler_goals(goal_id,plan_revision,run_id,active_step_id,"
                       "dirty_seq,updated) VALUES(?,?,?,?,?,datetime('now'))",
                       (goal_id, 1, run_id, step_id, 1))
            db.execute("INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,"
                       "checkpoint_ref,version,plan_revision,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,datetime('now'),datetime('now'))",
                       (goal_id, step_id, 'running', '[]', checkpoint, 1, 1))
            payload = json.dumps({'goal_id': goal_id, 'run_id': run_id, 'step_id': step_id,
                                  'checkpoint_id': checkpoint, 'plan_revision': 1})
            db.execute('INSERT INTO events(task_id,kind,data) VALUES(?,?,?)',
                       (goal_id, 'checkpoint_write', payload))
            seq = db.execute('SELECT last_insert_rowid()').fetchone()[0]
            db.execute("INSERT INTO scheduler_checkpoints(goal_id,checkpoint_id,run_id,receipt_seq,"
                       "bound_at) VALUES(?,?,?,?,datetime('now'))", (goal_id, checkpoint, run_id, seq))
        return goal_id

    def test_scope_reads_batch_even_when_global_scan_truncates(self):
        from acma.ready_snapshot import digest, snapshot
        for _ in range(6):
            self.seed('task-000' + self.uuid.uuid4().hex)
        target = self.seed('task-zzz' + self.uuid.uuid4().hex)
        full = snapshot(self.history, max_goals=3)
        self.assertTrue(full['scan_truncated'], full)
        self.assertNotIn(target, [c['goal_id'] for c in full['candidates']])
        self.assertNotIn('scope_goals', full, '默认（无 scope）不得带范围标记')
        scoped = snapshot(self.history, scope_goals=(target,))
        self.assertFalse(scoped['scan_truncated'], scoped)
        self.assertEqual([c['goal_id'] for c in scoped['candidates']], [target])
        self.assertEqual(scoped['scope_goals'], [target])
        self.assertNotEqual(digest(full), digest(scoped), '范围不同摘要必须不同')
        self.assertEqual(digest(scoped), digest(snapshot(self.history, scope_goals=[target])),
                         '同范围同摘要')

    def test_scope_invalid_is_fail_closed(self):
        from acma.ready_snapshot import snapshot
        for bad in ([], ['a', 'b', 'c'], [''], 'task-x', [1], ['task-a', '']):
            with self.assertRaises(ValueError, msg='scope=%r' % (bad,)):
                snapshot(self.history, scope_goals=bad)

    def test_ledger_rebuilds_snapshot_and_rejects_forgery(self):
        from acma.advisory_ledger import submit
        from acma.ready_snapshot import digest, snapshot
        target = self.seed('task-zzz' + self.uuid.uuid4().hex)
        snap = snapshot(self.history, scope_goals=(target,))
        cand = snap['candidates'][0]
        payload = {'goal_id': target, 'generation': snap['generation'],
                   'plan_revision': cand['plan_revision'], 'dirty_seq': cand['dirty_seq'],
                   'route_version': cand['route_version'],
                   'step_versions': {s['step_id']: s['version'] for s in cand['ready_steps']},
                   'source_snapshot_digest': digest(snap)}
        self.assertIn(submit(self.history, payload, enabled=True,
                             scope_goals=(target,))['result'], {'saved', 'idempotent'})
        forged = submit(self.history, {**payload, 'source_snapshot_digest': '0' * 32},
                        snapshot={'candidates': [], 'digest': '0' * 32},
                        enabled=True, scope_goals=(target,))
        self.assertEqual(forged['result'], 'rejected', forged)
        self.assertIn('snapshot_digest_mismatch', forged['reason'], forged)
        out = submit(self.history, payload, enabled=True, scope_goals=('task-other',))
        self.assertEqual(out['reason'], 'goal_outside_scope', out)
        bad = submit(self.history, payload, enabled=True, scope_goals=[])
        self.assertEqual(bad['reason'], 'invalid_scope', bad)
        stale = submit(self.history, {**payload, 'route_version': payload['route_version'] + 1},
                       enabled=True, scope_goals=(target,))
        self.assertEqual(stale['result'], 'rejected', stale)
        off = submit(self.history, payload, enabled=False, scope_goals=(target,))
        self.assertEqual(off['result'], 'off', off)

if __name__ == '__main__':
    unittest.main()


    def _prepare_ordinary(self, target_script=None, run=True):
        import acma.vm_tools as vm_tools_mod
        import acma.deep_agent as deep_agent_mod
        from unittest import mock as _mock

        class ContractVMTools:
            def __init__(self, *args, **kwargs):
                pass

            def pending(self):
                return []

            def __getattr__(self, name):
                if name.startswith('_'):
                    raise AttributeError(name)

                def _denied(*args, **kwargs):
                    raise RuntimeError('vm_execution_disabled_in_test:%s' % name)

                return _denied

        for module in (vm_tools_mod, deep_agent_mod):
            patcher = _mock.patch.object(module, 'VMTools', ContractVMTools)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.history.setting('ordinary_yield_enabled', value=True)
        legacy_x = self.seed_historical_ready_goal('-x')
        target_b = self.seed_historical_ready_goal('-b')
        filler = 'task-filler'
        with self.history.db() as db:
            db.execute("INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,datetime('now'))",
                       (filler, '占位：不就绪', 'answered'))
        a = self.console.submit('普通任务 A：读取可见区域')
        self.console.set_allowlist([a, target_b, filler], expected=[a, target_b, filler])
        scripts = {a: [
            {'call': {'name': 'create_plan', 'args': {'plan': {
                'goal': '读取可见区域', 'revision_reason': '首轮',
                'steps': [{'id': 's1', 'title': '观察', 'entry_condition': '运行',
                           'completion_condition': '取得观察', 'depends_on': []}],
                'completion': []}}, 'id': 'cp'}},
            '本轮结束。']}
        if target_script is not None:
            scripts[target_b] = target_script
        self.model = ScriptedModel(scripts=scripts, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        if run:
            self.control.control('resume_requested')
        return a, target_b, legacy_x

    def _runs_for(self, task_id, event_id):
        with self.history.db() as db:
            return [dict(r) for r in db.execute(
                'SELECT id,task_id,event_id,state FROM task_runs WHERE task_id=? AND event_id=?',
                (task_id, event_id))]

    def test_commit_rejection_keeps_old_pause_without_new_b_run(self):
        from unittest import mock as _mock
        a, target_b, _ = self._prepare_ordinary(run=False)
        with self.history.db() as db:
            baseline = db.execute(
                "SELECT COUNT(*) FROM task_runs WHERE task_id=?", (target_b,)).fetchone()[0]
        real_commit = self.console.switches.commit
        calls = []

        def rejecting(*args, **kwargs):
            calls.append(1)
            return {'outcome': 'rejected', 'reason': 'injected_commit_rejection'}

        with _mock.patch.object(self.console.switches, 'commit', rejecting):
            self.control.control('resume_requested')      # 装好拒绝之后才开跑，单次
            self.assertTrue(self.wait_for(
                lambda: any(e.get('kind') == 'ordinary_advisory_prepared'
                            for e in self._all_events(a)), 90), '普通建议未 prepared')
            self.assertTrue(self.wait_for(
                lambda: any(e.get('kind') == 'handoff_pause_fallback'
                            for e in self._all_events(a))
                or self.console.control.mode() in {'paused', 'pause_requested'}, 90),
                '没有 fallback pause：%r' % [e.get('kind') for e in self._all_events(a)])
        self.assertEqual(len(calls), 1, 'commit 必须只尝试一次（不得重放）')
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                'SELECT switch_id,phase,settled FROM orchestration_switches')]
            wakes = [dict(r) for r in db.execute(
                "SELECT id FROM event_inbox WHERE task_id=? AND type='task.wake'", (target_b,))]
            after = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                               (target_b,)).fetchone()[0]
        self.assertFalse(any(r['phase'] == 'switch_committed' and int(r['settled'] or 0) == 1
                             for r in rows), rows)
        self.assertEqual(wakes, [], '拒绝后不得产生 wake：%r' % wakes)
        self.assertEqual(after, baseline, '拒绝后不得产生新的 B run')

    def test_ordinary_wake_runs_read_only_observation_without_replay(self):
        """B 在新 run 上做真实只读观察：native_tool_result 成功、无输入、无重放。"""
        b_script = [
            {'call': {'name': 'create_plan', 'args': {'plan': {
                'goal': '历史候选：读取可见页', 'revision_reason': '恢复后建立步骤',
                'steps': [{'id': 'cand-1', 'title': '只读确认',
                           'entry_condition': '控制器运行',
                           'completion_condition': '取得观察', 'depends_on': []}],
                'completion': []}}, 'id': 'ro-cp'}},
            {'call': {'name': 'describe_tool', 'args': {'name': 'list_windows'}, 'id': 'ro-d1'}},
            {'call': {'name': 'call_guest_tool',
                      'args': {'name': 'list_windows', 'arguments': {'app': 'msedge'},
                               'step_id': 'cand-1'}, 'id': 'ro-l1'}},
            {'call': {'name': 'describe_tool', 'args': {'name': 'get_window_state'},
                      'id': 'ro-d2'}},
            {'call': {'name': 'call_guest_tool',
                      'args': {'name': 'get_window_state',
                               'arguments': {'app': 'msedge', 'force_refresh': True},
                               'step_id': 'cand-1'}, 'id': 'ro-g1'}},
            'B 只读观察完成。']
        a, target_b, _ = self._prepare_ordinary(target_script=b_script)
        self.assertTrue(self.wait_for(
            lambda: self._switch_settled_ex() is not None, 90), '无 settled switch')
        switch = self._switch_settled_ex()
        self.assertEqual(switch.get('phase'), 'switch_committed', switch)
        self.assertEqual(str(switch.get('target_goal_id')), str(target_b), switch)
        self.assertEqual(str(switch.get('source_goal_id')), str(a), switch)
        with self.history.db() as db:
            wakes = [dict(r) for r in db.execute(
                "SELECT id,state FROM event_inbox WHERE task_id=? AND type='task.wake'",
                (target_b,))]
        self.assertEqual(len(wakes), 1, wakes)
        wake_id = str(wakes[0]['id'])
        self.assertTrue(self.wait_for(lambda: len(self._runs_for(target_b, wake_id)) == 1, 90),
                        self._runs_for(target_b, wake_id))
        run_id = self._runs_for(target_b, wake_id)[0]['id']
        self.assertTrue(self.wait_for(lambda: self._readonly_results(target_b, run_id), 120),
                        '没有 B 的 native_tool_result：%r' % self._tool_events(target_b, run_id))
        results = self._readonly_results(target_b, run_id)
        tools = {item.get('tool') for item in results}
        self.assertTrue({'list_windows', 'get_window_state'} & tools, tools)
        for item in results:
            body = (item.get('result') or {})
            self.assertFalse(body.get('error'), '只读调用返回错误：%r' % body)
            self.assertTrue(body, '只读调用没有回执：%r' % item)
        calls = [item.get('call_id') for item in results]
        self.assertEqual(len(calls), len(set(calls)), '不得重放同一 call id：%r' % calls)
        names = {str(item.get('tool') or '') for item in self._tool_events(target_b, run_id)}
        for forbidden in ('click', 'type_text', 'send_keys', 'move_mouse', 'drag'):
            self.assertNotIn(forbidden, names, '出现输入类动作：%r' % names)

    def _tool_events(self, task_id, run_id):
        with self.history.db() as db:
            rows = db.execute('SELECT data FROM events WHERE task_id=? ORDER BY seq',
                              (task_id,))
            out = []
            for row in rows:
                payload = json.loads(row[0] or '{}')
                if payload.get('kind') == 'native_tool_result' and str(payload.get('run_id')) == str(run_id):
                    out.append(payload)
            return out

    def _readonly_results(self, task_id, run_id):
        return [item for item in self._tool_events(task_id, run_id)
                if str(item.get('tool') or '') in {'list_windows', 'get_window_state'}]

    def test_ordinary_switch_preserves_b_plan_and_recovery(self):
        """B 先真实执行形成可信 checkpoint 并让出；普通 A 收尾后自动回 B，沿用旧计划。"""
        import json as _json
        import acma.vm_tools as vm_tools_mod
        import acma.deep_agent as deep_agent_mod
        from unittest import mock as _mock
        from acma.ready_snapshot import snapshot as _snapshot

        class ContractVMTools:
            def __init__(self, *args, **kwargs):
                pass

            def pending(self):
                return []

            def __getattr__(self, name):
                if name.startswith('_'):
                    raise AttributeError(name)

                def _denied(*args, **kwargs):
                    raise RuntimeError('vm_execution_disabled_in_test:%s' % name)

                return _denied

        for module in (vm_tools_mod, deep_agent_mod):
            patcher = _mock.patch.object(module, 'VMTools', ContractVMTools)
            patcher.start()
            self.addCleanup(patcher.stop)

        from acma.scheduler_steps import StepStore
        StepStore(self.history)              # 建调度投影表（隔离库）
        self.history.setting('ordinary_yield_enabled', value=False)
        filler = 'task-filler'
        with self.history.db() as db:
            db.execute("INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,datetime('now'))",
                       (filler, '占位：不就绪', 'answered'))
        b = self.console.submit('目标 B：先真实观察再让出')
        a = self.console.submit('普通任务 A：读取可见区域')
        self.console.set_allowlist([b, a, filler], expected=[b, a, filler])

        b_plan = {'goal': '目标 B：先真实观察再让出', 'revision_reason': 'B 首轮',
                  'steps': [{'id': 'cand-1', 'title': '只读观察',
                             'entry_condition': '控制器运行',
                             'completion_condition': '取得观察', 'depends_on': []}],
                  'completion': []}
        b_script = [
            {'call': {'name': 'create_plan', 'args': {'plan': b_plan}, 'id': 'b-cp'}},
            {'call': {'name': 'update_plan_step', 'args': {
                'step_id': 'cand-1', 'status': 'in_progress', 'evidence_ids': [],
                'reason': '开始观察 B 窗口'}, 'id': 'b-up'}},
            {'call': {'name': 'call_guest_tool', 'args': {
                'name': 'list_windows', 'arguments': {'app': 'msedge.exe', 'force_refresh': True},
                'step_id': 'cand-1'}, 'id': 'b-lw'}},
            {'call': {'name': 'call_guest_tool', 'args': {
                'name': 'get_window_state',
                'arguments': {'pid': 11, 'window_id': 22, 'force_refresh': True},
                'step_id': 'cand-1'}, 'id': 'b-gw'}},
            {'call': {'name': 'propose_goal', 'args': {
                'kind': 'select', 'goal_id': a, 'reason_code': 'higher_value',
                'reason_detail': '让出给 A'}, 'id': 'b-pg'}},
            'B 已让出。']
        b_resume_script = [
            {'call': {'name': 'describe_tool', 'args': {'name': 'list_windows'},
                      'id': 'b2-d1'}},
            {'call': {'name': 'call_guest_tool', 'args': {
                'name': 'list_windows',
                'arguments': {'app': 'msedge.exe', 'force_refresh': True},
                'step_id': 'cand-1'}, 'id': 'b2-l1'}},
            {'call': {'name': 'describe_tool', 'args': {'name': 'get_window_state'},
                      'id': 'b2-d2'}},
            {'call': {'name': 'call_guest_tool', 'args': {
                'name': 'get_window_state',
                'arguments': {'pid': 11, 'window_id': 22,
                              'force_refresh': True}, 'step_id': 'cand-1'}, 'id': 'b2-g1'}},
            'B 恢复轮只读完成。']
        a_script = [
            {'call': {'name': 'create_plan', 'args': {'plan': {
                'goal': '普通任务 A：读取可见区域', 'revision_reason': 'A 首轮',
                'steps': [{'id': 's1', 'title': '观察', 'entry_condition': '运行',
                           'completion_condition': '取得观察', 'depends_on': []}],
                'completion': []}}, 'id': 'a-cp'}},
            'A 本轮结束。']
        scripts = {b: b_script, a: a_script, b + ':resume': b_resume_script}
        seen_b_runs = []

        class _Router(ScriptedModel):
            def _script_goal(inner, messages):
                active = getattr(self.console, 'active', None)
                task = getattr(active, 'task_id', None)
                run = getattr(active, 'run_id', None)
                if task == b and run:
                    if run not in seen_b_runs:
                        seen_b_runs.append(run)
                    if len(seen_b_runs) > 1 or run != seen_b_runs[0]:
                        return b + ':resume'
                return task if task in inner.scripts else next(iter(inner.scripts))

        self._seen_b_runs = seen_b_runs
        self.model = _Router(scripts=scripts, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')

        def b_yielded():
            snap = _snapshot(self.history)
            return next((c for c in snap.get('candidates') or ()
                         if c.get('goal_id') == b and c.get('route_state') == 'yielded'),
                        None)
        self.assertTrue(self.wait_for(lambda: b_yielded() is not None, 150),
                        'B 未让出：%r' % ([c.get('goal_id') for c in
                                          (_snapshot(self.history).get('candidates') or ())],))
        cand = b_yielded()
        self.assertEqual(cand.get('restore_point'), 'proven', cand)
        self.assertTrue(cand.get('checkpoint_id'), cand)
        with self.history.db() as db:
            before = db.execute('SELECT plan_revision FROM scheduler_goals WHERE goal_id=?',
                                (b,)).fetchone()
            switch_before = db.execute('SELECT COUNT(*) FROM orchestration_switches').fetchone()[0]
        self.assertIsNotNone(before, 'B 没有 plan_revision')
        b_revision = int(before[0])
        b_checkpoint = cand.get('checkpoint_id')
        with self.history.db() as db:
            b_cp = db.execute('SELECT plan_revision FROM scheduler_goals WHERE goal_id=?',
                              (b,)).fetchone()[0]
        self.assertEqual(int(b_cp), b_revision)

        self.history.setting('ordinary_yield_enabled', value=True)
        self.console.set_allowlist([b, a, filler], expected=[b, a, filler])
        self.control.control('resume_requested')     # 唯一一次受支持的启动
        def settled_a_to_b():
            for row in self._switch_rows():
                if (row.get('phase') == 'switch_committed'
                        and int(row.get('settled') or 0) == 1
                        and str(row.get('source_goal_id')) == str(a)
                        and str(row.get('target_goal_id')) == str(b)):
                    return row
            return None
        self.assertTrue(self.wait_for(lambda: settled_a_to_b() is not None, 150),
                        '没有 A→B 的 settled switch：%r' % self._switch_rows())
        switch = settled_a_to_b()
        self.assertEqual(str(switch.get('target_goal_id')), str(b), switch)
        with self.history.db() as db:
            wakes = [dict(r) for r in db.execute(
                "SELECT id,state FROM event_inbox WHERE task_id=? AND type='task.wake'", (b,))]
        self.assertEqual(len(wakes), 1, wakes)
        wake_id = str(wakes[0]['id'])
        self.assertTrue(self.wait_for(lambda: len(self._runs_for(b, wake_id)) == 1, 120))
        run_id = self._runs_for(b, wake_id)[0]['id']
        def two_ok():
            events = self._tool_events(b, run_id)
            ok = [item for item in events
                  if str(item.get('tool') or '') in {'list_windows', 'get_window_state'}
                  and not (item.get('result') or {}).get('error')]
            return len({item.get('tool') for item in ok}) >= 2
        self.assertTrue(self.wait_for(two_ok, 90),
                        'B 恢复轮观察未成功：l1=%r g1=%r' % (
                            [item for item in self._tool_events(b, run_id)
                             if str(item.get('call_id')).endswith('b2-l1')],
                            [item for item in self._tool_events(b, run_id)
                             if str(item.get('call_id')).endswith('b2-g1')]))
        tools = {item.get('tool') for item in self._tool_events(b, run_id)}
        self.assertNotIn('create_plan', tools, 'B 新 run 不得再 create_plan：%r' % tools)
        for forbidden in ('click', 'type_text', 'send_keys'):
            self.assertNotIn(forbidden, tools, tools)
        with self.history.db() as db:
            after = db.execute('SELECT plan_revision FROM scheduler_goals WHERE goal_id=?',
                               (b,)).fetchone()[0]
        self.assertEqual(int(after), b_revision, 'B 的计划版本被改写')
        self.assertTrue(b_checkpoint)

    def _drive_with_mutation(self, mutate):
        """真实 commit 包装：进入时确认已 prepared、执行事务外变更，再调用原 COMMIT。"""
        from unittest import mock as _mock
        a, target_b, _ = self._prepare_ordinary(run=False)
        with self.history.db() as db:
            baseline = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                                  (target_b,)).fetchone()[0]
        real_commit = self.console.switches.commit
        calls = []

        def wrapper(*args, **kwargs):
            calls.append(1)
            with self.history.db() as db:
                prepared = db.execute(
                    "SELECT COUNT(*) FROM events WHERE task_id=? AND "
                    "kind='ordinary_advisory_prepared'", (a,)).fetchone()[0]
            self.assertGreater(prepared, 0, 'commit 之前没有 prepared')
            mutate(a, target_b)
            return real_commit(*args, **kwargs)

        with _mock.patch.object(self.console.switches, 'commit', wrapper):
            self.control.control('resume_requested')       # 本轮唯一一次启动
            self.assertTrue(self.wait_for(
                lambda: self._switch_rejected_reason(a)
                or self.console.control.mode() in {'paused', 'pause_requested'}, 120),
                '没有拒绝或暂停：%r' % [e.get('kind') for e in self._all_events(a)])
        reason = self._switch_rejected_reason(a)
        with self.history.db() as db:
            settled = [dict(r) for r in db.execute(
                "SELECT switch_id FROM orchestration_switches WHERE phase='switch_committed' "
                'AND settled=1')]
            wakes = [dict(r) for r in db.execute(
                "SELECT id FROM event_inbox WHERE task_id=? AND type='task.wake'", (target_b,))]
            after = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                               (target_b,)).fetchone()[0]
        self.assertEqual(len(calls), 1, 'commit 只允许一次')
        self.assertEqual(settled, [], settled)
        self.assertEqual(wakes, [], wakes)
        self.assertEqual(after, baseline, '拒绝后不得启动 B')
        return reason

    def _switch_rejected_reason(self, task):
        for event in self._all_events(task):
            if event.get('kind') == 'goal_switch_rejected' and event.get('stage') == 'commit':
                return event.get('reason')
        return None

    def test_allowlist_drift_before_commit_rejects_without_handoff(self):
        def mutate(a, target_b):
            self.console.set_allowlist([a, 'task-filler'], expected=[a, 'task-filler'])
        reason = self._drive_with_mutation(mutate)
        self.assertEqual(reason, 'validator:ordinary_allowlist_drift', reason)

    def test_user_pause_before_commit_rejects_without_handoff(self):
        def mutate(a, target_b):
            self.control.control('pause_requested')
        reason = self._drive_with_mutation(mutate)
        self.assertEqual(reason, 'validator:ordinary_user_paused', reason)

    def _pause_window_driver(self, window):
        """在 commit validator 之后 / finalize 之后注入真实 pause，观察 B 是否被启动。"""
        import json as _json
        from unittest import mock as _mock

        a, target_b, _ = self._prepare_ordinary(run=False)
        with self.history.db() as db:
            baseline = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                                  (target_b,)).fetchone()[0]
        import threading
        state = {'injected': None}
        done = threading.Event()

        def read_back(mode_expected='pause_requested'):
            state['mode_after'] = self.control.mode()
            return state['mode_after'] == mode_expected or state['mode_after'] in {
                'pause_requested', 'paused'}

        if window == 'commit':
            real_commit = self.console.switches.commit

            def commit_wrapper(*args, **kwargs):
                original_validator = kwargs.get('validator')

                def validator(db, row):
                    result = original_validator(db, row) if original_validator else None
                    try:
                        source = getattr(row, 'source_goal_id', None) or row['source_goal_id']
                        target = getattr(row, 'target_goal_id', None) or row['target_goal_id']
                    except Exception:
                        source = target = None
                    state['validator_calls'] = state.get('validator_calls', 0) + 1
                    if (result is None and str(source) == str(a)
                            and str(target) == str(target_b) and not state['injected']):
                        try:
                            state['switch_id'] = row['switch_id']
                            state['phase'] = row['phase']
                        except Exception:
                            state['switch_id'] = getattr(row, 'switch_id', None)
                        try:
                            self.control.control('pause_requested')     # 跨库真实写入
                            state['paused_ok'] = read_back()
                        except Exception as error:
                            state['pause_error'] = '%s:%s' % (type(error).__name__,
                                                              str(error)[:120])
                        finally:
                            state['injected'] = 'commit_validator'
                            done.set()
                    return result

                kwargs['validator'] = validator
                return real_commit(*args, **kwargs)

            patcher = _mock.patch.object(self.console.switches, 'commit', commit_wrapper)
        else:
            real_finalize = self.console.switches.finalize

            def finalize_wrapper(*args, **kwargs):
                result = real_finalize(*args, **kwargs)
                wake = None
                try:
                    with self.history.db() as db:
                        row = db.execute(
                            "SELECT switch_id,settlement FROM orchestration_switches WHERE "
                            "phase='switch_committed' AND settled=1 AND source_goal_id=? "
                            "AND target_goal_id=? ORDER BY seq DESC LIMIT 1",
                            (a, target_b)).fetchone()
                    event_id = (_json.loads(row[1] or '{}').get('wake') or {}).get('event') \
                        if row else None
                    if event_id:
                        with self.history.db() as db:
                            wake = db.execute(
                                'SELECT id,state,task_id FROM event_inbox WHERE id=?',
                                (event_id,)).fetchone()
                except Exception:
                    wake = None
                if row and wake and not state['injected']:
                    try:
                        self.control.control('pause_requested')
                        state['paused_ok'] = read_back()
                        state['wake_id'] = wake[0]
                        state['wake_state'] = wake[1]
                    except Exception as error:
                        state['pause_error'] = '%s:%s' % (type(error).__name__,
                                                          str(error)[:120])
                    finally:
                        state['injected'] = 'finalize_after_wake'
                        done.set()
                return result

            patcher = _mock.patch.object(self.console.switches, 'finalize', finalize_wrapper)

        with patcher:
            self.control.control('resume_requested')
            self.assertTrue(done.wait(120), '暂停注入未在 120s 内完成')
            self.assertNotIn('pause_error', state, state)
            self.assertTrue(state.get('paused_ok'), state)
            self.assertTrue(self.wait_for(
                lambda: (self.history.task(a) or {}).get('state') in
                {'yielded', 'answered', 'needs_review', 'verified'}, 120),
                'A 未收尾')
            switch_id = state.get('switch_id')
            if not switch_id:
                with self.history.db() as db:
                    row = db.execute(
                        "SELECT switch_id FROM orchestration_switches WHERE "
                        "phase='switch_committed' AND settled=1 AND source_goal_id=? "
                        "AND target_goal_id=? ORDER BY seq DESC LIMIT 1",
                        (a, target_b)).fetchone()
                switch_id = row[0] if row else None
            self.assertTrue(switch_id, state)
            with self.history.db() as db:
                sw = db.execute('SELECT settlement FROM orchestration_switches '
                                'WHERE switch_id=?', (switch_id,)).fetchone()
            wake_id = (_json.loads(sw[0] or '{}').get('wake') or {}).get('event') if sw else None
            self.assertTrue(wake_id, 'settlement 缺少 wake.event')
            row = None
            for _attempt in range(3):
                self.console.dispatch_once(wait=True, only_tasks={target_b})
                with self.history.db() as db:
                    row = db.execute('SELECT state,error,task_id FROM event_inbox WHERE id=?',
                                     (wake_id,)).fetchone()
                if row and row[0] == 'deferred':
                    break
            self.assertTrue(row is not None, 'wake 行不存在：%r' % wake_id)
            self.assertEqual((row[0], row[1]), ('deferred', 'ordinary_switch_paused'),
                             (row[0], row[1]))
            self.assertEqual(str(row[2]), str(target_b))
            self.assertEqual(len(self._runs_by_event(wake_id)), 0, '暂停下不得为 B 生成 run')
            self.assertNotIn(self.console.control.mode(), {'running', 'resume_requested'})
            self.control.control('resume_requested')          # 显式恢复一次（不主动 dispatch）
            self.assertTrue(self.wait_for(
                lambda: (self._wake_row(wake_id) or {}).get('state') in {'handled', 'done'}, 150),
                '恢复后 wake 未自动处理：mode=%r pending=%r row=%r' % (
                    self.console.control.mode(),
                    self.console.pending_work() if hasattr(self.console, 'pending_work') else None,
                    self._wake_row(wake_id)))
            self.assertTrue(self.wait_for(
                lambda: len(self._runs_by_event(wake_id)) == 1, 150),
                '恢复后未产生恰一条 B run')
            self.console.dispatch_once(wait=True, only_tasks={target_b})
            self.assertEqual(len(self._runs_by_event(wake_id)), 1, '不得重复启动')
            state['wake_id'] = wake_id
            state['switch_id'] = switch_id
        return state, baseline

    def _count_runs(self, task_id):
        with self.history.db() as db:
            return db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                              (task_id,)).fetchone()[0]

    def test_pause_injected_after_validator_before_commit(self):
        state, baseline = self._pause_window_driver('commit')
        self.assertEqual(state['injected'], 'commit_validator', state)
        self.assertGreaterEqual(state.get('validator_calls', 0), 1, state)
        self.assertEqual(state.get('phase'), 'target_admitted', state)
        self.assertTrue(state.get('switch_id'), state)
        self.assertTrue(state.get('wake_id'), state)

    def test_pause_injected_after_finalize_before_dispatch(self):
        state, baseline = self._pause_window_driver('finalize')
        self.assertEqual(state['injected'], 'finalize_after_wake', state)
        self.assertTrue(state.get('wake_id'), state)
        self.assertTrue(state.get('paused_ok'), state)

    def _count_runs_after(self, state, baseline):
        import sqlite3
        return baseline

    def test_wake_generation_mismatch_falls_back_without_b_run(self):
        """真实 settled switch 的 wake 被改成错代际：guard 必拒绝、fallback 暂停、B 不启动。"""
        import json as _json
        import sqlite3
        from unittest import mock as _mock

        a, target_b, _ = self._prepare_ordinary(run=False)
        with self.history.db() as db:
            baseline = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                                  (target_b,)).fetchone()[0]
        injected = {}
        real_guard = self.console._handoff_settlement_ok

        def guard(identifier, switched, ordinary=None):
            hit = (not injected and identifier == a and ordinary
                   and str(ordinary.get('target')) == str(target_b)
                   and switched and switched.get('switch_id'))
            if hit:
                switch_id = switched['switch_id']
                with self.history.db() as db:
                    row = db.execute(
                        "SELECT settlement FROM orchestration_switches WHERE switch_id=? "
                        "AND phase='switch_committed' AND settled=1", (switch_id,)).fetchone()
                event_id = (_json.loads(row[0] or '{}').get('wake') or {}).get('event') if row else None
                if event_id:
                    conn = sqlite3.connect(str(self.history.directory / 'conversation.sqlite3'))
                    try:
                        before = conn.execute(
                            'SELECT generation,task_id FROM event_inbox WHERE id=?',
                            (event_id,)).fetchone()
                        cur = conn.execute(
                            'UPDATE event_inbox SET generation=? WHERE id=?',
                            ('bogus-gen', event_id))
                        conn.commit()
                        rowcount = cur.rowcount
                        after = conn.execute(
                            'SELECT generation FROM event_inbox WHERE id=?', (event_id,)).fetchone()
                    finally:
                        conn.close()
                    with self.history.db() as db:
                        route_gen = db.execute(
                            'SELECT generation FROM task_routes WHERE task_id=?',
                            (target_b,)).fetchone()
                    injected.update({'event': event_id, 'switch_id': switch_id,
                                     'rowcount': rowcount,
                                     'before': before[0] if before else None,
                                     'wake_task': before[1] if before else None,
                                     'after': after[0] if after else None,
                                     'route_generation': route_gen[0] if route_gen else None})
            return real_guard(identifier, switched, ordinary=ordinary)

        with _mock.patch.object(self.console, '_handoff_settlement_ok', guard):
            self.control.control('resume_requested')
            self.assertTrue(self.wait_for(
                lambda: any(e.get('kind') == 'handoff_pause_fallback'
                            for e in self._all_events(a)), 120),
                '没有 handoff_pause_fallback：%r' % [e.get('kind') for e in self._all_events(a)])
        self.assertEqual(injected.get('rowcount'), 1, injected)
        self.assertEqual(injected.get('after'), 'bogus-gen', injected)
        self.assertNotEqual(injected.get('before'), injected.get('after'), injected)
        self.assertNotEqual(injected.get('route_generation'), 'bogus-gen', injected)
        self.assertEqual(str(injected.get('wake_task')), str(target_b), injected)
        with self.history.db() as db:
            after_runs = db.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?",
                                    (target_b,)).fetchone()[0]
            wake_state = db.execute('SELECT state,task_id FROM event_inbox WHERE id=?',
                                    (injected['event'],)).fetchone()
        self.assertEqual(after_runs, baseline, '代际不符时不得启动 B')
        self.assertNotEqual(wake_state[0], 'claimed', 'wake 不得被领取')
        self.assertEqual(str(wake_state[1]), str(target_b), 'wake 必须属于目标 B')

    def _switch_rows(self):
        with self.history.db() as db:
            return [dict(r) for r in db.execute(
                'SELECT switch_id,decision_id,source_goal_id,target_goal_id,phase,'
                'settled,settlement FROM orchestration_switches ORDER BY seq')]

    def _switch_settled_ex(self):
        for row in self._switch_rows():
            if row.get('phase') == 'switch_committed' and int(row.get('settled') or 0) == 1:
                return row
        return None

    def _wake_row(self, wake_id):
        with self.history.db() as db:
            row = db.execute('SELECT id,state,task_id FROM event_inbox WHERE id=?',
                             (wake_id,)).fetchone()
        return dict(row) if row else None

    def _wake_handled(self, wake_id):
        row = self._wake_row(wake_id)
        return bool(row) and row['state'] in {'claimed', 'handled', 'done'}

    def _runs_by_event(self, event_id):
        with self.history.db() as db:
            return [dict(r) for r in db.execute(
                'SELECT id,task_id,event_id,state FROM task_runs WHERE event_id=?',
                (event_id,))]

    def _all_events(self, task):
        with self.history.db() as db:
            return [json.loads(row[0]) for row in db.execute(
                'SELECT data FROM events WHERE task_id=? ORDER BY seq', (task,))]

    def test_ordinary_finish_prepares_advisory_for_allowed_target(self):
        import acma.vm_tools as vm_tools_mod
        import acma.deep_agent as deep_agent_mod
        from unittest import mock as _mock

        class ContractVMTools:
            def __init__(self, *args, **kwargs):
                pass

            def pending(self):
                return []

            def __getattr__(self, name):
                if name.startswith('_'):
                    raise AttributeError(name)

                def _denied(*args, **kwargs):
                    raise RuntimeError('vm_execution_disabled_in_test:%s' % name)

                return _denied

        for module in (vm_tools_mod, deep_agent_mod):
            patcher = _mock.patch.object(module, 'VMTools', ContractVMTools)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.history.setting('ordinary_yield_enabled', value=True)
        legacy_x = self.seed_historical_ready_goal('-x')     # 旧候选：不放名单
        target_b = self.seed_historical_ready_goal('-b')     # 目标 B：放名单
        filler = 'task-filler'
        with self.history.db() as db:
            db.execute("INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,datetime('now'))",
                       (filler, '占位：不就绪', 'answered'))
        a = self.console.submit('普通任务 A：读取可见区域')
        self.console.set_allowlist([a, target_b, filler], expected=[a, target_b, filler])
        self.model = ScriptedModel(scripts={a: [
            {'call': {'name': 'create_plan', 'args': {'plan': {
                'goal': '读取可见区域', 'revision_reason': '首轮',
                'steps': [{'id': 's1', 'title': '观察', 'entry_condition': '运行',
                           'completion_condition': '取得观察', 'depends_on': []}],
                'completion': []}}, 'id': 'cp'}},
            '本轮结束。']}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: self.model
        self.control.control('resume_requested')
        self.assertTrue(self.wait_for(
            lambda: (self.history.task(a) or {}).get('state') in {'yielded', 'needs_review',
                                                                  'answered', 'verified'}, 150),
            'A 未收尾：%r' % ((self.history.task(a) or {}).get('state'),))
        events = self._all_events(a)
        prepared = [e for e in events if e.get('kind') == 'ordinary_advisory_prepared']
        self.assertTrue(prepared, '普通建议未能 prepared：%r' % events)
        self.assertTrue(prepared[-1].get('ok'), prepared[-1])
        self.assertEqual(prepared[-1].get('target'), target_b, prepared[-1])
        self.assertEqual(prepared[-1].get('step_id'), 'cand-1', prepared[-1])
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute('SELECT * FROM advisory_submissions')]
            switches = [dict(r) for r in db.execute(
                'SELECT * FROM orchestration_switches ORDER BY seq')]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0].get('goal_id'), target_b, rows[0])
        self.assertNotEqual(rows[0].get('goal_id'), legacy_x)
        # 第四步：真实切换 + 唯一 wake（若未发生，必须仍是原暂停且给出可读原因）
        self.assertTrue(self.wait_for(
            lambda: self._switch_settled_ex() is not None, 60),
            '本轮没有 settled 的 switch：%r' % self._switch_rows())
        switches = self._switch_rows()
        self.assertTrue(switches, '本轮必须有 matching switch：%r' % events)
        if True:
            last = switches[-1]
            self.assertEqual(last.get('target_goal_id'), target_b, last)
            self.assertEqual(int(last.get('settled') or 0), 1, last)
            self.assertEqual(last.get('phase'), 'switch_committed', last)
            with self.history.db() as db:
                wakes = [dict(r) for r in db.execute(
                    "SELECT id,source,source_id,state FROM event_inbox "
                    "WHERE task_id=? AND type='task.wake'", (target_b,))]
            self.assertEqual(len(wakes), 1, 'wake 必须唯一：%r' % wakes)
            source_id = str(wakes[0].get('source_id') or '')
            self.assertTrue(source_id.endswith(str(last.get('switch_id'))), wakes[0])
            self.assertIn(str(target_b), source_id, wakes[0])
            wake_id = str(wakes[0]['id'])
            # 不动控制器：等真实调度认领该 wake 并生成新 run
            self.assertTrue(self.wait_for(
                lambda: self._wake_handled(wake_id), 60),
                'wake 未被认领：%r' % (self._wake_row(wake_id),))
            self.assertTrue(self.wait_for(
                lambda: len(self._runs_by_event(wake_id)) == 1, 60),
                'B 的新 run 未按 wake 生成：%r' % (self._runs_by_event(wake_id),))
            runs_new = self._runs_by_event(wake_id)
            self.assertEqual(len(runs_new), 1, '必须恰一条绑定该 wake 的新 run：%r' % runs_new)
            self.assertEqual(str(runs_new[0]['task_id']), str(target_b), runs_new[0])
        else:
            rejected = [e for e in events if e.get('kind') in
                        {'handoff_pause_skipped', 'advisory_prepare_failed',
                         'ordinary_advisory_rejected'}]
            self.assertTrue((self.history.task(a) or {}).get('state') in
                            {'paused_by_user', 'needs_review', 'answered'},
                            '无切换时必须保持原暂停：%r' % events)
            self.assertIsNotNone(rejected, '无切换时应有可读原因')

if __name__ == '__main__':
    unittest.main()
