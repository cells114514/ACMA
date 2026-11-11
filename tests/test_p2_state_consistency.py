import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.p2_context import bounded_context, summarize
from acma.p2_desktop_agent import BrowserSearchPolicy, DesktopAgent
import test_p2_replace_field as replacement

TARGET = {'pid': 1, 'window_id': 2}


class Dispatcher:
    def __init__(self, submit_error=None, wait_error=None):
        self.submit_error = submit_error
        self.wait_error = wait_error
        self.calls = []

    def submit(self, spec, session):
        self.calls.append(spec)
        if self.submit_error:
            raise self.submit_error
        return 'queued-text-1'

    def wait(self, identifier, deadline):
        if self.wait_error:
            raise self.wait_error
        return {'state': 'unverified', 'result': {}}


class StateConsistencyTests(unittest.TestCase):
    def agent(self, dispatcher=None):
        policy = BrowserSearchPolicy('奇麒麟')
        policy.windows[(1, 2)] = 'ACMA Browser Control Test - Edge'
        policy.accept('bring_to_front', TARGET, {'landed_on_target': True, 'now_fg_hwnd': '0x2'})
        agent = DesktopAgent(None, dispatcher, policy, 'state-test', lambda e: None)
        self.read(agent, 's1:0')
        return agent

    def read(self, agent, token):
        state = {**TARGET, 'window_title': 'ACMA Browser Control Test - Edge',
                 'snapshot_id': token.split(':')[0], 'elements': [
            {'role': 'Edit', 'label': '地址和搜索栏', 'enabled': True,
             'value': 'file:///C:/Program%20Files/ACMA/tests/browser-control.html', 'element_token': token}]}
        agent.policy.accept('get_window_state', TARGET, state)
        agent.remember_read('get_window_state', TARGET, state)

    def test_explicit_no_screenshot_read_reuses_fresh_cache_but_forced_refresh_does_not(self):
        a=self.agent()
        self.assertIsNotNone(a.cached_read('get_window_state',{**TARGET,'include_screenshot':False}))
        self.assertIsNone(a.cached_read('get_window_state',{**TARGET,'include_screenshot':False,'force_refresh':True}))
        self.assertIsNone(a.cached_read('get_window_state',{**TARGET,'include_screenshot':True}))
        self.assertIsNone(a.cached_read('get_window_state',{**TARGET,'max_elements':240}))

    def test_queue_rejection_does_not_invent_pending_input(self):
        a = self.agent(Dispatcher(submit_error=ValueError('admission rejected')))
        with self.assertRaises(ValueError):
            a.call('type_text', {**TARGET, 'text': '奇麒麟'}, 999)
        self.assertEqual(a.pending_input, {})
        self.assertEqual(a.current_operation['text_dispatch_status'], 'not_dispatched')
        self.assertEqual(a.current_operation['call_status'], 'finished')
        self.assertEqual(a.current_operation['outcome'], 'refused')
        self.assertNotIn('in progress', str(a.focus))

    def test_admitted_timeout_retains_identity_and_blocks_repeat(self):
        a = self.agent(Dispatcher(wait_error=TimeoutError('wait timed out')))
        with self.assertRaises(TimeoutError):
            a.call('type_text', {**TARGET, 'text': '奇麒麟'}, 999)
        self.assertEqual(a.pending_input[(1, 2)]['action_id'], 'queued-text-1')
        self.assertEqual(a.pending_input[(1, 2)]['status'], 'unknown')
        self.assertEqual(a.current_operation['text_dispatch_status'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'Repeated text'):
            a.call('type_text', {**TARGET, 'text': '奇麒麟'}, 999)
        self.assertEqual(len(a.dispatcher.calls), 1)

    def test_uncertain_admission_is_unknown_not_preparation_failure(self):
        a = self.agent(Dispatcher(submit_error=OSError('connection lost')))
        with self.assertRaises(OSError):
            a.call('type_text', {**TARGET, 'text': '奇麒麟'}, 999)
        self.assertEqual(a.pending_input[(1, 2)]['dispatch_status'], 'unknown')
        self.assertEqual(a.current_operation['text_dispatch_status'], 'unknown')

    def test_preparation_failure_preserves_previous_input_record(self):
        a = replacement.ReplacementTests().agent(fail='press_key')
        previous = {'text': '奇麒麟', 'status': 'mismatch', 'action_id': 'old-input',
                    'operation_id': 'previous', 'dispatch_status': 'returned'}
        a.pending_input[(1, 2)] = copy.deepcopy(previous)
        result = a.call('replace_field', replacement.ReplacementTests().args(), 999)
        self.assertEqual(a.pending_input[(1, 2)]['action_id'], 'old-input')
        self.assertEqual(a.pending_input[(1, 2)]['operation_id'], 'previous')
        self.assertEqual(a.pending_input[(1, 2)]['status'], 'mismatch')
        self.assertEqual(result['execution']['text_dispatch_status'], 'not_dispatched')
        self.assertEqual(result['execution']['preparation_status'], 'failed_before_text')
        self.assertEqual(result['operation']['call_status'], 'finished')
        self.assertFalse(any(t == 'type_text' for t, _ in a.calls))

    def test_invalidation_removes_registry_and_tokens_then_fresh_read_restores(self):
        a = self.agent()
        a.invalidate_references()
        self.assertEqual(a.policy.elements, {})
        self.assertNotIn('element_token', a.observation['elements'][0])
        self.assertIsNone(a.cached_read('get_window_state', TARGET))
        with self.assertRaisesRegex(ValueError, 'stale_element_token'):
            a.check_action('click', {**TARGET, 'element_token': 's1:0'})

    def test_replacement_type_admission_rejected_preserves_old_input(self):
        a = replacement.ReplacementTests().agent()
        previous = {'text': '奇麒麟', 'status': 'mismatch', 'action_id': 'old-input',
                    'operation_id': 'previous', 'dispatch_status': 'returned'}
        a.pending_input[(1, 2)] = copy.deepcopy(previous)
        a.dispatcher = Dispatcher(submit_error=ValueError('activation expired at admission'))
        original = a._call_once
        a._call_once = lambda tool, args, deadline: (
            DesktopAgent._call_once(a, tool, args, deadline) if tool == 'type_text'
            else original(tool, args, deadline))
        result = a.call('replace_field', replacement.ReplacementTests().args(), 999)
        self.assertEqual(a.pending_input[(1, 2)]['action_id'], 'old-input')
        self.assertEqual(a.pending_input[(1, 2)]['status'], 'mismatch')
        self.assertEqual(result['execution']['preparation_status'], 'failed_before_text')
        self.assertEqual(result['execution']['text_dispatch_status'], 'not_dispatched')
        self.assertEqual(result['operation']['outcome'], 'refused')

    def test_replacement_uncertain_admission_never_claims_not_sent(self):
        a = replacement.ReplacementTests().agent()
        a.dispatcher = Dispatcher(submit_error=OSError('queue response lost'))
        original = a._call_once
        a._call_once = lambda tool, args, deadline: (
            DesktopAgent._call_once(a, tool, args, deadline) if tool == 'type_text'
            else original(tool, args, deadline))
        result = a.call('replace_field', replacement.ReplacementTests().args(), 999)
        self.assertEqual(result['execution']['text_dispatch_status'], 'unknown')
        self.assertNotEqual(result['execution']['preparation_status'], 'failed_before_text')
        self.assertEqual(result['operation']['outcome'], 'unknown')
        self.assertEqual(a.pending_input[(1, 2)]['status'], 'unknown')
        self.read(a, 's2:0')
        a.check_action('click', {**TARGET, 'element_token': 's2:0'})
        with self.assertRaises(ValueError):
            a.check_action('click', {**TARGET, 'element_token': 's1:0'})

    def test_model_view_drops_old_tokens_but_preserves_raw_audit(self):
        a = self.agent()
        raw = {'call': {'tool': 'click', 'arguments': {**TARGET, 'element_token': 's1:0'}},
               'result': {'verification': {'status': 'unknown'}}}
        observation = copy.deepcopy(a.observation)
        observation.update(fresh=False, tokens_valid=False)
        context, _ = bounded_context({'current_operation': {'call_status': 'finished'}},
            [raw], observation, a.focus, object(), '')
        self.assertNotIn('element_token', context['current_observation']['elements'][0])
        self.assertEqual(context['current_observation']['elements'][0]['value'], observation['elements'][0]['value'])
        historical = context['history'][0]['call']
        self.assertNotIn('element_token', historical['arguments'])
        self.assertFalse(historical['historical_reference']['actionable'])
        self.assertEqual(raw['call']['arguments']['element_token'], 's1:0')
        self.assertEqual(context['current_operation']['call_status'], 'finished')


if __name__ == '__main__':
    unittest.main()
