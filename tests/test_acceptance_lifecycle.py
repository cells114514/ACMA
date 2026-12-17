"""真实 HTTP 生命周期：真 Console.start() + 假模型/假 Worker/假 VMTools。

证明 arm → 验收 resume → 实际认领 A/B/A → 暂停 → disarm 整条链在**真启动**的实例上成立，
并覆盖：启动时闲置 reflection、后台经验草案、失败 arm 无遗留、崩溃重启后 fail-closed、
正常历史任务在验收期间保持未认领。

不接触客户机、正式账本、真实模型。
"""
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

import acma.console_service as service  # noqa: E402
import acma.vm_tools as vm_tools  # noqa: E402
import samg_acceptance_run as runner  # noqa: E402
from acma.console_service import Console, create_app  # noqa: E402
from acma.conversation import ConversationStore  # noqa: E402
from acma.control import Store  # noqa: E402

from langchain_core.language_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402


class FakeWorker:
    """不连客户机的 Worker 替身：保留接口形状，并像真 Worker 一样落实 resume。"""

    def __init__(self, control=None, *args, **kwargs):
        self.control = control
        self.closed = False

    def acquire(self):
        return True

    def tick(self):
        if self.control is None:
            return False
        mode = self.control.mode()
        if mode == 'resume_requested':
            self.control.set_mode('running')
        elif mode == 'pause_requested':
            self.control.set_mode('paused')
        return False

    def close(self):
        self.closed = True


class FakeVM:
    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return None
        return _noop


class RoutedModel(BaseChatModel):
    scripts: dict = {}
    cursors: dict = {}
    calls: list = []
    scopes: list = []
    active_task_id: Callable[[], str | None]

    @property
    def _llm_type(self):
        return 'acma-lifecycle-stub'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        task = self.active_task_id()
        self.calls.append(task)
        script = self.scripts.get(task) or ['本轮完成。']
        index = self.cursors.get(task, 0)
        action = script[min(index, len(script) - 1)]
        self.cursors[task] = index + 1
        if isinstance(action, dict):
            message = AIMessage(content='', tool_calls=[{
                'name': action['name'], 'args': action['args'],
                'id': 'c-%s-%d' % (task, self.cursors[task]), 'type': 'tool_call'}])
        else:
            message = AIMessage(content=str(action))
        return ChatResult(generations=[ChatGeneration(message=message)])


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def wait_for(predicate, timeout=40, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.original = {'Worker': service.Worker, 'GuestBackend': service.GuestBackend,
                         'VMTools': vm_tools.VMTools,
                         'import_legacy': ConversationStore.import_legacy}
        service.Worker = FakeWorker
        service.GuestBackend = lambda *args, **kwargs: object()
        vm_tools.VMTools = FakeVM
        # 旧版计划导入读的是机器全局的 runtime/p3，会让临时账本启动时报任务身份不匹配；
        # 它与验收路径无关，这里显式跳过（真实服务用的不是临时账本）。
        ConversationStore.import_legacy = lambda self: None
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        base = Path(self.tmp.name)
        self.history = ConversationStore(base / 'console')
        self.control = Store(base / 'queue')
        self.control.set_mode('paused')
        self.console = Console(self.history, self.control)
        self.model = RoutedModel(scripts={}, cursors={}, calls=[], scopes=[],
                                 active_task_id=lambda: getattr(self.console.active, 'task_id', None))
        self.console._model_for = self.scoped_model
        # reflection 的模型工厂也指向桩：机器级密钥存在，绝不能让后台路径碰真实 provider
        self.console.reflection.model_factory = lambda config: self.model
        self.server = None
        self.thread = None

    def scoped_model(self, scope, config=None):
        self.model.scopes.append(scope)
        return self.model

    def tearDown(self):
        if self.server is not None:
            self.server.should_exit = True
            self.thread.join(timeout=10)
        self.console.stopping.set()
        for thread in list(self.console.task_threads.values()):
            thread.join(timeout=15)
        time.sleep(0.2)
        service.Worker = self.original['Worker']
        service.GuestBackend = self.original['GuestBackend']
        vm_tools.VMTools = self.original['VMTools']
        ConversationStore.import_legacy = self.original['import_legacy']
        self.tmp.cleanup()

    def serve(self):
        import uvicorn
        app = create_app(console=self.console, start_worker=True)
        self.port = free_port()
        self.base = 'http://127.0.0.1:%d' % self.port
        config = uvicorn.Config(app, host='127.0.0.1', port=self.port, log_config=None)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        self.assertTrue(wait_for(lambda: getattr(self.server, 'started', False), timeout=25),
                        'uvicorn 没有启动')
        self.assertTrue(wait_for(lambda: self.console.worker_ready, timeout=20), 'worker 没有就绪')

    def script_for(self, task, other):
        self.model.scripts[task] = [
            {'name': 'propose_goal', 'args': {'kind': 'select', 'goal_id': other,
                                              'reason_code': 'higher_value'}},
            '本轮完成。']

    # ---------- 主链 ----------
    def test_full_lifecycle_over_http_with_real_start(self):
        self.serve()
        # 启动后：reflection 线程常驻但**空闲**（保留正常开关的生命周期），
        # 验收判定看的是"有没有真实后台工作"，不是线程是否存在。
        status = self.console.reflection.status()
        self.assertFalse(status['enabled'])
        self.assertEqual(self.console._reflection_busy(), 0, '启动时就有真实反射工作在跑')

        historical = self.console.submit('历史任务：验收期间不应被认领')
        armed = runner.live_arm(['目标 A：读页面 A', '目标 B：点按钮 B'], base=self.base)
        first, second = armed['tasks']
        self.assertTrue(armed['verification']['ok'], armed['verification'])
        self.assertIs(armed['verification']['checks']['reflection_idle'], True)
        self.script_for(first, second)
        self.script_for(second, first)

        resumed = runner.live_resume(self.base)
        self.assertTrue(resumed['resumed'], resumed)
        self.assertIn(resumed['controller'], {'running', 'resume_requested'})
        self.assertTrue(wait_for(lambda: self.control.mode() == 'running', timeout=20),
                        '控制器没有被落实成 running')

        def switched():
            with self.history.db() as db:
                rows = [row[0] for row in db.execute(
                    "SELECT phase FROM orchestration_switches WHERE phase='switch_committed'")]
            return len(rows) >= 2

        self.assertTrue(wait_for(switched, timeout=60), 'A/B/A 没有真的跑起来')

        def settled():
            with self.history.db() as db:
                rows = [row[0] for row in db.execute(
                    "SELECT settled FROM orchestration_switches")]
            return len(rows) >= 2 and all(rows)

        self.assertTrue(wait_for(settled, timeout=30), '切换没有结算')

        # 停止条件对齐：必须等到 A 的**第二个 run** 与那条 wake 被消费（恢复证据），
        # 不能停在"第二次切换刚入队"。
        def a_resumed():
            with self.history.db() as db:
                runs = [row[0] for row in db.execute(
                    'SELECT id FROM task_runs WHERE task_id=? ORDER BY rowid', (first,))]
                wake = db.execute(
                    "SELECT id,state FROM event_inbox WHERE task_id=? AND type='task.wake' "
                    'ORDER BY rowid', (first,)).fetchone()
                route = db.execute('SELECT state FROM task_routes WHERE task_id=?',
                                   (first,)).fetchone()[0]
                second_run_event = db.execute(
                    'SELECT event_id FROM task_runs WHERE task_id=? ORDER BY rowid DESC LIMIT 1',
                    (first,)).fetchone()[0]
            return (len(runs) >= 2 and wake is not None and wake[1] == 'handled'
                    and route not in {'yielded', 'queued'} and second_run_event == wake[0])

        self.assertTrue(wait_for(a_resumed, timeout=60), 'A 没有被恢复执行（第三轮）')
        with self.history.db() as db:
            runs = [row[0] for row in db.execute('SELECT task_id FROM task_runs ORDER BY rowid')]
            switches = [dict(row) for row in db.execute(
                'SELECT phase,settled,source_goal_id,target_goal_id FROM orchestration_switches '
                'ORDER BY seq')]
            wakes = [row[0] for row in db.execute(
                "SELECT source_id FROM event_inbox WHERE type='task.wake' ORDER BY rowid")]
            historical_state = db.execute('SELECT state FROM event_inbox WHERE task_id=?',
                                          (historical,)).fetchone()[0]
        self.assertIn(first, runs)
        self.assertIn(second, runs)
        self.assertEqual([row['phase'] for row in switches], ['switch_committed'] * 2)
        self.assertTrue(all(row['settled'] for row in switches))
        self.assertEqual(len(wakes), 2)
        self.assertEqual(historical_state, 'received', '历史任务被验收认领了')
        accepted = self.console.acceptance_status()
        self.assertLessEqual(accepted['calls_used'], 8, '总预算被突破')
        self.assertNotIn('skills', self.model.scopes, '后台经验草案调用了模型')
        with self.history.db() as db:
            kinds = [row[0] for row in db.execute(
                'SELECT kind FROM events WHERE task_id IN (?,?) ORDER BY seq', (first, second))]
        self.assertNotIn('task_summary_request', kinds, '验收期间调用了摘要模型')

        paused = runner.live_pause(self.base)
        self.assertIn(paused.get('controller', 'pause_requested'),
                      {'paused', 'pause_requested'})
        self.assertTrue(wait_for(lambda: self.control.mode() == 'paused', timeout=20),
                        '控制器没有落实成 paused')
        self.assertTrue(wait_for(lambda: self.console._acceptance_inflight()['runs'] == 0,
                                 timeout=30), '执行体没有收尾')
        cleared = runner.live_disarm(self.base)
        self.assertFalse(cleared['acceptance']['active'])
        self.assertIsNone(cleared['allowlist'])
        self.assertIsNone(self.console.allowlist())
        restored = self.console.model_paths_policy()
        self.assertFalse(restored['acceptance_armed'])

    # ---------- 反例 ----------
    def test_failed_arm_leaves_no_synthetic_tasks(self):
        self.serve()
        before = self._task_count()
        original = self.console.acceptance.open
        calls = {'n': 0}

        def failing_open(*args, **kwargs):
            calls['n'] += 1
            raise ValueError('模拟写入失败')

        self.console.acceptance.open = failing_open
        try:
            with self.assertRaises(RuntimeError):
                runner.live_arm(['目标 A', '目标 B'], base=self.base)
        finally:
            self.console.acceptance.open = original
        self.assertEqual(calls['n'], 1)
        self.assertEqual(self._task_count(), before, '失败 arm 留下了合成任务')
        self.assertFalse(self.console.acceptance.status()['active'])
        with self.history.db() as db:
            leftovers = db.execute('SELECT COUNT(*) FROM event_inbox').fetchone()[0]
        self.assertEqual(leftovers, before, '失败 arm 留下了事件')
        self.assertFalse(self.console.model_paths_policy()['acceptance_armed'])
        self.assertIsNone(self.console.allowlist(), '失败 arm 留下了白名单')
        # 失败后同一实例上可以重试（本次记录已回滚干净）
        self.control.set_mode('paused')
        retry = runner.live_arm(['目标 A', '目标 B'], base=self.base)
        self.assertTrue(retry['verification']['ok'], retry['verification'])
        runner.live_disarm(self.base)

    def _task_count(self):
        with self.history.db() as db:
            return db.execute('SELECT COUNT(*) FROM event_inbox').fetchone()[0]

    def test_second_arm_cannot_close_the_first(self):
        self.serve()
        first = runner.live_arm(['目标 A', '目标 B'], base=self.base)
        with self.assertRaises(RuntimeError) as caught:
            runner.live_arm(['目标 C', '目标 D'], base=self.base)
        self.assertIn('acceptance_already_active', str(caught.exception))
        still = self.console.acceptance_status()
        self.assertTrue(still['active'])
        self.assertEqual(sorted(still['tasks']), sorted(first['tasks']))

    def test_restart_while_armed_stays_fail_closed(self):
        self.serve()
        armed = runner.live_arm(['目标 A', '目标 B'], base=self.base)
        # 模拟崩溃重启：同一账本上新建实例并 start()
        self.console.stopping.set()
        time.sleep(0.2)
        restarted = Console(self.history, self.control)
        restarted._model_for = lambda scope, config=None: self.model
        restarted.reflection.model_factory = lambda config: self.model
        restarted.start()
        try:
            policy = restarted.model_paths_policy()
            self.assertTrue(policy['acceptance_armed'])
            self.assertFalse(policy['summary'])
            self.assertFalse(policy['experience_drafts'])
            self.assertFalse(policy['reflection'])
            self.assertEqual(policy['reflection_busy'], 0)
            self.assertFalse(restarted.reflection.status()['loop_alive'])
            verification = restarted.acceptance_verification()
            self.assertTrue(verification['ok'], verification['checks'])
            self.assertEqual(sorted(verification['acceptance']['tasks']),
                             sorted(armed['tasks']))
        finally:
            restarted.stopping.set()
            time.sleep(0.2)

    def test_acceptance_resume_requires_armed_and_locked(self):
        self.serve()
        response = None
        try:
            runner.live_resume(self.base)
        except RuntimeError as error:
            response = str(error)
        self.assertIsNotNone(response)
        self.assertIn('验收未开启', response)


    # ---------- 回归：off→shadow 生命周期 / armed 不派发 ----------
    def _reflection_touched(self):
        with self.history.db() as db:
            try:
                rows = [row[0] for row in db.execute('SELECT state FROM reflection_outbox')]
            except Exception:
                rows = []
        if any(state != 'frozen' for state in rows):
            return True
        return self.console._reflection_busy() > 0 or 'reflection' in self.model.scopes

    def test_off_to_shadow_starts_processing_again(self):
        """回归：off→shadow 后后台循环必须真的工作（不是永远闲置）。"""
        self.serve()
        self.control.set_mode('running')
        first = self.console.submit('probe-1')
        self.model.scripts[first] = ['本轮完成。']
        self.console.dispatch_once(wait=True)
        with self.history.db() as db:
            try:
                frozen = db.execute('SELECT COUNT(*) FROM reflection_outbox').fetchone()[0]
            except Exception:
                frozen = 0            # 关闭时连表都不会建
        self.assertEqual(frozen, 0, '关闭状态下仍然冻结了反射作业')
        self.assertFalse(self.console.model_paths_policy()['reflection'])

        from acma.memory_pipeline import ReflectionSettings
        self.console.reflection.configure(
            ReflectionSettings({'enabled': True, 'mode': 'shadow'}).value)
        self.assertTrue(self.console.reflection.status()['loop_alive'],
                        'off→shadow 后没有后台线程')
        second = self.console.submit('probe-2')
        self.model.scripts[second] = ['本轮完成。']
        self.console.dispatch_once(wait=True)
        self.assertTrue(wait_for(self._reflection_touched, timeout=25),
                        'off→shadow 后没有处理合成作业')

    def test_armed_does_not_dispatch_background_work(self):
        self.serve()
        probe = {'calls': 0}
        original = self.console.reflection._materialize_pending

        def counting():
            probe['calls'] += 1
            return original()

        self.control.set_mode('paused')
        armed = runner.live_arm(['目标 A', '目标 B'], base=self.base)
        self.assertTrue(armed['verification']['ok'], armed['verification'])
        self.console.reflection._materialize_pending = counting
        try:
            time.sleep(1.5)
        finally:
            self.console.reflection._materialize_pending = original
        self.assertEqual(probe['calls'], 0, 'armed 期间后台 reflection 仍在物化作业')
        self.assertEqual(self.console.model_paths_policy()['reflection_busy'], 0)
        self.assertNotIn('skills', self.model.scopes)
        self.assertNotIn('reflection', self.model.scopes)
        runner.live_disarm(self.base)

    # ---------- 就绪误判：历史 finished 不算在途 ----------
    def _seed_inflight(self, states):
        registry = self.console.reflection.resources()['inflight']
        registry._ensure()
        with registry.jobs.db() as db:
            db.execute('DELETE FROM reflection_inflight')
            for index, state in enumerate(states):
                db.execute('INSERT INTO reflection_inflight VALUES(?,?,?,?,?,?,?,?)',
                           ('req-%02d' % index, registry.jobs.scope, 'job-%02d' % index,
                            '2026-11-25T00:00:0%d+00:00' % index,
                            '2026-11-25T00:05:0%d+00:00' % index, state, 'stub', None))
        return registry

    def test_finished_history_does_not_block_readiness(self):
        """正式库那种"3 条 finished + 作业已 applied/shadowed"必须判为就绪。"""
        self.serve()
        self._seed_inflight(['finished', 'finished', 'finished'])
        self.assertEqual(self.console.reflection.busy(), 0)
        self.assertEqual(self.console._reflection_busy(), 0)
        self.control.set_mode('paused')
        armed = runner.live_arm(['目标 A', '目标 B'], base=self.base)
        self.assertTrue(armed['verification']['ok'], armed['verification'])
        self.assertIs(armed['verification']['checks']['reflection_idle'], True)
        runner.live_disarm(self.base)

    def test_running_and_unknown_requests_still_block(self):
        self.serve()
        for states in (['finished', 'running'], ['finished', 'unknown'],
                       ['finished', 'finished', 'resumed']):
            self._seed_inflight(states)
            self.assertGreater(self.console.reflection.busy(), 0, states)
            self.assertGreaterEqual(self.console._reflection_busy(), 1, states)
            with self.assertRaises(ValueError) as caught:
                self.console.arm_acceptance(['目标 A', '目标 B'])
            self.assertIn('验收核对未通过', str(caught.exception))
            self.assertFalse(self.console.acceptance.status()['active'])

    def test_read_failure_blocks_readiness(self):
        self.serve()
        self._seed_inflight(['finished'])
        registry = self.console.reflection.resources()['inflight']

        def boom():
            raise RuntimeError('读不出来')

        original = registry.pending_count
        registry.pending_count = boom
        try:
            self.assertIsNone(self.console.reflection.busy())
            self.assertEqual(self.console._reflection_busy(), 1)
            with self.assertRaises(ValueError):
                self.console.arm_acceptance(['目标 A', '目标 B'])
        finally:
            registry.pending_count = original
        self.assertFalse(self.console.acceptance.status()['active'])

    def test_history_rows_are_not_deleted_by_readiness(self):
        self.serve()
        registry = self._seed_inflight(['finished', 'finished', 'finished'])
        self.console.reflection.busy()
        with registry.jobs.db() as db:
            remaining = db.execute('SELECT COUNT(*) FROM reflection_inflight').fetchone()[0]
        self.assertEqual(remaining, 3, '就绪核对删改了历史记录')

if __name__ == '__main__':
    unittest.main()
