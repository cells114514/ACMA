"""SAMG4 A 恢复轮指导：真实 bridge 合同下的准入判定（纯离线）。"""
import unittest

from acma.console_service import Console

PLAN = {'steps': [{'id': 'R1', 'status': 'in_progress'}]}


class _Loop:
    def __init__(self, ok=True):
        self.ok = ok

    def check(self, token):
        return self.ok


class _Bridge:
    def __init__(self, accepted=True, planning=False, pending=None, steps=None):
        self.task_id = 'task-a'
        self.run_id = 'run-a2'
        self.lease_token = 'tok'
        self.accepted_plan = {'steps': list(steps if steps is not None else PLAN['steps'])}
        self.planning = planning
        self._pending = pending or []
        self.trigger_event = {'type': 'task.wake', 'source': 'switch',
                              'source_id': 'resume:task-a:sw-ba',
                              'payload': {'switch_id': 'sw-ba'}}

    def state(self):
        return {'phase': 'execute', 'plan': {'steps': self.accepted_plan['steps']},
                'pending_actions': self._pending}


class _Host:
    _samg4_recovery_context = Console._samg4_recovery_context
    _samg4_recovery_guidance = Console._samg4_recovery_guidance

    class _Switches:
        def __init__(self, rows):
            self._rows = rows

        def get(self, switch_id):
            return self._rows.get(switch_id)

    def __init__(self, binding, loop=None, active=None, rows=None):
        self._binding = binding
        self.model_loop = loop or _Loop()
        self.active = active
        self.switches = _Host._Switches(rows if rows is not None else {
            'sw-ba': {'source_goal_id': 'task-b', 'target_goal_id': 'task-a',
                      'phase': 'switch_committed', 'settled': 1}})

    def _active_samg4_binding(self, identifier):
        return self._binding


BINDING = {'goal_a': 'task-a', 'goal_b': 'task-b'}


def host(binding=BINDING, rows=None, **kw):
    bridge = _Bridge(**kw)
    h = _Host(binding, active=bridge, rows=rows)
    return h, bridge


class RecoveryGuidanceTests(unittest.TestCase):
    def test_guidance_for_bound_recovery_with_adopted_plan(self):
        h, bridge = host()
        text = h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok')
        self.assertIsNotNone(text)
        self.assertIn('当前计划已恢复并被接纳', text)

    def test_first_round_or_other_task_gets_nothing(self):
        h, bridge = host()
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-b', 'run-a2', 'tok'))

    def test_wrong_run_or_token_gets_nothing(self):
        h, bridge = host()
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-x', 'tok'))
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'bad'))

    def test_inactive_bridge_gets_nothing(self):
        h, bridge = host()
        h.active = None
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))

    def test_planning_or_pending_or_empty_plan_gets_nothing(self):
        h, bridge = host(planning=True)
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))
        h, bridge = host(pending=[{'kind': 'input'}])
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))
        h, bridge = host(steps=[])
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))

    def test_forged_wake_source_gets_nothing(self):
        h, bridge = host()
        bridge.trigger_event = dict(bridge.trigger_event)
        bridge.trigger_event['source_id'] = 'resume:task-a:other'
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))

    def test_unsettled_switch_gets_nothing(self):
        h, bridge = host(rows={'sw-ba': {'source_goal_id': 'task-b',
                                         'target_goal_id': 'task-a',
                                         'phase': 'switch_committed', 'settled': 0}})
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))

    def test_web_message_trigger_gets_nothing(self):
        h, bridge = host()
        bridge.trigger_event = {'type': 'web.message', 'source': 'user'}
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))

    def test_failed_lease_check_gets_nothing(self):
        h, bridge = host()
        h.model_loop = _Loop(ok=False)
        self.assertIsNone(h._samg4_recovery_guidance(bridge, 'task-a', 'run-a2', 'tok'))


if __name__ == '__main__':
    unittest.main()
