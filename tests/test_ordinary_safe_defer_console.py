"""Console 层：`_ordinary_safe_defer` 读真实数据的正/负用例（默认关，无模型/VM）。

只注入两类已知良好的探针：
- `ready_snapshot.snapshot` 的**真实 schema** 输出（generation/stale_generation/
  truncated/scan_truncated/steps_truncated + candidates）；
- `SwitchStore._action_state` 的三元组（readable,pending,unknown）。
其余全部走 Console 真实代码路径。
"""
import unittest
from unittest import mock

import test_console as support

TRIO_OK = (True, 0, 0)


def switch_state(readable=True, pending=0, unknown=0, error=None):
    return {'readable': readable, 'pending': pending, 'unknown': unknown, 'error': error}


class FakeVMTools:
    def __init__(self, items=()):
        self.items = list(items)

    def pending(self):
        return list(self.items)


class FakeBridge:
    def __init__(self, task='task-src', run='run-1', token='lease-1', vm_items=()):
        self.task_id = task
        self.run_id = run
        self.lease_token = token
        self.cancelled = False
        self.runtime_started = True
        self.vm_tools = FakeVMTools(vm_items)


def snapshot_view(generation=None, candidates=None, **over):
    view = {'generation': generation, 'stale_generation': False, 'truncated': False,
            'scan_truncated': False, 'steps_truncated': False,
            'candidates': list(candidates or [])}
    view.update(over)
    return view


class OrdinarySafeDeferConsoleTests(unittest.TestCase):
    setUp = support.LedgerTests.setUp

    def console(self, allowlist=('task-src', 'task-b', 'task-c'), enabled=True):
        from acma.console_service import Console
        from acma.control import Store
        self.ledger.setting('ordinary_yield_enabled', value=enabled)
        console = Console(self.ledger, Store(self.path / 'control'))

        def _cleanup():
            try:
                console._shutdown_candidate_worker()
            except Exception:
                pass

        self.addCleanup(_cleanup)
        console.allowlist = lambda strict=False: list(allowlist)
        console.control.mode = lambda: 'running'
        console.acceptance.status = lambda: {'active': False}
        console.model_loop.check = lambda token: True
        console.active = None
        return console

    def decide(self, console, *, bridge, view, result=None, identifier='task-src',
               run='run-1'):
        # active 是 data descriptor：先清空再经 setter 注册，走真实 bridges.adopt
        try:
            console.active = None
        except Exception:
            pass
        console.active = bridge
        with mock.patch('acma.ready_snapshot.snapshot', return_value=view):
            return console._ordinary_safe_defer(
                identifier, run, bridge,
                result if result is not None else {'state': 'needs_review'})

    def good_view(self):
        return snapshot_view(generation=self.ledger.conversation_id, candidates=[
            {'goal_id': 'task-legacy', 'route_state': 'yielded',
             'restore_point': 'proven', 'checkpoint_id': 'cp-old'},
            {'goal_id': 'task-src', 'route_state': 'needs_review',
             'restore_point': 'none', 'checkpoint_id': None},
            {'goal_id': 'task-b', 'route_state': 'yielded',
             'restore_point': 'proven', 'checkpoint_id': 'cp-7', 'ready_steps': ['s1']}])

    def test_allowlist_over_two_with_legacy_candidate_and_proven_target_is_allowed(self):
        console = self.console(allowlist=('task-src', 'task-b', 'task-c'))
        bridge = FakeBridge()
        # 快照里含不在 allowlist 的旧候选 task-legacy：必须被过滤，不得被选中
        decision = self.decide(console, bridge=bridge, view=self.good_view())
        self.assertTrue(decision['allowed'], decision)
        self.assertEqual(decision['target'], 'task-b')

    def test_allowlist_excludes_legacy_candidate(self):
        console = self.console(allowlist=('task-src', 'task-b'))
        decision = self.decide(console, bridge=FakeBridge(), view=snapshot_view(
            generation=self.ledger.conversation_id,
            candidates=[{'goal_id': 'task-legacy', 'route_state': 'yielded',
                         'restore_point': 'proven', 'checkpoint_id': 'cp-old'}]))
        self.assertEqual(decision['reason'], 'target_missing', decision)

    def test_pending_unknown_and_unreadable(self):
        console = self.console()
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'allowed')
        console.switches._action_state = lambda identifier: switch_state(pending=1)
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'unsafe_pending')
        console.switches._action_state = lambda identifier: switch_state(unknown=1)
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'unsafe_unknown')
        console.switches._action_state = lambda identifier: switch_state(readable=False)
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'pending_unreadable')

    def test_vm_pending_blocks_and_missing_probe_fails_closed(self):
        console = self.console()
        self.assertEqual(
            self.decide(console, bridge=FakeBridge(vm_items=['act-1']),
                        view=self.good_view())['reason'], 'unsafe_pending')

        class NoPending:
            pass

        bridge = FakeBridge()
        bridge.vm_tools = NoPending()
        self.assertEqual(self.decide(console, bridge=bridge, view=self.good_view())['reason'],
                         'vm_pending_unreadable')

    def test_snapshot_flags_and_generation(self):
        console = self.console()
        current = self.ledger.conversation_id
        for field in ('stale_generation', 'truncated', 'scan_truncated', 'steps_truncated'):
            view = snapshot_view(generation=current,
                                 candidates=self.good_view()['candidates'], **{field: True})
            self.assertEqual(self.decide(console, bridge=FakeBridge(), view=view)['reason'],
                             'snapshot_generation_mismatch' if field == 'stale_generation'
                             else 'snapshot_truncated', field)
        view = snapshot_view(candidates=self.good_view()['candidates'], generation='gen-old')
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=view)['reason'],
                         'snapshot_generation_mismatch')
        view = snapshot_view(candidates=self.good_view()['candidates'], generation=None)
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=view)['reason'],
                         'snapshot_generation_missing')

    def test_disabled_empty_allowlist_and_bridge_identity(self):
        console = self.console(enabled=False)
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'disabled')
        console = self.console(allowlist=())
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'source_not_allowed')
        console = self.console()
        self.assertEqual(
            self.decide(console, bridge=FakeBridge(task='task-other'),
                        view=self.good_view())['reason'], 'bridge_identity_mismatch')
        console.model_loop.check = lambda token: False
        self.assertEqual(self.decide(console, bridge=FakeBridge(), view=self.good_view())['reason'],
                         'bridge_identity_mismatch')


if __name__ == '__main__':
    unittest.main()
