"""SAMG-4b 候选规划 provider adapter（首版，默认关闭，只走注入的 transport）。

设计约束（与设计文档 §16.4 一致）：
- **复用公开模型配置**：`model_providers.active_config(history)` 取当前 provider/profile；
  只记录 profile/preset/model 名称与脱敏错误类型，**不输出密钥、不输出原始正文**；
- **专用非工具调用**：单一 system 前缀 + 有界目标正文 + 有界步骤摘要，无工具、无对话历史、
  无附件、无客户机观察；
- **传输层超时**：调用方传入 `timeout`；`max_retries=0`。这是**传输参数**，不是硬取消保证；
- **单槽**：由 `CandidatePlanner.claim()` 保证一次只有一个在途作业；
- **未知结果不重放**：超时/传输异常 ⇒ 抛错 ⇒ 作业 `failed`/`abandoned`，不自动重试；
- **usage 独立分类**：有 usage 就累加；**缺失记 `usage_missing` 而不是零**；
- 没有注入 transport ⇒ `adapter_unavailable`，**零外发**（fake transport 用于测试）。
"""
from __future__ import annotations

import json

from .planner_gate import GATE
from .p3_state import STEP_ID_PATTERN

SYSTEM_PREFIX = ('你是任务规划器。只输出 JSON：{"steps":[{"id","title","estimated_cost","depends_on"}]}。'
                 f'每个步骤 id 必须匹配 {STEP_ID_PATTERN}，例如 read-time；依赖项使用对应步骤 id。'
                 '不要输出解释、不要调用工具、不要引用历史对话或截图。')

PLANNER_TIMEOUT = 30.0
PLANNER_MAX_TOKENS = 700

MAX_STEPS = 8
MAX_TITLE = 120
MAX_GOAL_CHARS = 1200
MAX_CONTEXT_STEPS = 20


class AdapterHTTPError(RuntimeError):
    pass


class AdapterUnavailable(RuntimeError):
    pass


class AdapterTimeout(RuntimeError):
    pass


class AdapterTransportError(RuntimeError):
    pass


def masked_config(history):
    """只取可公开的模型配置字段；任何密钥一律不返回。"""
    try:
        from .model_providers import active_config
        config = active_config(history) or {}
    except Exception:
        config = {}
    return {'profile_id': config.get('id'), 'preset': config.get('preset'),
            'model': config.get('model'), 'vision': bool(config.get('vision'))}


class ProviderPlannerAdapter:
    """把候选规划请求接到注入的 transport（测试用 fake）。"""

    def __init__(self, history, transport=None, timeout=30.0, guard=None,
                 worker_id='planner-adapter'):
        self.history = history
        self.worker_id = worker_id
        self.guard = guard        # 调用**前**的最后一道门（验收/维护）
        self.transport = transport
        self.timeout = float(timeout)
        self.calls = 0
        self.skipped = 0
        self.blocked = 0
        self.usage = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
        self.usage_missing = 0
        self.failures = {}
        self.last_error = None

    # ---------- 请求构造（有界、无隐私） ----------
    def build_request(self, context):
        steps = context.get('steps') or []
        summary = [{'id': s.get('step_id'), 'status': s.get('status')}
                   for s in steps[:MAX_CONTEXT_STEPS]]
        payload = {'goal': (context.get('goal_text') or '')[:MAX_GOAL_CHARS],
                   'plan_revision': context.get('plan_revision'),
                   'steps': summary,
                   'limits': {'max_steps': MAX_STEPS, 'max_title': MAX_TITLE}}
        return {'model': masked_config(self.history).get('model'),
                'max_retries': 0,
                'timeout': self.timeout,
                'messages': [{'role': 'system', 'content': SYSTEM_PREFIX},
                             {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]}

    # ---------- 调用 ----------
    def _guard_ok(self):
        if self.guard is None:
            return True
        try:
            return not bool(self.guard())
        except Exception:
            return False

    def __call__(self, context):
        if not self._guard_ok():
            self.blocked += 1
            raise AdapterBlocked('planner_blocked')
        if self.transport is None:
            self.skipped += 1
            raise AdapterUnavailable('adapter_unavailable:no_transport')
        # 共享准入：登记在途（arm 路径据此拒绝），finally 必释放。
        if not GATE.try_enter(self.worker_id):
            self.blocked += 1
            raise AdapterBlocked('planner_inflight')
        try:
            return self._invoke_transport(context)
        finally:
            GATE.leave(self.worker_id)

    def _invoke_transport(self, context):
        request = self.build_request(context)
        self.calls += 1
        try:
            response = self.transport(request)
        except TimeoutError as error:
            self._fail('timeout', error)
            raise AdapterTimeout('adapter_timeout') from error
        except Exception as error:
            self._fail('transport', error)
            raise AdapterTransportError('adapter_transport_error:%s'
                                        % type(error).__name__) from error
        return self._parse(response)

    def _fail(self, kind, error):
        self.failures[kind] = self.failures.get(kind, 0) + 1
        # 只记录错误**类型**，不记录正文/密钥
        self.last_error = '%s:%s' % (kind, type(error).__name__)

    def _parse(self, response):
        usage = None
        if isinstance(response, dict):
            usage = response.get('usage')
            content = response.get('content')
        else:
            content = response
        if usage:
            for key in ('prompt_tokens', 'completion_tokens', 'total_tokens'):
                self.usage[key] += int(usage.get(key) or 0)
        else:
            self.usage_missing += 1          # 缺 usage 不当作 0
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError as error:
                self._fail('invalid_json', error)
                raise AdapterTransportError('adapter_invalid_json') from error
        if not isinstance(content, dict) or not isinstance(content.get('steps'), list):
            self._fail('invalid_response', ValueError('schema'))
            raise AdapterTransportError('adapter_invalid_response')
        steps = content['steps'][:MAX_STEPS]
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get('title'), str):
                step['title'] = step['title'][:MAX_TITLE]
        return {'steps': steps}

    # ---------- 脱敏状态 ----------
    def state(self):
        return {'calls': self.calls, 'skipped': self.skipped, 'blocked': self.blocked,
                'usage': dict(self.usage), 'usage_missing': self.usage_missing,
                'failures': dict(self.failures), 'last_error': self.last_error,
                'timeout_seconds': self.timeout, 'max_retries': 0,
                'config': masked_config(self.history)}


class SdkPlannerAdapter(ProviderPlannerAdapter):
    """走真实 SDK 构造路径（测试注入 fake SDK）。

    `sdk.chat(**kwargs)` 必须接受：`model / messages / tools=[] / max_tokens / timeout /
    max_retries`。真实 provider 的阻塞超时由 SDK 参数表达，**不承诺硬取消**；
    任何异常都归入 `timeout / connection / http / unknown` 四类，且**不可重放**。
    """

    MAX_REPLY_TOKENS = 700

    def __init__(self, history, sdk=None, timeout=PLANNER_TIMEOUT, guard=None):
        super().__init__(history, transport=None, timeout=timeout, guard=guard)
        self.sdk = sdk
        self.kwargs_seen = None

    def build_kwargs(self, context):
        request = self.build_request(context)
        return {'model': request['model'],
                'messages': request['messages'],
                'tools': [],                       # 非工具调用：显式空工具集
                'max_tokens': self.MAX_REPLY_TOKENS,
                'timeout': self.timeout,
                'max_retries': 0}

    def __call__(self, context):
        if not self._guard_ok():
            self.blocked += 1
            raise AdapterBlocked('planner_blocked')
        if self.sdk is None:
            self.skipped += 1
            raise AdapterUnavailable('adapter_unavailable:no_sdk')
        if not GATE.try_enter(self.worker_id):
            self.blocked += 1
            raise AdapterBlocked('planner_inflight')
        try:
            return self._invoke_sdk(context)
        finally:
            GATE.leave(self.worker_id)

    def _invoke_sdk(self, context):
        kwargs = self.build_kwargs(context)
        self.kwargs_seen = kwargs
        self.calls += 1
        try:
            response = self.sdk.chat(**kwargs)
        except TimeoutError as error:
            self._fail('timeout', error)
            raise AdapterTimeout('adapter_timeout') from error
        except ConnectionError as error:
            self._fail('connection', error)
            raise AdapterTransportError('adapter_connection_error') from error
        except Exception as error:
            name = type(error).__name__.lower()
            kind = 'http' if 'http' in name or getattr(error, 'status_code', None) else 'unknown'
            self._fail(kind, error)
            raise (AdapterHTTPError if kind == 'http' else AdapterTransportError)(
                'adapter_%s_error' % kind) from error
        return self._parse(response)


# ---- 真实 provider 入口（复用项目现有工厂，默认不启用） ----

SUPPORTED_REASONING = {'none', 'deepseek', 'openai', 'qwen', 'llamacpp'}


def capped_profile(config):
    """在**创建客户端之前**把 validated profile 收到规划上界（请求层生效的前提）。"""
    profile = dict(config or {})
    try:
        profile['timeout_seconds'] = max(1, min(int(profile.get('timeout_seconds') or 30),
                                                int(PLANNER_TIMEOUT)))
    except (TypeError, ValueError):
        profile['timeout_seconds'] = int(PLANNER_TIMEOUT)
    try:
        profile['max_tokens'] = max(32, min(int(profile.get('max_tokens') or 700),
                                            PLANNER_MAX_TOKENS))
    except (TypeError, ValueError):
        profile['max_tokens'] = PLANNER_MAX_TOKENS
    if profile['max_tokens'] >= int(profile.get('context_tokens') or 2048):
        profile['context_tokens'] = profile['max_tokens'] * 4
    return profile


def _default_factory(history):
    """用项目真实入口构建**次级单用途模型**：`active_config` + `provider_native.create_model`。

    不绑定工具、不共享主执行 superstep；`create_model` 已把 `max_retries=0`、`timeout`、
    `max_tokens` 与 `parallel_tool_calls=False` 落到客户端。未知 provider ⇒ fail closed。
    """
    from .model_providers import OPENCODE_GO_PRESET, active_config, session_id
    from .provider_native import create_model
    from .provider_native import configure_model

    config = active_config(history) or {}
    reasoning = config.get('reasoning')
    if reasoning not in SUPPORTED_REASONING:
        raise AdapterUnavailable('provider_unsupported:%s' % reasoning)
    session = session_id(history, 'planner') if config.get('preset') == OPENCODE_GO_PRESET else None
    base = create_model(capped_profile(config), session=session)
    # 用项目既有的 configure_model 施加**规划专用**上界：
    # timeout = min(profile.timeout_seconds, 规划 30s)，max_tokens <= 700；
    # max_retries 已在 create_model 里固定为 0；思考默认关闭（与主执行策略一致的"辅助模型"口径）。
    planned = configure_model(base, {'thinking': 'disabled', 'reasoning_effort': 'none'},
                              timeout=min(float(config.get('timeout_seconds') or PLANNER_TIMEOUT),
                                          PLANNER_TIMEOUT),
                              max_tokens=min(int(config.get('max_tokens') or PLANNER_MAX_TOKENS),
                                             PLANNER_MAX_TOKENS))
    return planned


class AdapterBlocked(RuntimeError):
    """验收/维护门在**调用前**判定禁止次级发起（不重放、不排队）。"""


class ModelSdkShim:
    """把 langchain 模型适配成 adapter 需要的 `chat(**kwargs)` 形状。

    只用 `messages`；`tools` 必须为空（非工具调用）。传输超时/重试由模型自身参数承担，
    kwargs 里的 `timeout`/`max_retries` 仅作**断言与诊断**，不重复注入客户端。
    """

    def __init__(self, model, history=None):
        self.model = model
        self.history = history

    def chat(self, model=None, messages=None, tools=None, max_tokens=None,
             timeout=None, max_retries=None):
        if tools:
            raise AdapterUnavailable('tools_not_allowed')
        # 规划专用上界由**模型实例**承担（create_model + configure_model 已写入客户端）；
        # 这里显式校验，避免"只传 kwargs 却丢弃"的假验证。
        if max_retries not in (None, 0):
            raise AdapterUnavailable('retries_not_allowed')
        effective_tokens = getattr(self.model, 'max_tokens', None)
        if max_tokens is not None and effective_tokens is not None and effective_tokens > max_tokens:
            raise AdapterUnavailable('max_tokens_exceeds_planner_bound')
        response = self.model.invoke(messages or [], )
        usage = getattr(response, 'usage_metadata', None)
        content = getattr(response, 'content', response)
        payload = {'content': content}
        if usage:
            payload['usage'] = {'prompt_tokens': usage.get('input_tokens', 0),
                                'completion_tokens': usage.get('output_tokens', 0),
                                'total_tokens': usage.get('total_tokens', 0)}
        return payload


def build_model_adapter(history, factory=None, timeout=PLANNER_TIMEOUT, guard=None):
    """返回真实入口驱动的 adapter；失败一律抛 `AdapterUnavailable`（调用方据此不派发）。"""
    factory = factory or _default_factory
    model = factory(history)
    return SdkPlannerAdapter(history, sdk=ModelSdkShim(model, history), timeout=timeout,
                             guard=guard)
