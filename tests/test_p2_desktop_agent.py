import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.p2_desktop_agent import BrowserSearchPolicy, NotepadPolicy, DesktopAgent, BROWSER, BROWSER_ARGS, tool_definitions


class PrimitiveAgentTests(unittest.TestCase):
    def setUp(self):
        self.policy = BrowserSearchPolicy('电肚蛙')
        self.target = {'pid': 1, 'window_id': 2}
        self.policy.accept('list_windows', {}, {'windows': [{'app_name': 'msedge.exe', **self.target,
                                 'title': 'ACMA Browser Control Test - Edge'}]})

    def test_input_requires_model_selected_activation(self):
        with self.assertRaisesRegex(ValueError, 'explicitly activate'):
            self.policy.validate('type_text', {**self.target, 'text': '电肚蛙'})
        self.policy.accept('bring_to_front', self.target, {'landed_on_target': True, 'now_fg_hwnd': '0x2'})
        self.policy.validate('type_text', {**self.target, 'text': '电肚蛙'})

    def test_unknown_targets_and_personal_app_launch_rejected(self):
        with self.assertRaises(ValueError):
            self.policy.validate('bring_to_front', {'pid': 5, 'window_id': 6})
        with self.assertRaises(ValueError):
            self.policy.validate('launch_app', {'name': 'QQ.exe', 'additional_arguments': []})
        self.policy.validate('launch_app', {'name': BROWSER, 'additional_arguments': BROWSER_ARGS})

    def test_primitive_tools_have_no_task_sequence_macros(self):
        names = {t['name'] for t in tool_definitions()}
        self.assertTrue({'bring_to_front', 'press_key', 'type_text', 'get_window_state', 'launch_app'} <= names)
        self.assertFalse({'focus_address', 'type_query', 'submit_search'} & names)

    def test_notepad_accepts_real_launch_window_and_exact_body(self):
        policy = NotepadPolicy(r'C:\test\ACMA-P1-test.txt', '中文 ABC')
        policy.accept('launch_app', policy.describe()['launch'], {'pid': 1,
            'windows': [{'window_id': 2, 'title': 'ACMA-P1-test - 记事本'}]})
        policy.validate('bring_to_front', self.target)
        policy.accept('bring_to_front', self.target, {'landed_on_target': True, 'now_fg_hwnd': '0x2'})
        policy.validate('type_text', {**self.target, 'text': '中文 ABC'})
        with self.assertRaises(ValueError): policy.validate('type_text', {**self.target, 'text': 'other'})
        self.assertTrue(policy.verified({'window_title': 'ACMA-P1-test - 记事本',
             'elements': [{'role': 'Edit', 'enabled': True, 'value': '中文 ABC'}]}))

    def test_notepad_profile_does_not_authorize_browser_windows(self):
        policy = NotepadPolicy(r'C:\test\ACMA-P1-test.txt', '中文 ABC')
        policy.accept('list_windows', {}, {'windows': [{'app_name': 'msedge.exe', **self.target,
                               'title': 'ACMA Browser Control Test - Edge'}]})
        self.assertEqual(policy.windows, {})

    def test_blocker_can_be_inspected_without_becoming_a_write_target(self):
        blocker={'pid':50,'window_id':60}
        self.policy.accept('list_windows',{}, {'windows':[{**blocker,'app_name':'MusNotification.exe','title':'Restart required'}]})
        self.policy.validate('get_window_state',blocker)
        self.policy.validate('get_focus_state',blocker)
        self.policy.accept('get_window_state',blocker,{'window_title':'Restart required','elements':[]})
        self.assertNotIn((50,60),self.policy.windows)
        for tool,args in [('bring_to_front',blocker),('click',{**blocker,'element_token':'fake'})]:
            with self.assertRaises(ValueError):self.policy.validate(tool,args)

    def test_stale_token_and_post_navigation_input_blocked(self):
        self.policy.accept('bring_to_front', self.target, {'landed_on_target': True, 'now_fg_hwnd': '0x2'})
        self.policy.accept('get_window_state', self.target, {'window_title': 'ACMA Browser Control Test - Edge',
                  'elements': [{'element_token': 'fresh', 'enabled': True, 'label': '地址和搜索栏'}]})
        click = {**self.target, 'element_token': 'fresh'}
        self.policy.validate('click', click)
        self.policy.accept('click', click, {})
        with self.assertRaises(ValueError):
            self.policy.validate('click', click)
        self.policy.accept('press_key', {**self.target, 'key': 'enter', 'modifiers': []}, {})
        with self.assertRaisesRegex(ValueError, 'observation only'):
            self.policy.validate('type_text', {**self.target, 'text': '电肚蛙'})

    def test_url_alone_does_not_confirm_results(self):
        state = {'elements': [{'role': 'Document', 'value': 'https://www.bing.com/search?q=电肚蛙'}]}
        self.assertFalse(self.policy.verified(state))
        state['elements'].append({'role': 'Hyperlink', 'label': '电肚蛙 搜索结果'})
        self.assertTrue(self.policy.verified(state))

    def test_wrong_or_unobserved_address_cannot_be_submitted(self):
        self.policy.accept('bring_to_front', self.target, {'landed_on_target': True, 'now_fg_hwnd': '0x2'})
        enter = {**self.target, 'key': 'enter', 'modifiers': []}
        with self.assertRaisesRegex(ValueError, 'readback'):
            self.policy.validate('press_key', enter)
        for value in ['file:///page电肚蛙.html', '电肚蛙']:
            self.policy.accept('get_window_state', self.target, {
                'window_title': 'ACMA Browser Control Test - Edge',
                'elements': [{'role': 'Edit', 'label': '地址和搜索栏', 'value': value}]})
            if value != '电肚蛙':
                with self.assertRaises(ValueError): self.policy.validate('press_key', enter)
            else:
                self.policy.validate('press_key', enter)

    def test_policy_refusal_returns_to_model_without_repair_or_dispatch(self):
        class Model:
            def __init__(self): self.calls = 0
            def complete(self, system, context, schema):
                self.calls += 1
                if self.calls == 1:
                    return {'decision': {'tool': 'bring_to_front', 'arguments': {'pid': 999, 'window_id': 999}}}
                assert context['history'][-1]['result']['dispatched'] is False
                return {'decision': {'tool': 'ask_human', 'arguments': {}}}
        class Dispatcher:
            def mode(self): return 'running'
            def submit(self, *args): raise AssertionError('Refused calls must not execute')
        events = []
        result = DesktopAgent(Model(), Dispatcher(), self.policy, 'test', events.append).run('测试')
        self.assertEqual(result['state'], 'needs_human')
        self.assertIn('policy_refusal', [e['kind'] for e in events])

    def test_controller_does_not_synthesize_intermediate_tools(self):
        class Model:
            def complete(self, system, context, schema):
                return {'decision': {'tool': 'ask_human', 'arguments': {}}}
        class Dispatcher:
            def mode(self): return 'running'
            def submit(self, *args): raise AssertionError('No model-selected action')
        events = []
        result = DesktopAgent(Model(), Dispatcher(), self.policy, 'test', events.append).run('任意目标')
        self.assertEqual(result['state'], 'needs_human')
        self.assertEqual([e['kind'] for e in events], ['context_budget', 'model_request', 'model_decision'])


if __name__ == '__main__':
    unittest.main()
