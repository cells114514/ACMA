import struct
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.p2_desktop_agent import BrowserSearchPolicy, NotepadPolicy, DesktopAgent, BROWSER, BROWSER_ARGS, tool_definitions


class CoordinateInjectionTests(unittest.TestCase):
    def test_authorized_capture_retains_raw_evidence_and_refuses_token_dispatch(self):
        target = {'pid': 7124, 'window_id': 2164002}
        scope = {**target, 'batch_id': 'batch-1', 'task_id': 'task-b', 'run_id': 'run-b'}
        frame = {'x': 10, 'y': 20, 'w': 60, 'h': 24}
        button = {'role': 'Button', 'label': '点击我', 'enabled': True,
                  'element_token': 'original-token', 'frame': frame, 'screenshot_frame': frame}

        class Policy:
            bounds = {}
            elements = {}

            def validate(self, tool, arguments):
                pass

            def accept(self, tool, arguments, result):
                pass

        with tempfile.TemporaryDirectory() as directory, patch('acma.control.ROOT', Path(directory)):
            image_path = Path(directory) / 'runtime' / 'p1-control' / 'fixture.png'
            image_path.parent.mkdir(parents=True)
            image_path.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\0' * 8 + struct.pack('>II', 640, 480))

            class Dispatcher:
                def __init__(self):
                    self.submissions = []

                def submit(self, spec, session):
                    self.submissions.append(spec)
                    return 'act-read'

                def wait(self, identifier, deadline):
                    return {'state': 'succeeded', 'result': {
                        **target, 'app_name': 'acma-fx-b.exe', 'window_title': 'ACMA-NFX-B-68',
                        'image_path': str(image_path), 'fresh': True, 'elements': [dict(button)]}}

            events = []
            dispatcher = Dispatcher()
            agent = DesktopAgent(None, dispatcher, Policy(), 'test', events.append)
            agent.injection_authority = lambda _tool, args: (
                scope if all(args.get(k) == v for k, v in target.items()) else None)
            result = agent.call('get_window_state', {**target, 'include_screenshot': True}, None)
            raw = next(event['result'] for event in events if event['kind'] == 'tool_result')
            self.assertEqual(raw['elements'][0]['element_token'], 'original-token')
            self.assertFalse(result['elements'][0].get('element_token'))
            self.assertFalse(agent.element_source_state['elements'][0].get('element_token'))
            self.assertEqual(result['elements'][0]['screenshot_frame'], frame)
            self.assertEqual(result['capture'], result['receipt']['action_id'])
            audit = next(event for event in events if event['kind'] == 'coordinate_token_injected')
            self.assertEqual(audit['scope'], scope)
            self.assertEqual(audit['capture'], result['capture'])
            self.assertIs(audit['original_had_token'], True)
            self.assertNotIn('original-token', repr(audit))
            with self.assertRaisesRegex(ValueError, 'coordinate_token_injected_dispatch_refused'):
                agent.call('click', {**target, 'element_token': 'original-token'}, None)
            self.assertEqual(len(dispatcher.submissions), 1)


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
