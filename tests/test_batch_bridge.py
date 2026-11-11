import test_console as support
from test_p3 import plan
from test_model_session import FakeDispatcher
from unittest.mock import patch
import unittest


class BatchBridgeTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge
    def test_batch_executes_existing_guest_reads_with_one_parent_operation(self):
        bridge=self.bridge();bridge.engine.dispatcher=FakeDispatcher(bridge.control)
        bridge.call('plan','create_plan',plan())
        result=bridge.call('batch','execute_batch',{'actions':[{'tool':'list_apps','arguments':{}},{'tool':'get_screen_size','arguments':{}}]})
        self.assertEqual(result['status'],'completed');self.assertEqual(result['completed_count'],2)
        self.assertTrue(all(s['result']['event_id'] for s in result['steps']))
        self.assertEqual(bridge.engine.agent.current_operation['tool'],'execute_batch')
        self.assertEqual(bridge.engine.agent.current_operation['call_status'],'finished')

    def test_changed_goal_interrupts_next_batch_step(self):
        bridge=self.bridge();dispatcher=FakeDispatcher(bridge.control);bridge.engine.dispatcher=dispatcher
        bridge.call('plan','create_plan',plan());bridge.decision_revision=1
        original=dispatcher.submit
        def submit(spec,task):
            result=original(spec,task)
            bridge.engine.user_requests.append('new goal')
            return result
        with patch.object(dispatcher,'submit',side_effect=submit):
            result=bridge.call('batch','execute_batch',{'actions':[{'tool':'list_apps','arguments':{}},{'tool':'get_screen_size','arguments':{}}]})
        self.assertEqual(result['completed_count'],1);self.assertEqual(result['not_executed_count'],1)
