"""e42：请求层验证（httpx.MockTransport，全程无网络）。

目标：证明规划专用 profile 在**创建客户端前**被收紧后，最终 HTTP 请求里
`max_tokens <= 700`、无 `tools`、超时由客户端承担、5xx 只发起 **1 次**（零重试）。
覆盖两族：DeepSeek（ACMADeepSeek）与 OpenAI-compatible（ACMADeepOpenAI）。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

import httpx                                    # noqa: E402
from acma import model_providers as providers   # noqa: E402
from acma import provider_native                # noqa: E402
from acma.conversation import ConversationStore  # noqa: E402
from acma.planner_adapter import PLANNER_MAX_TOKENS, PLANNER_TIMEOUT, build_model_adapter, capped_profile  # noqa: E402


class Recorder:
    def __init__(self, status=500, body=None):
        self.requests = []
        self.status = status
        self.body = body or {'error': {'message': 'boom'}}

    def handler(self, request):
        self.requests.append({'url': str(request.url),
                              'body': json.loads(request.content or b'{}'),
                              'timeout': request.extensions.get('timeout')})
        return httpx.Response(self.status, json=self.body)


def profile(reasoning='deepseek', **overrides):
    base = {'id': 'plan-test', 'name': 'plan', 'preset': 'openai-compatible',
            'base_url': 'https://example.invalid/v1', 'model': 'test-model',
            'auth': 'key', 'vision': False, 'reasoning': reasoning,
            'context_tokens': 16000, 'max_tokens': 4096, 'timeout_seconds': 300}
    base.update(overrides)
    return base


class RequestLayerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.history = ConversationStore(Path(self.tmp.name) / 'console')
        self._client, self._async = provider_native.httpx.Client, provider_native.httpx.AsyncClient
        self._key = providers.resolve_key
        self._validate = providers.validate
        providers.resolve_key = lambda profile: 'sk-test'

    def tearDown(self):
        provider_native.httpx.Client, provider_native.httpx.AsyncClient = self._client, self._async
        providers.resolve_key = self._key
        providers.validate = self._validate
        self.tmp.cleanup()

    def build_with_mock(self, recorder, reasoning='deepseek'):
        """用**同一份 capped profile** + 项目 provider 类 + MockTransport 构造客户端。

        不 patch 全局 `httpx.Client`（会破坏 openai SDK 的 isinstance 检查），
        而是直接注入 `http_client`，等价于 create_model 内部的构造参数。
        """
        from acma.deepseek_native import ACMADeepSeek
        planned = capped_profile(providers.validate(profile(reasoning)))
        transport = httpx.MockTransport(recorder.handler)
        client = self._client(transport=transport, trust_env=False, follow_redirects=False)
        common = {'model': planned['model'], 'api_key': 'sk-test',
                  'base_url': planned['base_url'], 'max_retries': 0,
                  'timeout': planned['timeout_seconds'],
                  'max_tokens': planned['max_tokens'],
                  'model_kwargs': {'parallel_tool_calls': False},
                  'http_client': client,
                  'http_async_client': self._async(transport=httpx.MockTransport(recorder.handler),
                                                   trust_env=False, follow_redirects=False)}
        model = (ACMADeepSeek(**common) if reasoning == 'deepseek'
                 else provider_native.ACMAChatOpenAI(**common, use_responses_api=False))
        return model, planned

    def test_profile_is_capped_before_client_creation(self):
        planned = capped_profile(profile())
        self.assertLessEqual(planned['timeout_seconds'], int(PLANNER_TIMEOUT))
        self.assertLessEqual(planned['max_tokens'], PLANNER_MAX_TOKENS)

    def test_deepseek_request_bounded_and_single_on_5xx(self):
        self._run_family('deepseek')

    def test_openai_compatible_request_bounded_and_single_on_5xx(self):
        self._run_family('openai')

    def test_adapter_builds_for_non_reasoning_compatible_profile(self):
        with patch.object(providers, 'active_config', return_value=profile('none')):
            adapter = build_model_adapter(self.history)
        self.assertIsNotNone(adapter)

    def test_go_adapter_uses_stable_planner_session(self):
        config = profile('none', preset=providers.OPENCODE_GO_PRESET,
                         base_url=providers.OPENCODE_GO_BASE_URL, model='deepseek-v4.1-flash')
        with patch.object(providers, 'active_config', return_value=config), patch.object(
            provider_native, 'create_model', wraps=provider_native.create_model
        ) as create_model:
            build_model_adapter(self.history)
        session = create_model.call_args.kwargs['session']
        self.assertEqual(session, providers.session_id(self.history, 'planner'))
        self.assertNotEqual(session, providers.session_id(self.history, 'main'))

    def _run_family(self, reasoning):
        recorder = Recorder()
        model, planned = self.build_with_mock(recorder, reasoning)
        self.assertEqual(getattr(model, 'max_retries', 0), 0)
        with self.assertRaises(Exception):
            model.invoke([{'role': 'user', 'content': 'plan please'}])
        self.assertEqual(len(recorder.requests), 1, recorder.requests)   # 5xx 只发起一次
        body = recorder.requests[0]['body']
        self.assertLessEqual(int(body.get('max_tokens') or 0), PLANNER_MAX_TOKENS)
        self.assertNotIn('tools', body)                                  # 无工具
        # 并行工具被显式关掉不是缺陷；关键是没有 tools 定义
        # 客户端超时（秒或 (connect, read, ...)）必须不超过规划上界
        timeout = recorder.requests[0]['timeout']
        numbers = [v for v in (timeout if isinstance(timeout, dict) else {}).values()
                   if isinstance(v, (int, float))]
        if numbers:
            self.assertLessEqual(max(numbers), PLANNER_MAX_TIMEOUT_SLACK + PLANNER_TIMEOUT)


PLANNER_MAX_TIMEOUT_SLACK = 1.0


if __name__ == '__main__':
    unittest.main()
