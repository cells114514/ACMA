"""B 首版服务端 gate：默认关闭的“普通任务是否可安全让出”判定（纯函数、无 IO）。"""
import unittest

from acma import ordinary_yield


def source(**extra):
    value = {'id': 'task-src', 'generation': 'gen-1', 'state': 'answered'}
    value.update(extra)
    return value


def target(**extra):
    value = {'id': 'task-dst', 'generation': 'gen-1', 'state': 'waiting_continue',
             'recovery_point': 'checkpoint-7'}
    value.update(extra)
    return value


def bridge(**extra):
    value = {'lease_token': 'lease-1', 'task_id': 'task-src'}
    value.update(extra)
    return value


def call(**over):
    payload = dict(enabled=True, generation='gen-1', source=source(), bridge=bridge(),
                   pending_writes=0, unknown_actions=0, vm_pending=0, user_paused=False,
                   ready_goal_ids=('task-dst',), target=target())
    payload.update(over)
    return ordinary_yield.evaluate(**payload)


class OrdinaryYieldGateTests(unittest.TestCase):
    def test_default_off_denies(self):
        self.assertEqual(call(enabled=False), {'allowed': False, 'reason': 'disabled'})

    def test_allowed_when_all_evidence_present(self):
        self.assertEqual(call(), {'allowed': True, 'reason': 'allowed'})

    def test_source_not_settled(self):
        for state in ('running', 'queued', 'waiting_event'):
            self.assertEqual(call(source=source(state=state))['reason'],
                             'source_not_settled', state)

    def test_source_generation_mismatch(self):
        self.assertEqual(call(source=source(generation='gen-old'))['reason'],
                         'source_generation_mismatch')

    def test_bridge_must_be_held_by_source(self):
        self.assertEqual(call(bridge={'lease_token': None, 'task_id': 'task-src'})['reason'],
                         'bridge_not_held')
        self.assertEqual(call(bridge=bridge(task_id='task-other'))['reason'],
                         'bridge_task_mismatch')

    def test_pending_work_blocks(self):
        for key in ('pending_writes', 'unknown_actions', 'vm_pending'):
            self.assertEqual(call(**{key: 1})['reason'], 'unsafe_pending', key)

    def test_user_pause_blocks(self):
        self.assertEqual(call(user_paused=True)['reason'], 'user_paused')

    def test_target_must_be_continuable_same_generation_and_distinct(self):
        self.assertEqual(call(target=source())['reason'], 'target_is_source')
        self.assertEqual(call(target=target(state='verified'))['reason'],
                         'target_not_continuable')
        self.assertEqual(call(target=target(generation='gen-old'))['reason'],
                         'target_generation_mismatch')

    def test_target_recovery_point_and_ready_snapshot_required(self):
        self.assertEqual(call(target=target(recovery_point=''))['reason'],
                         'target_recovery_missing')
        self.assertEqual(call(ready_goal_ids=())['reason'], 'target_not_in_ready_snapshot')


if __name__ == '__main__':
    unittest.main()
