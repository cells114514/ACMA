import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.p2_deepseek_model import DeepSeekChatModel, DeepSeekProtocolError, DeepSeekResponseError, DeepSeekHTTPError, ENDPOINT, load_api_key
from acma.p2_desktop_agent import SYSTEM, tool_schema


def response(content=None, finish='stop'):
    return {'choices': [{'finish_reason': finish, 'message': {
        'content': json.dumps({'decision': {'tool': 'finish', 'arguments': {}}}) if content is None else content,
        'reasoning_content': 'private reasoning should not be logged'}}],
        'usage': {'prompt_tokens': 321, 'completion_tokens': 12, 'total_tokens': 333,
                  'prompt_cache_hit_tokens': 100, 'prompt_cache_miss_tokens': 221}}


class DeepSeekTests(unittest.TestCase):
    def test_json_mode_adds_required_json_instruction_when_missing(self):
        opener=MagicMock();opener.open.return_value=io.BytesIO(json.dumps(response()).encode())
        with patch('acma.p2_deepseek_model.build_opener',return_value=opener):self.model().complete('只输出结果',{},tool_schema())
        payload=json.loads(opener.open.call_args.args[0].data)
        self.assertIn('JSON',payload['messages'][0]['content'])

    def test_http_error_keeps_safe_category_but_omits_messages_and_credentials(self):
        body={'error':{'type':'invalid_request_error','param':'response_format','code':None,
                       'message':'messages must contain json; PRIVATE-CONTENT secret-placeholder'}}
        opener=MagicMock();opener.open.side_effect=HTTPError(ENDPOINT,400,'bad',{},io.BytesIO(json.dumps(body).encode()))
        with patch('acma.p2_deepseek_model.build_opener',return_value=opener),self.assertRaises(DeepSeekHTTPError) as caught:
            self.model().complete(SYSTEM,{},tool_schema())
        self.assertEqual(caught.exception.diagnostic['failure_category'],'json_output_requirement')
        self.assertEqual(caught.exception.diagnostic['api_error_param'],'response_format')
        self.assertNotIn('PRIVATE-CONTENT',str(caught.exception)+json.dumps(caught.exception.diagnostic))
        self.assertEqual(opener.open.call_count,1)

    def model(self, **kwargs):
        with patch('acma.p2_deepseek_model.load_api_key', return_value='test-placeholder-not-a-real-key'):
            return DeepSeekChatModel(**kwargs)

    def invoke(self, data, **kwargs):
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(json.dumps(data).encode())
        with patch('acma.p2_deepseek_model.build_opener', return_value=opener):
            result = self.model(**kwargs).complete(SYSTEM, {'goal': 'synthetic'}, tool_schema())
        return result, opener

    def test_request_preserves_system_context_and_uses_official_json_mode(self):
        result, opener = self.invoke(response())
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, ENDPOINT)
        body = json.loads(request.data)
        self.assertEqual(body['model'], 'deepseek-flash')
        self.assertEqual(body['messages'][0], {'role': 'system', 'content': SYSTEM})
        from acma.response_protocol import prompt_schema
        self.assertEqual(json.loads(body['messages'][1]['content']), {'goal': 'synthetic','response_schema':prompt_schema(tool_schema())})
        self.assertEqual(body['response_format'], {'type': 'json_object'})
        self.assertEqual(body['thinking'], {'type': 'disabled'})
        self.assertNotIn('seed', body)
        self.assertNotIn('tools', body)  # Same ACMA JSON decision protocol as Qwen.
        self.assertTrue(request.get_header('Authorization').startswith('Bearer '))
        self.assertEqual(result['usage']['source'], 'deepseek_official')
        self.assertEqual(result['usage']['prompt_cache_hit_tokens'], 100)
        self.assertNotIn('private reasoning', json.dumps(result))
        self.assertNotIn('test-placeholder', json.dumps(result))
        self.assertEqual(opener.open.call_count, 1)

    def test_enabled_thinking_is_explicit_and_budgeted(self):
        _, opener = self.invoke(response(), thinking='enabled', max_tokens=8192)
        body = json.loads(opener.open.call_args.args[0].data)
        self.assertEqual(body['thinking']['type'], 'enabled')
        self.assertEqual(body['max_tokens'], 8192)

    def test_http_failures_are_sanitized_and_never_retried(self):
        for status in (302, 401, 402, 429, 500):
            with self.subTest(status=status):
                opener = MagicMock()
                opener.open.side_effect = HTTPError(ENDPOINT, status, 'sensitive server message', {},
                                                   io.BytesIO(b'private response body'))
                with patch('acma.p2_deepseek_model.build_opener', return_value=opener):
                    with self.assertRaises(RuntimeError) as caught:
                        self.model().complete(SYSTEM, {}, tool_schema())
                self.assertNotIn('private', str(caught.exception))
                self.assertNotIn('sensitive', str(caught.exception))
                self.assertEqual(opener.open.call_count, 1)

    def test_timeout_is_not_retried(self):
        opener = MagicMock()
        opener.open.side_effect = TimeoutError('private diagnostic')
        with patch('acma.p2_deepseek_model.build_opener', return_value=opener):
            with self.assertRaisesRegex(RuntimeError, 'no retry'):
                self.model().complete(SYSTEM, {}, tool_schema())
        self.assertEqual(opener.open.call_count, 1)

    def test_blank_truncated_and_malformed_outputs_rejected(self):
        for data in (response(' '), response('{}', 'length'), response('not json'),
                     {'choices': []}, {'choices': [{'finish_reason': 'stop', 'message': None}]}):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.invoke(data)

    def test_response_failure_reasons_are_distinct_and_keep_safe_metadata(self):
        cases=[(response(' ',finish='stop'),'empty_content'),
               (response('{}',finish='length'),'output_limit_reached'),
               (response('{}',finish='content_filter'),'content_filtered'),
               (response('{}',finish='insufficient_system_resource'),'response_not_completed'),
               (response('not JSON PRIVATE TEXT'),'invalid_decision_json'),
               ({'choices':[]},'missing_choices'),
               ({'choices':[None]},'invalid_choice'),
               ({'choices':[{'finish_reason':'stop','message':None}]},'invalid_message')]
        null=response();null['choices'][0]['message']['content']=None;cases.append((null,'null_content'))
        typed=response();typed['choices'][0]['message']['content']=[];cases.append((typed,'invalid_content_type'))
        called=response();called['choices'][0]['message']['tool_calls']=[{'arguments':'PRIVATE TOOL BODY'}];cases.append((called,'unexpected_tool_calls'))
        old_called=response();old_called['choices'][0]['message']['function_call']={'name':'PRIVATE NAME'};cases.append((old_called,'unexpected_tool_calls'))
        strange=response();strange['choices'][0]['finish_reason']={'private':'PRIVATE REASON'};cases.append((strange,'response_not_completed'))
        for data,code in cases:
            with self.subTest(code=code),self.assertRaises(DeepSeekResponseError) as caught:self.invoke(data,thinking='enabled')
            d=caught.exception.diagnostic
            self.assertEqual(d['code'],code);self.assertEqual(d['max_tokens'],1024)
            self.assertEqual(d['thinking'],'enabled');self.assertEqual(d['reasoning_effort'],'high')
            self.assertFalse(d['action_dispatched']);self.assertFalse(d['automatic_retry'])
            self.assertNotIn('PRIVATE',json.dumps(d));self.assertNotIn('private reasoning',json.dumps(d))

    def test_length_failure_preserves_usage_and_reasoning_counts_without_reasoning_text(self):
        data=response('{}',finish='length')
        data['usage']['completion_tokens_details']={'reasoning_tokens':10,'private':'PRIVATE VALUE'}
        with self.assertRaises(DeepSeekResponseError) as caught:self.invoke(data)
        d=caught.exception.diagnostic
        self.assertEqual(d['finish_reason'],'length');self.assertTrue(d['has_reasoning_content'])
        self.assertEqual(d['usage']['completion_tokens'],12)
        self.assertEqual(d['usage']['completion_tokens_details'],{'reasoning_tokens':10})
        self.assertNotIn('PRIVATE',json.dumps(d));self.assertNotIn('private reasoning',json.dumps(d))

    def test_malformed_response_bytes_do_not_log_body_or_retry(self):
        for raw in (b'PRIVATE PROVIDER BODY',b'\xff'):
            opener=MagicMock();opener.open.return_value=io.BytesIO(raw)
            with patch('acma.p2_deepseek_model.build_opener',return_value=opener),self.assertRaises(DeepSeekResponseError) as caught:
                self.model().complete(SYSTEM,{},tool_schema())
            self.assertEqual(caught.exception.diagnostic['code'],'invalid_response_json')
            self.assertEqual(opener.open.call_count,1);self.assertNotIn('PRIVATE',str(caught.exception))

    def test_invalid_tools_and_parameters_rejected_before_controller(self):
        for decision in ({'tool': 'shell', 'arguments': {}},
                         {'tool': 'finish', 'arguments': {'unexpected': True}},
                         {'tool': 'bring_to_front', 'arguments': {'pid': True, 'window_id': 1}},
                         {'tool': 'scroll', 'arguments': {'pid': 1, 'window_id': 2, 'direction': 'down', 'amount': 11}}):
            with self.subTest(decision=decision):
                with self.assertRaises(ValueError):
                    self.invoke(response(json.dumps({'decision': decision})))

    def test_valid_enter_decision_is_parsed_without_dispatching(self):
        decision = {'tool': 'press_key', 'arguments': {'pid': 1, 'window_id': 2,
                                                     'key': 'enter', 'modifiers': []}}
        result, _ = self.invoke(response(json.dumps({'decision': decision})))
        self.assertEqual(result['decision'], decision)

    def test_invalid_envelope_reports_structure_and_usage_without_values(self):
        with self.assertRaises(DeepSeekProtocolError) as caught:
            self.invoke(response(json.dumps({'tool': 'finish', 'arguments': {}, 'note': 'PRIVATE VALUE'})))
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic['top_fields'], {'tool': 'str', 'arguments': 'dict', 'note': 'str'})
        self.assertEqual(diagnostic['usage']['prompt_tokens'], 321)
        self.assertNotIn('PRIVATE VALUE', json.dumps(diagnostic))

    def test_request_size_refused_before_network(self):
        with patch('acma.p2_deepseek_model.build_opener') as build:
            with self.assertRaisesRegex(ValueError, 'no inference dispatched'):
                self.model().complete(SYSTEM, {'goal': 'x' * 66000}, tool_schema())
        build.assert_not_called()

    def test_oversized_response_rejected(self):
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(b'x' * 1048577)
        with patch('acma.p2_deepseek_model.build_opener', return_value=opener):
            with self.assertRaisesRegex(ValueError, '1 MiB'):
                self.model().complete(SYSTEM, {}, tool_schema())

    def test_redirect_handler_blocks_other_hosts(self):
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(json.dumps(response()).encode())
        with patch('acma.p2_deepseek_model.build_opener', return_value=opener) as build:
            self.model().complete(SYSTEM, {}, tool_schema())
        handler = build.call_args.args[1]
        self.assertIsNone(handler.redirect_request(None, None, 302, 'redirect', {}, 'https://other.example'))

    def test_missing_key_fails_locally_without_network(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True), \
                patch('acma.p2_deepseek_model.key_path', return_value=Path(directory) / 'missing'), \
                patch('acma.p2_deepseek_model.build_opener') as build:
            with self.assertRaisesRegex(ValueError, 'not configured'):
                DeepSeekChatModel()
        build.assert_not_called()

    def test_environment_key_overrides_storage_and_is_not_echoed(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test-only-placeholder'}), \
                patch('acma.p2_deepseek_model.key_path') as path:
            self.assertEqual(load_api_key(), 'test-only-placeholder')
        path.assert_not_called()
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test bad key'}):
            with self.assertRaises(ValueError) as caught:
                load_api_key()
        self.assertNotIn('test bad key', str(caught.exception))

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI roundtrip')
    def test_real_dpapi_roundtrip_with_synthetic_secret(self):
        # Uses a fake marker only. No user credential or network is accessed.
        child_env = os.environ.copy()
        # A PowerShell 7 parent can export an incompatible module path to Windows PowerShell.
        child_env['PSModulePath'] = str(Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/Modules')
        proc = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
            "ConvertTo-SecureString 'acma-synthetic-not-an-api-key' -AsPlainText -Force | ConvertFrom-SecureString"],
            capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW, env=child_env)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors='replace'))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'synthetic.dpapi'
            path.write_bytes(proc.stdout.strip())
            with patch.dict(os.environ, {}, clear=True), patch('acma.p2_deepseek_model.key_path', return_value=path):
                self.assertEqual(load_api_key(), 'acma-synthetic-not-an-api-key')


if __name__ == '__main__':
    unittest.main()
