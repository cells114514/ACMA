"""propose_goal(kind=select) 缺 goal_id 的预校验（隔离，不触达真实模型/VM）。"""
import unittest

from acma.deep_agent import ToolBridge


class _Orchestration:
    def __init__(self):
        self.calls = []

    def propose(self, kind, goal_id=None, **kwargs):
        self.calls.append((kind, goal_id, kwargs.get('decision_id')))
        return {'outcome': 'accepted'}


class _Host:
    propose_goal = ToolBridge.propose_goal

    def __init__(self):
        self.orchestration = _Orchestration()
        self.decision_seed = "run-x"
        self.run_id = "run-x"
        self.lease_token = "tok"


class MissingGoalIdTests(unittest.TestCase):
    def test_blank_goal_id_is_rejected_before_orchestration(self):
        host = _Host()
        reply = host.propose_goal('select', goal_id='  ')
        self.assertEqual(reply.get('outcome'), 'rejected')
        self.assertEqual(reply.get('reason'), 'missing_goal_id')
        self.assertIn('list_goals', reply.get('instruction', ''))
        self.assertEqual(host.orchestration.calls, [], '缺 ID 不得占用编排幂等键')

    def test_missing_goal_id_none_is_rejected(self):
        host = _Host()
        reply = host.propose_goal('select')
        self.assertEqual(reply.get('reason'), 'missing_goal_id')
        self.assertEqual(host.orchestration.calls, [])

    def test_corrected_goal_id_reaches_orchestration_once(self):
        host = _Host()
        first = host.propose_goal('select', goal_id='')
        self.assertEqual(first.get('reason'), 'missing_goal_id')
        second = host.propose_goal('select', goal_id='task-b')
        self.assertEqual(second.get('outcome'), 'accepted')
        self.assertEqual(len(host.orchestration.calls), 1)
        self.assertEqual(host.orchestration.calls[0][1], 'task-b')
        self.assertEqual(host.orchestration.calls[0][2], 'run-x:propose:select')

    def test_other_kinds_are_unaffected(self):
        host = _Host()
        reply = host.propose_goal('yield')
        self.assertEqual(reply.get('outcome'), 'accepted')
        self.assertEqual(len(host.orchestration.calls), 1)


if __name__ == '__main__':
    unittest.main()
