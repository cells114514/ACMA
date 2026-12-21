"""Semantic 规划召回的真实入口证据：普通 Console run 首轮 + continue_task 续接。

只用 Console 公开入口（submit / continue_task），模型层记录实际派发的 messages；
事实用唯一合成值，来源用真实账本事件 seq，避免硬编码词误命中系统提示。
"""
import time
import unittest
from pathlib import Path
import tempfile

import test_console as support
from acma.console_service import Console
from acma.control import Store
from acma.conversation import ConversationStore
from acma.knowledge import Knowledge
from acma.semantic import SemanticMemory
from test_handoff_real_path import ScriptedModel, StubBackend, StubVMTools
from test_knowledge import FakeModels

VALUE = 'ZQ-9183-合成'


class SemanticPlanningEntryTests(unittest.TestCase):
    def setUp(self):
        import acma.console_service as service
        import acma.vm_tools as vm_tools
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.history = ConversationStore(base / 'console')
        self.history.setting('legacy_import_disabled', value=True)
        self.control = Store(base / 'queue')
        backend = StubBackend()
        original_worker, original_vm = service.Worker, vm_tools.VMTools
        self.addCleanup(lambda: (setattr(service, 'Worker', original_worker),
                                 setattr(vm_tools, 'VMTools', original_vm)))
        parent = original_worker

        class StubWorker(parent):
            def __init__(self, store, _backend=None, host_control=False):
                super().__init__(store, backend, host_control=host_control)

            def acquire(self):
                import acma.control as control_mod
                old = control_mod.VM_ID
                control_mod.VM_ID = 'TEST-SEMANTIC-e26'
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
        self.console = Console(self.history, self.control)

        def _stop():
            self.console.stopping.set()
            self.console.close()
            for thread in list(self.console.task_threads.values()):
                thread.join(timeout=15)
                self.assertFalse(thread.is_alive(), 'console task still using temporary ledgers')

        self.addCleanup(_stop)
        self.seen = []
        # Initialize isolated stores before background workers start.
        self.console.reflection.ensure_schema()

    def start_prepared_console(self):
        self.console.start()
        self.assertTrue(self.wait(lambda: self.console.worker_ready, 20))
        self.assertTrue(self.wait(lambda: self.control.mode() == 'paused', 10))

    def wait(self, predicate, timeout=90.0, interval=0.2):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return False

    def knowledge(self, semantic_planning):
        config = {'enabled': True, 'database': str(self.history.directory / 'knowledge.sqlite3'),
                  'owner_id': 'owner', 'profile_id': 'default',
                  'memory_recall': {'mode': 'keyword', 'semantic_planning': semantic_planning}}
        knowledge = Knowledge(self.history, config, FakeModels())
        self.addCleanup(knowledge.close)
        self.history._knowledge = knowledge
        for _ in range(100):
            if not knowledge.sync(limit=20).get('more'):
                return knowledge
        self.fail('index never caught up')

    def seed_fact(self, owner='owner', profile='default'):
        seq = self.history.event(self.history.create_task('语义来源任务'),
                                 {'kind': 'native_tool_result', 'tool': 'get_screen_size',
                                  'result': {'width': 1920, 'height': 1080}})
        semantic = SemanticMemory(self.history, owner=owner, profile=profile,
                                  source_verifier=lambda refs: (refs, ['test']))
        who = semantic.create_entity('person', '苏叶')
        assertion = semantic.add(who['id'], 'default_language', VALUE,
                                 evidence_type='explicit', source_refs=['event:%d' % seq])
        return semantic, assertion

    def ready(self, task, timeout=90):
        return self.wait(
            lambda: (self.history.task(task) or {}).get('state') in
            {'answered', 'needs_review', 'verified', 'error'}
            and task not in self.console.task_threads, timeout)

    def attach(self, task, pause=False):
        class Recorder(ScriptedModel):
            def _generate(inner, messages, *args, **kwargs):
                inner_text = '\n'.join(str(getattr(m, 'content', '')) for m in messages)
                self.seen.append(inner_text)
                return super()._generate(messages, *args, **kwargs)

        steps = [{'call': {'name': 'list_goals', 'args': {}, 'id': 'lg'}}]
        if pause:
            steps.insert(0, {'call': {'name': 'create_plan', 'args': {
                'plan': {'goal': '语义续接验收', 'revision_reason': '首轮建计划',
                         'steps': [{'id': 's1', 'title': '观察', 'entry_condition': '控制器运行',
                                    'completion_condition': '取得观察', 'depends_on': []}],
                         'completion': []}}, 'id': 'cp'}})
        steps.append('本轮结束。')
        model = Recorder(scripts={task: steps}, cursors={}, calls=[])
        self.console._model_for = lambda scope, config=None: model
        return model

    def test_opt_in_first_turn_injects_trusted_low_trust_fact(self):
        self.knowledge(True)
        self.seed_fact()
        task = self.console.submit('苏叶 的默认语言是什么')
        self.attach(task)
        self.start_prepared_console()
        self.control.control('resume_requested')
        self.assertTrue(self.wait(lambda: bool(self.seen), 90), '模型未被调用')
        self.assertTrue(self.ready(task))
        joined = '\n'.join(self.seen)
        self.assertIn('低信任', joined, '必须带低信任标识')
        self.assertIn('语义 苏叶.default_language = %s' % VALUE, joined,
                      '同 scope 的 valid 事实应进入规划块')
        self.assertIn('event:', joined, '来源必须来自真实账本事件')

    def test_default_off_has_no_semantic_fact(self):
        self.knowledge(False)
        self.seed_fact()
        task = self.console.submit('苏叶 的默认语言是什么')
        self.attach(task)
        self.start_prepared_console()
        self.control.control('resume_requested')
        self.assertTrue(self.wait(lambda: bool(self.seen), 90))
        self.assertTrue(self.ready(task))
        joined = '\n'.join(self.seen)
        self.assertNotIn('低信任', joined)
        self.assertNotIn(VALUE, joined)

    def test_hidden_after_first_turn_does_not_reappear_on_continuation(self):
        self.knowledge(True)
        semantic, assertion = self.seed_fact()
        task = self.console.submit('苏叶 的默认语言是什么')
        self.attach(task, pause=True)
        self.start_prepared_console()
        self.control.control('resume_requested')
        self.assertTrue(self.ready(task), '首轮未到终态：%r' % (self.history.task(task),))
        with self.history.db() as db:
            recalls = [row[0] for row in db.execute(
                "SELECT data FROM events WHERE task_id=? AND kind='memory_recall' ORDER BY seq",
                (task,))]
        self.assertTrue(any(VALUE in item for item in self.seen),
                        f'首轮未注入事实: calls={len(self.seen)}, recall={recalls!r}')
        from acma.memory_admin import MemoryAdmin
        MemoryAdmin(self.history, owner='owner', profile='default').hide(
            assertion['id'], 'semantic', reason='用户要求不再使用该事实')
        first = len(self.seen)
        route_now = self.console.runtime.route(task)
        self.assertTrue(route_now['state'] in {'waiting_continue','needs_review','waiting_event'},
                        'DIAG route=%r task=%r' % (route_now, self.history.task(task)))
        version = route_now['version']
        self.console.continue_task(task, version=version, request_id='req-cont-e26')
        self.control.control('resume_requested')
        self.assertTrue(self.wait(lambda: len(self.seen) > first, 90), '续接未产生模型调用')
        self.assertTrue(self.ready(task), '续接未完成收尾')
        later = '\n'.join(self.seen[first:])
        self.assertNotIn('语义 苏叶.default_language', later, '隐藏后不得再出现旧事实')
        self.assertNotIn(VALUE, later, '隐藏后旧值不得进入续接输入')
        self.assertNotIn('event:', later, '旧来源不得进入续接输入')
        self.assertIn('苏叶 的默认语言是什么', later, '用户原话必须保留')


if __name__ == '__main__':
    unittest.main()
