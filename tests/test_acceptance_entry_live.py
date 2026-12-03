"""同一运行实例的受保护验收入口（路线 B）：只跑两个目标、共享 8 次/300 秒。

全程隔离：临时账本 + 临时控制队列 + TestClient（不 start_worker，不起调度线程），
不接触客户机、正式库与真实模型。
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

from fastapi.testclient import TestClient  # noqa: E402

from acma.console_service import Console, create_app  # noqa: E402
from acma.conversation import ConversationStore  # noqa: E402
from acma.control import Store  # noqa: E402
from samg_web_runner import coordinate_goals, web_goals  # noqa: E402


class LiveEntryTests(unittest.TestCase):
    def test_coordinate_token_injection_requires_coordinate_fixture_opt_in(self):
        self.control.set_mode('paused')
        b_window = {'pid': 10804, 'window_id': 1770232}
        for goals, fixture in ((coordinate_goals(), False), (web_goals(), True)):
            with self.subTest(fixture=fixture):
                response = self.client.post('/api/acceptance/arm', json={
                    'goals': goals, 'samg4_fixture': fixture,
                    'coordinate_token_injection': b_window})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertFalse(self.console.acceptance.status()['active'])

    def test_coordinate_token_injection_is_bound_to_the_armed_batch(self):
        self.control.set_mode('paused')
        b_window = {'pid': 10804, 'window_id': 1770232}
        response = self.client.post('/api/acceptance/arm', json={
            'goals': coordinate_goals(), 'samg4_fixture': True,
            'coordinate_token_injection': b_window})
        self.assertEqual(response.status_code, 200, response.text)
        armed = response.json()
        binding = self.console._active_samg4_binding(armed['tasks'][1])
        self.assertEqual(binding['batch_id'], armed['samg4_fixture']['batch_id'])
        self.assertEqual(binding['goal_b'], armed['tasks'][1])
        self.assertEqual(binding['coordinate_token_injection'], b_window)
        self.assertEqual(armed['samg4_fixture']['coordinate_token_injection'], b_window)
        self.assertEqual(self.client.post('/api/acceptance/disarm').status_code, 200)
        self.assertIsNone(self.console._active_samg4_binding(armed['tasks'][1]))

    def test_coordinate_arm_stages_a_coordinate_candidate_for_b(self):
        self.control.set_mode('paused')
        response = self.client.post('/api/acceptance/arm', json={
            'goals': coordinate_goals(), 'samg4_fixture': True})
        self.assertEqual(response.status_code, 200, response.text)
        armed = response.json()
        staged = armed['samg4_fixture']
        self.assertIs(staged['staged'], True)
        self.assertEqual(staged['goal_b'], armed['tasks'][1])
        self.assertEqual(staged['batch_id'], armed['verification']['acceptance']['batch_id'])
        with self.history.db() as db:
            steps = db.execute('SELECT goal_id, step_id, title FROM candidate_ready_steps '
                               'WHERE job_id=?', (staged['job_id'],)).fetchall()
        self.assertEqual(len(steps), 1)
        self.assertEqual(tuple(steps[0])[:2], (staged['goal_b'], 'cand-1'))
        self.assertIn('坐标', steps[0]['title'])
        self.assertNotIn('token 点击', steps[0]['title'])
        self.assertEqual(self.client.post('/api/acceptance/disarm').status_code, 200)

    def test_coordinate_arm_rejects_mixed_or_reversed_goals(self):
        self.control.set_mode('paused')
        first, second = coordinate_goals()
        for goals in ((first, '目标 B：ACMA-NFX-B-68'), (second, first)):
            with self.subTest(goals=goals):
                response = self.client.post('/api/acceptance/arm', json={
                    'goals': goals, 'samg4_fixture': True})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertFalse(self.console.acceptance.status()['active'])
                self.assertIsNone(self.console.allowlist())

    def test_web_arm_stages_only_the_web_b_candidate(self):
        self.control.set_mode('paused')
        goals = web_goals()
        default = self.client.post('/api/acceptance/arm', json={'goals': goals})
        self.assertEqual(default.status_code, 200, default.text)
        self.assertIsNone(default.json()['samg4_fixture'])
        self.assertEqual(self.client.post('/api/acceptance/disarm').status_code, 200)

        response = self.client.post('/api/acceptance/arm',
                                    json={'goals': goals, 'samg4_fixture': True})
        self.assertEqual(response.status_code, 200, response.text)
        armed = response.json()
        acceptance = armed['verification']['acceptance']
        staged = armed['samg4_fixture']
        self.assertEqual(acceptance['tasks'], armed['tasks'])
        self.assertEqual(self.console.allowlist(), set(armed['tasks']))
        self.assertIs(staged['staged'], True)
        self.assertEqual(staged['batch_id'], acceptance['batch_id'])
        self.assertEqual(staged['goal_b'], armed['tasks'][1])
        self.assertEqual(staged['step_id'], 'cand-1')
        self.assertEqual(self.client.post('/api/acceptance/disarm').status_code, 200)

    def test_web_arm_rejects_incorrect_markers_and_rolls_back(self):
        self.control.set_mode('paused')
        first, second = web_goals()
        outside = self.console.submit('原有验收范围之外的目标')
        self.console.set_allowlist([outside])
        previous_allowlist = self.console.allowlist()
        for first_goal, second_goal in (
                (second, first),
                ('目标 A：ACMA-NFX-A-68', second),
                (first.replace('ACMA-FX-A-68', 'ACMA-FX-A-680'), second),
                (first.replace('ACMA-FX-A-68', 'prefix-ACMA-FX-A-68'), second)):
            with self.subTest(first_goal=first_goal, second_goal=second_goal):
                response = self.client.post('/api/acceptance/arm', json={
                    'goals': [first_goal, second_goal], 'samg4_fixture': True})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertFalse(self.console.acceptance.status()['active'])
                self.assertEqual(self.console.allowlist(), previous_allowlist)
                self.assertIsNone(self.console._samg4_fixture)
                with self.history.db() as db:
                    ids = [row[0] for row in db.execute('SELECT id FROM tasks')]
                self.assertEqual(ids, [outside])

    def test_samg4_arm_stages_only_b_candidate(self):
        import unittest.mock as mock
        from acma.candidate_planner import CandidatePlanner
        control = getattr(self.console, 'control', None)
        control.set_mode('paused')
        outside = self.console.submit('先排队的旁路目标')
        outside_id = outside.get('id') if isinstance(outside, dict) else outside
        planner = CandidatePlanner(self.history, lambda *_: {'steps': []})
        outside_job = planner.enqueue_plan_job(outside_id)
        with mock.patch.object(self.console, '_model_for',
                               side_effect=AssertionError('预暂存不得调用模型'),
                               create=True) as model:
            armed = self.console.arm_acceptance(
                ['目标 A：ACMA-NFX-A-68', '目标 B：ACMA-NFX-B-68'], samg4_fixture=True)
        model.assert_not_called()
        ids = [t.get('id') if isinstance(t, dict) else t for t in armed['tasks']]
        binding = self.console._samg4_fixture
        self.assertIsNotNone(binding)
        self.assertEqual(binding['batch_id'], self.console.acceptance.status()['batch_id'])
        self.assertEqual(binding['goal_a'], ids[0])
        self.assertEqual(binding['goal_b'], ids[1])
        with self.history.db() as db:
            ready = [dict(r) for r in db.execute('SELECT * FROM candidate_ready_steps')]
            steps_b = db.execute('SELECT COUNT(*) FROM scheduler_steps WHERE goal_id=?',
                                 (ids[1],)).fetchone()[0]
            ojob = db.execute('SELECT state, attempts FROM candidate_jobs WHERE job_id=?',
                              (outside_job['job_id'],)).fetchone()
        self.assertEqual(len(ready), 1, ready)
        self.assertEqual(ready[0]['job_id'], binding['job_id'])
        self.assertEqual(ready[0]['step_id'], 'cand-1')
        self.assertEqual(ojob['state'], 'queued')
        self.assertEqual(ojob['attempts'], 0)
        self.assertEqual(steps_b, 0, '预暂存不得写 scheduler_steps')

    def test_arm_opt_in_samg4_defaults_off_and_is_passed_through(self):
        """HTTP 入口同一套约束：默认不预暂存；只有显式 samg4_fixture=true 才透传。

        回执里的 `samg4_fixture` 是唯一可外部核对"是否真的 staged"的证据：
        默认必须为 None，opt-in 必须带 staged/job_id/step_id。
        """
        ids = ['ACMA-NFX-A-71', 'ACMA-NFX-B-71']
        self.control.set_mode('paused')
        default = self.client.post('/api/acceptance/arm',
                                   json={'goals': ['目标 A：' + ids[0], '目标 B：' + ids[1]]})
        self.assertEqual(default.status_code, 200, default.text)
        self.assertIsNone(self.console._samg4_fixture, '默认关闭不得预暂存任何候选')
        self.assertIsNone(default.json().get('samg4_fixture'),
                          '默认关闭的回执必须显式给出 samg4_fixture=None')
        self.assertEqual(self.client.post('/api/acceptance/disarm').status_code, 200)
        self.control.set_mode('paused')
        opted = self.client.post('/api/acceptance/arm',
                                 json={'goals': ['目标 A：ACMA-NFX-A-72',
                                                 '目标 B：ACMA-NFX-B-72'],
                                       'samg4_fixture': True})
        self.assertEqual(opted.status_code, 200, opted.text)
        binding = self.console._samg4_fixture
        self.assertIsNotNone(binding, '显式 opt-in 应透传到 arm_acceptance')
        self.assertEqual(binding['batch_id'], self.console.acceptance.status()['batch_id'])
        armed = opted.json()['tasks']
        armed_ids = [t.get('id') if isinstance(t, dict) else t for t in armed]
        self.assertEqual([binding['goal_a'], binding['goal_b']], armed_ids)
        staged = opted.json().get('samg4_fixture') or {}
        self.assertTrue(staged.get('staged'), '回执必须证明本批已 staged：%r' % (staged,))
        self.assertEqual(staged.get('job_id'), binding['job_id'], staged)
        self.assertEqual(staged.get('step_id'), 'cand-1', staged)
        self.assertEqual(staged.get('goal_b'), binding['goal_b'], staged)

    def test_live_arm_cli_keeps_the_dash_prefixed_opt_in_flag(self):
        """CLI 解析回归：`options` 里是带 `--` 的原样 token，裸名比较会恒为 False。"""
        import importlib.util
        from pathlib import Path as _Path
        spec = importlib.util.spec_from_file_location(
            'acma_runner_cli_probe', _Path(__file__).resolve().parents[1] / 'scripts' /
            'samg_acceptance_run.py')
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        captured = {}
        original = runner.live_arm
        try:
            runner.live_arm = lambda goals, total_calls=8, seconds=300, base=None, \
                samg4_fixture=False: captured.update(flag=samg4_fixture,
                                                     goals=list(goals)) or {'ok': True}
            code = runner.main(['live-arm', '--goals=A|B', '--budget=45', '--seconds=600',
                                '--samg4-fixture'])
        finally:
            runner.live_arm = original
        self.assertEqual(code, 0)
        self.assertTrue(captured.get('flag'),
                        '带 `--samg4-fixture` 时必须解析为 True，否则 opt-in 被静默丢弃')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.history = ConversationStore(base / 'console')
        self.control = Store(base / 'queue')
        self.console = Console(self.history, self.control)
        self.app = create_app(console=self.console, start_worker=False, token='tkn')
        self.client = TestClient(self.app, headers={'cookie': 'acma_console=tkn'})

    def tearDown(self):
        self.client.close()
        self.console.stopping.set()
        self.tmp.cleanup()

    # ---------- 就绪与前置条件 ----------
    def test_arm_requires_the_controller_to_be_paused(self):
        self.control.set_mode('running')
        response = self.client.post('/api/acceptance/arm',
                                    json={'goals': ['目标 A', '目标 B']})
        self.assertEqual(response.status_code, 409)
        self.assertIn('控制器未暂停', response.text)
        self.assertFalse(self.console.acceptance.status()['active'])

    def test_arm_requires_exactly_two_goals(self):
        self.control.set_mode('paused')
        for goals in ([], ['一个目标'], ['A', 'B', 'C']):
            response = self.client.post('/api/acceptance/arm', json={'goals': goals})
            self.assertEqual(response.status_code, 422, response.text)
        self.assertFalse(self.console.acceptance.status()['active'])
        # 直接调用受保护方法时给出明确原因
        with self.assertRaises(ValueError) as caught:
            self.console.arm_acceptance(['只有一个'])
        self.assertIn('两个目标', str(caught.exception))

    def test_arm_refuses_when_something_is_in_flight(self):
        self.control.set_mode('paused')
        task = self.console.submit('历史任务')
        self.console.runtime.claim_task(task, 'test')
        response = self.client.post('/api/acceptance/arm',
                                    json={'goals': ['目标 A', '目标 B']})
        self.assertEqual(response.status_code, 409)
        self.assertIn('在途', response.text)
        self.assertFalse(self.console.acceptance.status()['active'])

    # ---------- 正常路径 ----------
    def test_arm_creates_two_tasks_and_verifies_the_runtime(self):
        self.control.set_mode('paused')
        response = self.client.post('/api/acceptance/arm',
                                    json={'goals': ['目标 A：读页面', '目标 B：点按钮']})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body['tasks']), 2)
        checks = body['verification']['checks']
        for key in ('controller_paused', 'no_inflight_actions', 'no_claimed_events',
                    'no_active_runs', 'summary_disabled', 'skill_learning_disabled',
                    'experience_drafts_disabled', 'reflection_disabled',
                    'reflection_idle', 'allowlist_is_exactly_the_targets',
                    'budget_armed'):
            self.assertIs(checks[key], True, key)
        self.assertTrue(body['verification']['ok'])
        status = self.console.acceptance_status()
        self.assertEqual(status['total_calls'], 8)
        self.assertEqual(sorted(status['allowlist']), sorted(body['tasks']))
        self.assertEqual(self.console.allowlist(), set(body['tasks']))

    def test_arm_twice_is_refused(self):
        self.control.set_mode('paused')
        first = self.client.post('/api/acceptance/arm', json={'goals': ['A', 'B']})
        self.assertEqual(first.status_code, 200, first.text)
        second = self.client.post('/api/acceptance/arm', json={'goals': ['A', 'B']})
        self.assertEqual(second.status_code, 409)
        self.assertIn('acceptance_already_active', second.text)

    def test_summary_and_aux_paths_are_really_off_while_armed(self):
        self.control.set_mode('paused')
        self.client.post('/api/acceptance/arm', json={'goals': ['A', 'B']})
        policy = self.console.model_paths_policy()
        self.assertFalse(policy['summary'])
        self.assertFalse(policy['skill_learning'])
        self.assertFalse(policy['experience_drafts'])
        self.assertFalse(policy['reflection'])
        # 收尾后按原值恢复（这些设置本来就没被写过）
        self.client.post('/api/acceptance/disarm')
        restored = self.console.model_paths_policy()
        self.assertEqual(restored['reflection'], False)
        self.assertIsNone(self.history.setting('memory_reflection', None))

    def test_disarm_restores_allowlist_and_pauses(self):
        self.control.set_mode('paused')
        armed = self.client.post('/api/acceptance/arm', json={'goals': ['A', 'B']}).json()
        response = self.client.post('/api/acceptance/disarm')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body['acceptance']['active'])
        self.assertIsNone(body['allowlist'])
        self.assertEqual(self.console.allowlist(), None)
        self.assertEqual(self.control.mode(), 'paused')
        self.assertFalse(self.console.acceptance.active_for(armed['tasks'][0]))

    def test_disarm_refuses_while_in_flight(self):
        self.control.set_mode('paused')
        armed = self.client.post('/api/acceptance/arm', json={'goals': ['A', 'B']}).json()
        self.console.runtime.claim_task(armed['tasks'][0], 'test')
        response = self.client.post('/api/acceptance/disarm')
        self.assertEqual(response.status_code, 409)
        self.assertIn('在途', response.text)
        self.assertTrue(self.console.acceptance.status()['active'])

    # ---------- 受保护渠道 ----------
    def test_endpoints_require_the_console_cookie(self):
        anonymous = TestClient(self.app)
        try:
            self.assertEqual(anonymous.get('/api/acceptance').status_code, 200)
            self.assertEqual(anonymous.post('/api/acceptance/arm',
                                            json={'goals': ['A', 'B']}).status_code, 403)
            self.assertEqual(anonymous.post('/api/acceptance/disarm').status_code, 403)
        finally:
            anonymous.close()

    def test_armed_run_really_skips_the_summary_model_call(self):
        """运行期证据：armed 之后真的没有摘要模型请求（不是只看标志位）。"""
        import time as _time
        from langchain_core.language_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration, ChatResult

        class LoopFinish(BaseChatModel):
            calls: list = []

            @property
            def _llm_type(self):
                return 'acma-acceptance-live-stub'

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.calls.append(_time.monotonic())
                return ChatResult(generations=[ChatGeneration(message=AIMessage(
                    content='', tool_calls=[{'name': 'finish', 'args': {},
                                             'id': 'c-%d' % len(self.calls),
                                             'type': 'tool_call'}]))])

        self.control.set_mode('paused')
        armed = self.client.post('/api/acceptance/arm', json={'goals': ['A', 'B']}).json()
        task = armed['tasks'][0]
        model = LoopFinish(calls=[])
        self.console._model_for = lambda scope, config=None: model
        self.control.set_mode('running')          # 放行被接受的目标
        try:
            self.console.dispatch_once(wait=True)
        finally:
            self.console.stopping.set()
        with self.history.db() as db:
            kinds = [row[0] for row in db.execute(
                'SELECT kind FROM events WHERE task_id=? ORDER BY seq', (task,))]
        self.assertIn('completion_review_exhausted', kinds)
        self.assertNotIn('task_summary_request', kinds, 'armed 期间仍然调用了摘要模型')
        self.assertGreaterEqual(self.console.acceptance_status()['calls_used'], 1)

    def test_status_is_read_only(self):
        self.control.set_mode('paused')
        before = self.console.acceptance_status()
        response = self.client.get('/api/acceptance')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['acceptance']['active'])
        self.assertFalse(self.console.acceptance_status()['active'])
        self.assertEqual(before['tasks'], [])


if __name__ == '__main__':
    unittest.main()
