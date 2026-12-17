"""QQ 收信 → 唤醒控制器 → 独立读会话 → 生产入口执行 → 回复原会话。

审查要点（本版逐条落实）：

1. **走正式控制器队列**：读/写都通过 `Store.submit()` 入队、`QueueDispatcher.wait()`
   取回执，绝不直接调用后端 `cua`（`Console.control` 是 `Store`，没有 `cua`）。
2. **先唤醒、再定位**：只有控制器进入可执行态后，才定位 QQ 主窗、置前、读原会话。
3. **授权看稳定账号**：配置 `authorized_accounts` 与聊天元素的账号字段
   （`account`/`uin`/`qq`/`id` 中形如纯数字者）精确匹配；昵称只作展示，
   昵称匹配不算授权（`sender_account_unverified`）。
4. **解码 `name_b64`**：UIA 元素可能只给 base64 名字；解析时统一解码。
5. **空预览不放行**：没有预览文本就拒绝（`preview_missing`），防止把历史消息当新消息。
6. **消息身份/时序/新鲜度**：最新入向消息必须有稳定 `msg_id`、时间戳，且不早于信号
   观测时间（允许 300s 时钟偏差）；`cached is True` 或 `elements_complete is False` 一律拒绝。
7. **回复前后都要证据**：发送前重读确认同一账号会话与输入框，先持久化
   `reply_dispatching` + action id，再派发一次；发送后独立重读，只有读到自己发出的
   正文才算 `replied`，否则 `reply_unknown`（永不重发）。
8. **ACK 只覆盖整代**：一次 tick 最多处理 5 条，但只有在**整代全部终态**后才 ACK。
9. **待定续接**：`reply_pending` 在后续 tick 里按真实任务终态续接；未知不重发。
10. 默认关闭：`runtime/qq-bridge/config.json` 缺失或 `enabled=false` 时完全不动作。
"""
from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import ntpath
import os
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .control import ROOT, VM_ID, WORKSPACE, now
from .model_session import clean_display

CONFIG_PATH = ROOT / 'runtime' / 'qq-bridge' / 'config.json'
TEMPLATE_PATH = ROOT / 'configs' / 'qq-bridge.json'

MAX_SIGNALS_PER_TICK = 5
PREVIEW_KEYS = ('text', 'preview', 'title', 'body', 'content', 'message')
ACCOUNT_KEYS = ('account', 'uin', 'qq', 'id', 'uid')
SKEW = timedelta(seconds=300)
NO_ID_DUPLICATE_WINDOW = timedelta(seconds=60)
GROUP_PATTERNS = (re.compile(r'\(\d+\)\s*$'), re.compile(r'\[\d+\]\s*$'))
GROUP_WORDS = ('群聊', '群消息', 'Group')
TERMINAL_TASK_STATES = {'answered', 'verified', 'error', 'ignored', 'succeeded', 'failed', 'cancelled', 'reported'}
# Correlate desktop receipts without changing the controller's dispatch identity.
_trace = ContextVar('qq_action_trace', default=None)

@contextmanager
def _tracing(history, signal, phase):
    token = _trace.set((history, signal, phase) if signal else None)
    try:
        yield
    finally:
        _trace.reset(token)

SCHEMA = '''

CREATE TABLE IF NOT EXISTS qq_action_trace(
  signal_id TEXT NOT NULL, phase TEXT NOT NULL, action_id TEXT PRIMARY KEY,
  tool TEXT NOT NULL, started TEXT NOT NULL, finished TEXT NOT NULL, state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS qq_action_signal ON qq_action_trace(signal_id);

CREATE TABLE IF NOT EXISTS qq_bridge_messages(
  message_key TEXT PRIMARY KEY, chat TEXT NOT NULL, account TEXT, body TEXT NOT NULL,
  observed TEXT NOT NULL, signal_id TEXT, task_id TEXT, state TEXT NOT NULL, reply_text TEXT,
  reply_action TEXT, created TEXT NOT NULL, updated TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS qq_message_task ON qq_bridge_messages(task_id);
CREATE TABLE IF NOT EXISTS qq_bridge_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL,
  message_key TEXT, detail TEXT);
'''


def _message_text(text: str) -> str:
    return ' '.join(text.replace('\u200b', '').split())


# ---------------------------------------------------------------- 配置
DEFAULTS: dict[str, Any] = {
    'enabled': False,
    'auto_wake': False,
    'inspect_only': False,
    'inspect_after_generation': 0,
    'inspect_tray_target': None,
    'auto_execute': False,
    'auto_reply': False,
    'authorized_accounts': [],
    'authorized_names': {},
    'authorized_nicks': [],
    'reply_prefix': '[ACMA] ',
    'app': 'QQ.exe',
    'queue_timeout_seconds': 45,
}


@dataclass(frozen=True)
class BridgeConfig:
    enabled: bool = False
    auto_wake: bool = False
    inspect_only: bool = False
    inspect_after_generation: int = 0
    inspect_tray_target: tuple[int, int] | None = None
    auto_execute: bool = False
    auto_reply: bool = False
    authorized_accounts: tuple[str, ...] = ()
    authorized_names: tuple[tuple[str, str], ...] = ()
    authorized_nicks: tuple[str, ...] = ()
    reply_prefix: str = '[ACMA] '
    app: str = 'QQ.exe'
    queue_timeout_seconds: int = 45
    error: str | None = None

    def account_authorized(self, account: str | None) -> bool:
        return bool(account) and str(account).strip() in self.authorized_accounts

    def chat_name_matches(self, account, name) -> bool:
        expected = dict(self.authorized_names).get(account)
        return expected is None or (isinstance(name, str) and name.strip() == expected)

    def contacts(self):
        names = dict(self.authorized_names)
        return [{'account': account, 'chat_name': names.get(account, '')}
                for account in self.authorized_accounts]


def _disabled(reason: str) -> BridgeConfig:
    return BridgeConfig(enabled=False, error=reason)


def _str_tuple(value) -> tuple[str, ...] | None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return None
    return tuple(dict.fromkeys(item.strip() for item in value if item.strip()))


def load_config(path: Path | None = None) -> BridgeConfig:
    target = Path(path) if path is not None else CONFIG_PATH
    try:
        raw = json.loads(target.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return _disabled('config_missing')
    except (OSError, ValueError) as error:
        return _disabled('config_unreadable:%s' % type(error).__name__)
    if not isinstance(raw, dict):
        return _disabled('config_not_object')
    merged = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    if 'reply_enabled' in raw:
        if type(raw['reply_enabled']) is not bool:
            return _disabled('reply_enabled_invalid')
        merged['auto_execute'] = merged['auto_reply'] = raw['reply_enabled']
        if raw['reply_enabled']:
            merged.update(enabled=True, inspect_only=False, auto_wake=True, reply_prefix='')
    accounts = _str_tuple(merged.get('authorized_accounts'))
    if accounts is None:
        return _disabled('authorized_accounts_invalid')
    if any(not re.fullmatch(r'[0-9]{4,20}', account) for account in accounts):
        return _disabled('authorized_accounts_must_be_numeric')
    names = merged.get('authorized_names')
    if (not isinstance(names, dict) or any(account not in accounts or not isinstance(name, str)
            or not name.strip() or len(name.strip()) > 100 for account, name in names.items())):
        return _disabled('authorized_names_invalid')
    if raw.get('reply_enabled') is True and not set(accounts) <= names.keys():
        return BridgeConfig(authorized_accounts=accounts, authorized_names=tuple(names.items()),
                            error='authorized_chat_names_required')
    nicks = _str_tuple(merged.get('authorized_nicks')) or ()
    try:
        queue_timeout = int(merged.get('queue_timeout_seconds'))
    except (TypeError, ValueError):
        return _disabled('timeout_invalid')
    prefix, app = merged.get('reply_prefix'), merged.get('app')
    if not isinstance(prefix, str) or not isinstance(app, str) or not app.strip():
        return _disabled('config_field_invalid')
    enabled = bool(merged.get('enabled'))
    inspect_only = merged.get('inspect_only') is True
    inspect_after = merged.get('inspect_after_generation')
    if type(inspect_after) is not int or inspect_after < 0:
        return _disabled('inspect_after_generation_invalid')
    target = merged.get('inspect_tray_target')
    if target is not None and (not isinstance(target, list) or len(target) != 2
                               or any(type(value) is not int or value <= 0 for value in target)):
        return _disabled('inspect_tray_target_invalid')
    if inspect_only and (merged.get('auto_execute') or merged.get('auto_reply')):
        return _disabled('inspect_only_conflicts_with_execution')
    if enabled and not inspect_only and not accounts:
        return _disabled('enabled_without_authorized_accounts')
    return BridgeConfig(
        enabled=enabled,
        auto_wake=bool(merged.get('auto_wake')),
        inspect_only=inspect_only,
        inspect_after_generation=inspect_after,
        inspect_tray_target=tuple(target) if target else None,
        auto_execute=bool(merged.get('auto_execute')),
        auto_reply=bool(merged.get('auto_reply')),
        authorized_accounts=accounts,
        authorized_names=tuple((account, names[account].strip()) for account in accounts if account in names),
        authorized_nicks=nicks,
        reply_prefix=prefix,
        app=app.strip(),
        queue_timeout_seconds=max(5, min(300, queue_timeout)),
    )


def save_reply_settings(enabled, contacts=None, path: Path | None = None) -> None:
    if type(enabled) is not bool:
        raise ValueError('请选择开启或关闭自动回复。')
    target = Path(path) if path is not None else CONFIG_PATH
    try:
        raw = json.loads(target.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError('QQ 配置格式无效。')
    if contacts is not None:
        if not isinstance(contacts, list) or len(contacts) > 100:
            raise ValueError('白名单最多填写 100 个联系人。')
        names = {}
        for contact in contacts:
            if not isinstance(contact, dict):
                raise ValueError('每条白名单需要填写 QQ 号和聊天名称。')
            account, name = contact.get('account'), contact.get('chat_name')
            if (not isinstance(account, str) or not re.fullmatch(r'[0-9]{4,20}', account.strip())
                    or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100):
                raise ValueError('每条白名单需要填写数字 QQ 号和聊天名称。')
            if account.strip() in names:
                raise ValueError('同一个 QQ 号只能添加一次。')
            names[account.strip()] = name.strip()
        raw.update(authorized_accounts=list(names), authorized_names=names)
    if enabled:
        accounts = _str_tuple(raw.get('authorized_accounts', []))
        names = raw.get('authorized_names', {})
        if (not accounts or not isinstance(names, dict)
                or any(not isinstance(names.get(account), str) or not names[account].strip()
                       for account in accounts)):
            raise ValueError('开启自动回复前，请为白名单中的每个人填写 QQ 号和聊天名称。')
    raw['reply_enabled'] = enabled
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


# ---------------------------------------------------------------- 会话快照
@dataclass(frozen=True)
class ChatMessage:
    text: str
    at: str | None = None
    outgoing: bool | None = None
    msg_id: str | None = None


@dataclass(frozen=True)
class ChatSnapshot:
    pid: int
    window_id: int
    account: str | None
    nick: str
    is_group: bool
    messages: tuple[ChatMessage, ...]
    fresh: bool = True
    complete: bool = True
    input_present: bool = False
    edit_token: str | None = None
    edit_focused: bool | None = None
    edit_value: str | None = None
    evidence: dict | None = None
    candidates: tuple[str, ...] = ()


def _decode(element: dict) -> str:
    encoded = element.get('name_b64')
    if isinstance(encoded, str) and encoded:
        try:
            return base64.b64decode(encoded, validate=True).decode('utf-8').strip()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            pass
    for key in ('name', 'text', 'value', 'label'):
        value = element.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _account_of(element: dict) -> str | None:
    for key in ACCOUNT_KEYS:
        value = element.get(key)
        if isinstance(value, (str, int)) and re.fullmatch(r'[0-9]{4,20}', str(value).strip()):
            return str(value).strip()
    return None


def _is_group_title(title: str) -> bool:
    if any(word in title for word in GROUP_WORDS):
        return True
    return any(pattern.search(title) for pattern in GROUP_PATTERNS)


def parse_chat_state(state: dict, *, pid: int, window_id: int,
                     header_depth: int = 3) -> tuple[ChatSnapshot | None, str]:
    """解析 `get_window_state` 元素树；不满足契约一律拒绝，不猜。"""
    if not isinstance(state, dict):
        return None, 'window_state_unreadable'
    if state.get('error') or state.get('refusal'):
        return None, 'window_state_error'
    if state.get('elements_complete') is False:
        return None, 'window_state_incomplete'
    elements = state.get('elements')
    if not isinstance(elements, list) or not elements:
        return None, 'window_state_without_elements'

    headers: list[tuple[str, str | None]] = []
    messages: list[ChatMessage] = []
    input_present = False
    edit_token = None
    edit_focused = None
    edit_value = None
    edits = 0
    for element in elements:
        if not isinstance(element, dict):
            continue
        role = str(element.get('role') or '').strip().lower()
        text = _decode(element)
        depth = element.get('depth')
        if role == 'edit':
            edits += 1
            # 输入框必须属于聊天输入区：显式 chat_input=true，或位于消息列表之后且更深。
            in_chat = element.get('chat_input') is True or (
                isinstance(depth, int) and depth > header_depth
                and len(messages) > 0 and not element.get('search'))
            if in_chat and edits == 1:
                input_present = True
                edit_token = str(element.get('element_token') or '') or None
                focused = element.get('focused')
                if not isinstance(focused, bool):
                    focused = element.get('has_keyboard_focus')
                edit_focused = focused if isinstance(focused, bool) else None
                value = element.get('value')
                edit_value = value if isinstance(value, str) else None
            continue
        if not text:
            continue
        if role in {'title', 'header', 'document'} or (
                isinstance(depth, int) and depth <= header_depth and role in {'text', ''}):
            headers.append((text, _account_of(element)))
            continue
        if role not in {'listitem', 'text'}:
            continue
        outgoing = element.get('outgoing')
        incoming = element.get('incoming')
        if isinstance(outgoing, bool):
            direction = outgoing
        elif isinstance(incoming, bool):
            direction = not incoming
        else:
            direction = None
        messages.append(ChatMessage(text=text, at=element.get('at') or element.get('timestamp'),
                                    outgoing=direction,
                                    msg_id=str(element.get('msg_id') or element.get('message_id') or '')
                                    or None))
    if not messages:
        return None, 'no_messages'
    if not headers:
        return None, 'chat_header_missing'
    nick, account = headers[0]
    # 绝不把另一个 header 的账号借给首个 header：账号缺失就是"未核实"。
    newest = messages[-1]
    evidence = {
        'account': account is not None,
        'message_identity': bool(newest.msg_id),
        'message_time': bool(newest.at),
        'message_direction': newest.outgoing is not None,
        'chat_input': input_present,
        'chat_input_focus': edit_focused is not None,
        'chat_input_value': edit_value is not None,
        'roles_seen': sorted({str(element.get('role') or '') for element in elements
                              if isinstance(element, dict)}),
    }
    snapshot = ChatSnapshot(pid=pid, window_id=window_id, account=account, nick=nick,
                            is_group=_is_group_title(nick), messages=tuple(messages),
                            fresh=state.get('cached') is not True, complete=True,
                            input_present=input_present, edit_token=edit_token,
                            edit_focused=edit_focused, edit_value=edit_value,
                            evidence=evidence,
                            candidates=tuple(name for name, _ in headers[:4]))
    return snapshot, 'ok'


def describe_tree(state: dict) -> dict:
    """只读诊断：统计角色分布与关键证据字段，供实机对照；不含正文/令牌。"""
    elements = [element for element in (state.get('elements') or []) if isinstance(element, dict)]
    roles: dict[str, int] = {}
    for element in elements:
        role = str(element.get('role') or '').lower()
        roles[role] = roles.get(role, 0) + 1
    fields = ('account', 'account_id', 'uin', 'qq', 'id', 'msg_id', 'message_id',
              'at', 'timestamp', 'outgoing', 'incoming', 'unread', 'chat_input',
              'focused', 'has_keyboard_focus', 'value', 'element_token', 'depth')
    present = {name: sum(1 for element in elements if element.get(name) is not None)
               for name in fields}
    return {'elements': len(elements), 'roles': roles, 'field_counts': present,
            'elements_complete': state.get('elements_complete'), 'cached': state.get('cached'),
            'tree_format': state.get('tree_format')}


# ---------------------------------------------------------------- 队列适配
class QueueDesktop:
    """所有桌面读写都经 `Store.submit` + `QueueDispatcher.wait`，不直连后端。"""

    def __init__(self, dispatcher, *, timeout_seconds: int = 45):
        self.dispatcher = dispatcher
        self.timeout_seconds = timeout_seconds

    def call(self, kind: str, tool: str, arguments: dict) -> dict:
        from .input_profile import infer
        spec = {'vm_id': VM_ID, 'kind': kind, 'tool': tool, 'arguments': dict(arguments)}
        spec['input'] = infer(spec)
        return self._submit(spec)

    def _submit(self, spec):
        started = now()
        row = self._dispatch(spec)
        trace = _trace.get()
        if trace:
            history, signal, phase = trace
            tool = spec.get('tool') or ('verify_profile' if '-ProfileWindowId' in spec.get('script', '') else 'restore_tray')
            with history.db() as db:
                db.execute('INSERT OR IGNORE INTO qq_action_trace VALUES(?,?,?,?,?,?,?)',
                           (signal, phase, row['action_id'], tool, started, now(), row['state']))
        return row

    def _dispatch(self, spec):
        action_id = self.dispatcher.submit(spec, 'qq-bridge')
        try:
            row = self.dispatcher.wait(action_id, time.time() + self.timeout_seconds)
        except Exception as error:                    # NeedsReview / 超时：结果未知
            return {'state': 'unknown', 'action_id': action_id,
                    'reason': type(error).__name__ + ':' + str(error)[:160]}
        return {'state': row.get('state'), 'action_id': action_id,
                'result': row.get('result') or {}}

    def restore_qq_tray(self, pid, hwnd):
        entry = (ROOT / 'scripts' / 'qq_activate_tray.ps1').read_text(encoding='utf-8')
        script = f"& {{\n{entry}\n}} -QqProcessId {pid} -QqWindowId {hwnd}"
        return self._submit({'vm_id': VM_ID, 'kind': 'command', 'script': script,
                             'cwd': WORKSPACE, 'timeout_ms': 12000, 'output_limit': 4096})

    def verify_qq_profile(self, pid, chat, profile, name, account, *, focus_editor=False):
        entry = (ROOT / 'scripts' / 'qq_verify_profile.ps1').read_text(encoding='utf-8')
        encoded_name = base64.b64encode(name.encode('utf-8')).decode('ascii')
        script = (f"& {{\n{entry}\n}} -QqProcessId {pid} -ChatWindowId {chat} "
                  f"-ProfileWindowId {profile} -ExpectedNameBase64 '{encoded_name}' "
                  f"-ExpectedAccount '{account}'")
        if focus_editor:
            script += ' -FocusEditor'
        result = self._submit({'vm_id': VM_ID, 'kind': 'command', 'script': script,
                              'cwd': WORKSPACE, 'timeout_ms': 12000, 'output_limit': 16384})
        if result['state'] != 'succeeded':
            return None
        try:
            receipt = json.loads(result['result'].get('stdout') or '')
        except ValueError:
            return None
        if receipt.get('matched') is True and receipt.get('profile_closed') is True:
            return receipt
        return None


class QueueChatReader:
    def __init__(self, desktop: QueueDesktop, app: str = 'QQ.exe', tray_target=None, names=()):
        self.desktop = desktop
        self.app = app
        self.tray_target = tray_target
        self.names = names
        self.session = 'acma-qq-read-' + uuid.uuid4().hex

    def _observe_window(self, pid, window_id):
        # The desktop driver expires idle sessions. Retry only the rejected
        # observation, then use its session for any newly observed tokens.
        args = {'pid': pid, 'window_id': window_id, 'session': self.session,
                'include_screenshot': False, 'include_accessibility_tree': True,
                'tree_format': 'elements', 'max_depth': 40, 'max_elements': 2000}
        row = self.desktop.call('observe', 'get_window_state', args)
        error = str((row.get('result') or {}).get('error', ''))
        if (row['state'] == 'failed' and
                error.startswith("session has ended; tool call 'get_window_state' was rejected.")):
            self.session = 'acma-qq-read-' + uuid.uuid4().hex
            return self.desktop.call('observe', 'get_window_state', {**args, 'session': self.session})
        return row

    def read(self, authorized=(), preview=None, *, notification=None, focus_editor=False) -> tuple[ChatSnapshot | None, str]:
        listing = self.desktop.call('observe', 'list_windows', {'app': self.app})
        if listing['state'] != 'succeeded':
            return None, 'list_windows_%s' % listing['state']
        windows = [w for w in (listing['result'].get('windows') or [])
                   if str(w.get('app_name') or '').casefold() == self.app.casefold()
                   and w.get('visible', True)]
        if (preview or notification) and self.tray_target:
            pid, hwnd = self.tray_target
            windows = [window for window in windows
                       if (window.get('pid'), window.get('window_id')) == self.tray_target]
            if not windows:
                restored = self.desktop.restore_qq_tray(pid, hwnd)
                if restored['state'] != 'succeeded':
                    return None, 'qq_tray_restore_%s' % restored['state']
                windows = [{'pid': pid, 'window_id': hwnd}]
        elif not windows:
            apps = self.desktop.call('observe', 'list_apps', {})
            paths = {entry['launch_path'] for entry in apps['result'].get('apps', [])
                     if isinstance(entry.get('launch_path'), str)
                     and ntpath.isabs(entry['launch_path'])
                     and ntpath.basename(entry['launch_path']).casefold() == self.app.casefold()}
            if apps['state'] != 'succeeded' or len(paths) != 1:
                return None, 'qq_launch_path_unverified'
            launch = self.desktop.call('desktop', 'launch_app', {'name': next(iter(paths))})
            if launch['state'] != 'succeeded':
                return None, 'qq_launch_%s' % launch['state']
            for _ in range(3):
                listing = self.desktop.call('observe', 'list_windows', {'app': self.app})
                windows = [w for w in (listing['result'].get('windows') or [])
                           if str(w.get('app_name') or '').casefold() == self.app.casefold()
                           and w.get('visible', True)]
                if windows:
                    break
                time.sleep(.5)
            if not windows:
                return None, 'qq_window_not_visible'
        if len(windows) != 1:
            return None, 'qq_window_ambiguous'
        pid, window_id = windows[0].get('pid'), windows[0].get('window_id')
        if not isinstance(pid, int) or not isinstance(window_id, int):
            return None, 'qq_window_identity_invalid'
        front = self.desktop.call('desktop', 'bring_to_front', {'pid': pid, 'window_id': window_id})
        if front['state'] != 'succeeded':
            return None, 'qq_window_not_front'
        state = self._observe_window(pid, window_id)
        if state['state'] != 'succeeded':
            return None, 'get_window_state_%s' % state['state']
        if preview:
            return self._read_preview(state['result'], pid, window_id, preview)
        if authorized and self.names:
            snapshot, reason = self._attest_contact(state['result'], pid, window_id, windows, authorized, focus_editor)
            incoming = QqBridge._target_message(snapshot) if snapshot else None
            if not notification or (incoming and _message_text(incoming.text) == notification):
                return snapshot, reason
            if snapshot is None and reason != 'chat_name_unverified':
                return snapshot, reason
            selected, selection_reason = self.read(preview=notification)
            if selected is None:
                return snapshot, reason if selection_reason == 'conversation_not_located' else selection_reason
            if selected.evidence.get('conversation_clicked'):
                return self.read(authorized)
            return snapshot, reason
        snapshot, reason = parse_chat_state(state['result'], pid=pid, window_id=window_id)
        if snapshot is None:
            return None, reason
        if not authorized or snapshot.account in authorized:
            return snapshot, reason
        # 当前会话不是授权对象：只在"未读列表里唯一命中"时切换到原会话，绝不猜。
        sessions = [element for element in (state['result'].get('elements') or [])
                    if isinstance(element, dict) and element.get('unread') is True
                    and str(element.get('account') or '') in authorized
                    and element.get('element_token')]
        if not sessions:
            # 没有未读命中：把当前会话交回上层判定（账号不符 → 终态拒绝）。
            return snapshot, reason
        if len(sessions) > 1:
            return None, 'conversation_not_located'
        self.desktop.call('desktop', 'click',
                          {'pid': pid, 'window_id': window_id,
                           'session': self.session,
                           'element_token': sessions[0]['element_token']})
        front = self.desktop.call('desktop', 'bring_to_front', {'pid': pid, 'window_id': window_id})
        if front['state'] != 'succeeded':
            return None, 'qq_window_not_front'
        again = self._observe_window(pid, window_id)
        if again['state'] != 'succeeded':
            return None, 'get_window_state_%s' % again['state']
        return parse_chat_state(again['result'], pid=pid, window_id=window_id)

    def _attest_contact(self, state, pid, window_id, windows, authorized, focus_editor):
        if state.get('elements_complete') is not True or state.get('cached'):
            return None, 'snapshot_unusable'
        elements = state.get('elements') or []
        matches = [(account, name, node['element_token'])
                   for account, name in self.names if account in authorized
                   for node in elements if node.get('role') == 'Button'
                   and _decode(node) == name and node.get('element_token')]
        if len(matches) != 1:
            return None, 'chat_name_unverified'
        account, name, token = matches[0]
        prior_windows = {window.get('window_id') for window in windows}
        args = {'pid': pid, 'window_id': window_id, 'session': self.session}
        clicked = self.desktop.call('desktop', 'click', {
            **args, 'element_token': token, 'delivery_mode': 'foreground'})
        if clicked['state'] not in {'succeeded', 'unverified'}:
            return None, 'contact_card_click_' + clicked['state']
        # QQ may publish the profile window after the click receipt. Never
        # click again while waiting for that same window to appear.
        for attempt in range(3):
            if attempt:
                time.sleep(.35)
            listing = self.desktop.call('observe', 'list_windows', {'pid': pid})
            if listing['state'] != 'succeeded':
                return None, 'contact_card_window_unverified'
            profiles = [item['window_id'] for item in listing['result'].get('windows', [])
                        if item.get('pid') == pid and isinstance(item.get('window_id'), int)
                        and item['window_id'] not in prior_windows]
            if profiles:
                break
        attestation = self.desktop.verify_qq_profile(
            pid, window_id, profiles[0], name, account, focus_editor=focus_editor) if len(profiles) == 1 else None
        if not attestation:
            return None, 'sender_account_evidence_missing'
        current = self._observe_window(pid, window_id)
        result = current['result']
        if (current['state'] != 'succeeded' or result.get('elements_complete') is not True
                or result.get('cached')):
            return None, 'snapshot_unusable'
        if sum(node.get('role') == 'Button' and _decode(node) == name
               for node in result.get('elements', [])) != 1:
            return None, 'chat_name_unverified'
        # Supply only the fields attested by the native profile. Message IDs,
        # timestamps and directions still come from actual message evidence.
        tree = {**result, 'elements': [
            {'role': 'Header', 'name': name, 'account': account}, *result['elements']]}
        snapshot, reason = parse_chat_state(tree, pid=pid, window_id=window_id)
        if snapshot and not any(message.msg_id for message in snapshot.messages):
            bubbles = tuple(ChatMessage(bubble['text'], outgoing=bubble['outgoing'])
                            for bubble in attestation.get('directions', [])
                            if isinstance(bubble, dict) and isinstance(bubble.get('text'), str)
                            and (bubble.get('outgoing') is None
                                 or isinstance(bubble['outgoing'], bool)))
            snapshot = replace(snapshot, messages=bubbles)
        if snapshot and 'editor' in attestation:
            editor = attestation['editor'] or {}
            token = editor.get('token')
            value = editor.get('value')
            valid = isinstance(token, str) and bool(token) and isinstance(value, str)
            snapshot = replace(snapshot, input_present=valid, edit_token=token if valid else None,
                               edit_focused=editor.get('focused') is True,
                               edit_value=value if valid else None)
        return snapshot, reason

    def _read_preview(self, state, pid, window_id, preview, *, allow_selection=True):
        if state.get('elements_complete') is not True or state.get('cached'):
            return None, 'snapshot_unusable'
        elements = state.get('elements') or []
        indexed = {element.get('element_index'): element for element in elements if element.get('element_index') is not None}
        matches = [element for element in elements if element.get('role') == 'Text'
                   and ' '.join(_decode(element).split()) == preview]

        def in_scroll_area(element):
            parent = indexed.get(element.get('parent_index'))
            visited = set()
            while parent and parent.get('role') != 'Document' and id(parent) not in visited:
                visited.add(id(parent))
                if 'scroll' in (parent.get('actions') or []):
                    return True
                parent = indexed.get(parent.get('parent_index'))
            return False

        body_matches = [element for element in matches if in_scroll_area(element)]
        if body_matches:
            return ChatSnapshot(pid=pid, window_id=window_id, nick='', account=None,
                                is_group=False, messages=(ChatMessage(_decode(body_matches[-1])),),
                                evidence={'matching_body_count': len(body_matches),
                                          'conversation_clicked': not allow_selection}), 'ok'
        if not allow_selection:
            return None, 'conversation_body_not_observed'
        rows = {}
        for element in matches:
            row = indexed.get(element.get('parent_index')) or {}
            if (row.get('role') == 'Group' and row.get('element_token')
                    and 'invoke' in (row.get('actions') or [])
                    and not in_scroll_area(element)):
                # Click the exact preview label, not the unlabeled container.
                # The controller can then independently verify the hit label.
                if element.get('element_token'):
                    rows[row['element_token']] = element['element_token']
        if len(rows) != 1:
            return None, 'conversation_not_located'
        clicked = self.desktop.call('desktop', 'click',
                                    {'pid': pid, 'window_id': window_id,
                                     'session': self.session, 'delivery_mode': 'foreground',
                                     'element_token': next(iter(rows.values()))})
        # Conversation navigation can lack a driver-level effect receipt.
        # Verify the message pane independently before accepting the click.
        if clicked['state'] not in {'succeeded', 'unverified'}:
            return None, 'conversation_click_%s' % clicked['state']
        for _ in range(3):
            again = self._observe_window(pid, window_id)
            if again['state'] != 'succeeded':
                return None, 'get_window_state_%s' % again['state']
            snapshot, reason = self._read_preview(again['result'], pid, window_id, preview,
                                                  allow_selection=False)
            if snapshot:
                return snapshot, reason
            time.sleep(.35)
        return None, 'conversation_body_not_observed'


class QueueChatWriter:
    """回复序列：置前 → 校验会话/输入框 → 输入 → 再校验 → 回车；中途换会话即中止。"""

    def __init__(self, desktop: QueueDesktop, permitted=None, contact_reader=None):
        self.desktop = desktop
        self.permitted = permitted
        self.contact_reader = contact_reader

    def _read(self, snapshot: ChatSnapshot):
        if self.contact_reader is not None:
            current, reason = self.contact_reader.read((snapshot.account,), focus_editor=True)
            if current is None:
                return None, reason
            if (current.pid != snapshot.pid or current.window_id != snapshot.window_id
                    or current.nick != snapshot.nick or current.account != snapshot.account
                    or current.is_group or not current.fresh or not current.complete):
                return None, 'reply_target_mismatch'
            return current, 'ok'
        state = self.desktop.call('observe', 'get_window_state',
                                  {'pid': snapshot.pid, 'window_id': snapshot.window_id,
                                   'include_screenshot': False,
                                   'include_accessibility_tree': True,
                                   'tree_format': 'elements', 'max_depth': 40,
                                   'max_elements': 2000})
        if state['state'] != 'succeeded':
            return None, 'get_window_state_%s' % state['state']
        return parse_chat_state(state['result'], pid=snapshot.pid, window_id=snapshot.window_id)

    def send(self, snapshot: ChatSnapshot, text: str) -> dict:
        front = self.desktop.call('desktop', 'bring_to_front',
                                  {'pid': snapshot.pid, 'window_id': snapshot.window_id})
        if front['state'] != 'succeeded':
            return {'state': 'aborted', 'reason': 'window_not_front'}
        current, reason = self._read(snapshot)
        if current is None:
            return {'state': 'aborted', 'reason': reason}
        return self._send_checked(snapshot, current, text)

    def _send_checked(self, snapshot, current, text):
        if current.account != snapshot.account or not current.input_present:
            return {'state': 'aborted', 'reason': 'target_changed_before_input'}
        if not current.edit_token:
            return {'state': 'aborted', 'reason': 'edit_element_evidence_missing'}
        if current.edit_focused is not True:
            # 没有"该编辑框确实持有键盘焦点"的证据，就不敢输入。
            return {'state': 'aborted', 'reason': 'edit_focus_evidence_missing'}
        if current.edit_value is None or current.edit_value.strip():
            return {'state': 'aborted', 'reason': 'empty_draft_not_verified'}
        if self.permitted is not None and not self.permitted(current.account, current.nick):
            return {'state': 'aborted', 'reason': 'reply_permission_changed'}
        typed = self.desktop.call('desktop', 'type_text',
                                  {'pid': snapshot.pid, 'window_id': snapshot.window_id,
                                   'text': text})
        if typed['state'] not in {'succeeded', 'unverified'}:
            return {'state': 'unknown', 'step': 'type_text', 'action_id': typed.get('action_id')}
        return self.submit_verified_draft(snapshot, text, current.edit_token, typed.get('action_id'))

    def submit_verified_draft(self, snapshot, text, editor_token, input_action_id):
        # 输入之后、回车之前再核一次：焦点或会话被换走就不提交。
        after, reason = self._read(snapshot)
        if after is None:
            return {'state': 'unknown', 'step': 'verify_after_input', 'reason': reason,
                    'action_id': input_action_id}
        if after.account != snapshot.account or not after.input_present:
            return {'state': 'unknown', 'step': 'switched_before_submit',
                    'action_id': input_action_id}
        if not editor_token or after.edit_token != editor_token or after.edit_focused is not True:
            return {'state': 'unknown', 'step': 'edit_changed_before_submit',
                    'action_id': input_action_id}
        # 草稿回读：编辑框里必须真的出现这段文字，才允许回车。
        draft = (after.edit_value or '')
        if text.strip() != draft.replace('\u200b', '').strip():
            return {'state': 'unknown', 'step': 'draft_not_observed',
                    'action_id': input_action_id}
        if self.permitted is not None and not self.permitted(after.account, after.nick):
            return {'state': 'unknown', 'reason': 'reply_permission_changed',
                    'action_id': input_action_id}
        sent = self.desktop.call('desktop', 'press_key',
                                 {'pid': snapshot.pid, 'window_id': snapshot.window_id,
                                  'key': 'ENTER'})
        if sent['state'] not in {'succeeded', 'unverified'}:
            return {'state': 'unknown', 'step': 'press_key', 'action_id': sent.get('action_id')}
        return {'state': 'dispatched', 'action_id': sent.get('action_id'),
                'input_action_id': input_action_id}


# ---------------------------------------------------------------- 桥
class QqBridge:
    def __init__(self, runtime, console, *, config: BridgeConfig | None = None,
                 reader=None, writer=None, desktop=None, config_loader=None,
                 sleeper: Callable[[], None] = lambda: time.sleep(0.5)):
        self.runtime = runtime
        self.console = console
        self.config = config if config is not None else load_config()
        self.config_loader = config_loader
        store = getattr(console, 'control', None)
        if desktop is None and store is not None and hasattr(store, 'submit'):
            from .p2 import QueueDispatcher
            desktop = QueueDesktop(QueueDispatcher(store),
                                   timeout_seconds=self.config.queue_timeout_seconds)
        self.desktop = desktop
        self.reader = reader or (QueueChatReader(desktop, self.config.app,
                                                 self.config.inspect_tray_target,
                                                 self.config.authorized_names) if desktop else None)
        contact_reader = self.reader if self.config.authorized_names else None
        self.writer = writer or (QueueChatWriter(desktop, self._reply_allowed, contact_reader)
                                 if desktop else None)
        self.sleeper = sleeper
        with self.runtime.history.db() as db:
            db.executescript(SCHEMA)

    # ---- 记录 ----
    def _log(self, kind: str, message_key: str | None = None, detail: Any = None) -> None:
        with self.runtime.history.db() as db:
            db.execute('INSERT INTO qq_bridge_log(at,kind,message_key,detail) VALUES(?,?,?,?)',
                       (now(), kind, message_key,
                        json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
                        if detail is not None else None))

    def _record(self, key: str, *, chat: str, account: str | None, body: str, observed: str,
                signal_id: str | None = None, state: str = 'seen', task_id: str | None = None,
                reply_text: str | None = None, reply_action: str | None = None,
                detail: Any = None) -> None:
        stamp = now()
        with self.runtime.history.db() as db:
            db.execute(
                'INSERT INTO qq_bridge_messages(message_key,chat,account,body,observed,signal_id,'
                'task_id,state,reply_text,reply_action,created,updated,detail) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(message_key) DO UPDATE SET '
                'state=excluded.state, task_id=coalesce(excluded.task_id,qq_bridge_messages.task_id),'
                'reply_text=coalesce(excluded.reply_text,qq_bridge_messages.reply_text),'
                'reply_action=coalesce(excluded.reply_action,qq_bridge_messages.reply_action),'
                'updated=excluded.updated, detail=excluded.detail',
                (key, chat, account, body, observed, signal_id, task_id, state, reply_text,
                 reply_action, stamp, stamp,
                 json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
                 if detail is not None else None))

    def known(self, key: str) -> dict | None:
        with self.runtime.history.db() as db:
            row = db.execute('SELECT * FROM qq_bridge_messages WHERE message_key=?', (key,)).fetchone()
        return dict(row) if row else None

    def log(self, limit: int = 50) -> list[dict]:
        with self.runtime.history.db() as db:
            rows = db.execute('SELECT * FROM qq_bridge_log ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        return [dict(row) for row in rows]

    # ---- 唤醒 ----
    def wake(self) -> tuple[bool, str]:
        store = getattr(self.console, 'control', None)
        if store is None or not hasattr(store, 'mode'):
            return False, 'control_unavailable'
        mode = store.mode()
        if mode == 'running':
            return True, 'already_running'
        if not self.config.auto_wake:
            return False, 'auto_wake_disabled'
        if mode not in {'paused', 'resume_requested'}:
            return False, 'controller_%s' % mode
        if getattr(self.console, 'active', None):
            return False, 'active_task_present'
        status = self.runtime.status() or {}
        if any(route.get('state') == 'paused_by_user' for route in status.get('routes') or []):
            return False, 'paused_by_user'
        if any(status.get(key) for key in ('pending_events',)):
            return False, 'pending_events_present'
        if mode == 'paused':
            store.control('resume_requested')
        # 正式队列只在 mode=='running' 时才接受写入；必须等到它真的推进。
        for _ in range(20):
            if store.mode() == 'running':
                return True, 'running'
            self.sleeper()
        return False, 'resume_timeout'

    # ---- 主循环 ----
    def tick(self) -> dict:
        if not self.config.enabled:
            return {'state': 'disabled', 'reason': self.config.error}
        if self.config.inspect_only:
            return self._inspect_pending()
        if not self.config.auto_execute:
            return {'state': 'idle', 'reason': 'auto_execute_disabled'}
        if self.reader is None:
            return {'state': 'blocked', 'reason': 'reader_unavailable'}
        if self.config.auto_reply:
            self._resume_pending_replies()
        state = self.runtime.qq.state()
        if not state.get('pending'):
            return {'state': 'idle', 'reason': 'no_pending_signal'}
        signals = self._signals()
        if not signals:
            # 崩溃在 _consume 之后、ack 之前：账本里没有待处理行但 pending 仍为真。
            if self._no_pending_rows():
                cleared = self.runtime.qq.ack(state['generation'])
                self._log('reconciled_ack', None, {'generation': state['generation'],
                                                   'result': cleared.get('state')})
                return {'state': 'reconciled', 'generation': state['generation'],
                        'acked': cleared.get('state') == 'cleared', 'ack': cleared}
            return {'state': 'idle', 'reason': 'no_signal_rows'}
        batch = signals[:MAX_SIGNALS_PER_TICK]
        results = [self.handle(signal) for signal in batch]
        # 只有整代都终态才 ACK；被截断时保持 pending。
        all_terminal = all(item.get('terminal') for item in results)
        remaining = len(signals) - len(batch)
        acked = bool(all_terminal and remaining == 0)
        if acked:
            self.runtime.qq.ack(state['generation'])
        return {'state': 'handled', 'generation': state['generation'], 'results': results,
                'remaining_signals': remaining, 'acked': acked}

    def _inspect_pending(self) -> dict:
        state = self.runtime.qq.state()
        if not state.get('pending'):
            return {'state': 'idle', 'reason': 'no_pending_signal'}
        generation = state['generation']
        if generation <= self.config.inspect_after_generation:
            return {'state': 'idle', 'reason': 'before_inspection_activation'}
        signals = self._signals()
        with self.runtime.history.db() as db:
            inspected = {row[0] for row in db.execute(
                "SELECT json_extract(data,'$.source_id') FROM events WHERE kind='qq_window_inspected'")}
        # Changes in the QQ tree also happen when the operator changes chats.
        # Only a notification may wake inspection and select a conversation.
        previews = []
        missing_preview = False
        for signal in reversed(signals):
            payload = json.loads(signal['payload'])
            source = signal['source_id']
            if (payload.get('seq', 0) <= self.config.inspect_after_generation
                    or payload.get('channel') != 'toast' or source in inspected):
                continue
            text = ' '.join(self._preview(payload).split())
            if len(text) >= 4:
                previews.append((text, source))
            else:
                missing_preview = True
        if not previews:
            if missing_preview:
                return {'state': 'blocked', 'reason': 'notification_preview_unavailable'}
            return {'state': 'idle', 'reason': 'no_new_toast',
                    'ack': self.runtime.qq.ack(generation)}
        if self.reader is None:
            return {'state': 'blocked', 'reason': 'reader_unavailable'}
        if getattr(self.console, 'active', None):
            return {'state': 'blocked', 'reason': 'active_task_present'}
        woke, reason = self.wake()
        if not woke:
            return {'state': 'blocked', 'reason': reason}
        preview, source = previews[0]
        snapshot, reason = self.reader.read(preview=preview)
        if snapshot is None or not snapshot.fresh or not snapshot.complete:
            return {'state': 'blocked', 'reason': reason if snapshot is None else 'snapshot_unusable'}
        # Observed text belongs to the currently visible window. It is data for
        # the console event and never enters the task submission or reply path.
        observed = [message.text[:300] for message in snapshot.messages[-12:]]
        event = {'kind': 'qq_window_inspected', 'generation': generation,
                 'channels': ['toast'],
                 'source_id': source, 'window_id': snapshot.window_id, 'visible_text': observed,
                 'readback': snapshot.evidence or {}}
        with self.runtime.history.db() as db:
            db.execute(
                "INSERT INTO events(task_id,time,kind,data) "
                "SELECT NULL,?,'qq_window_inspected',? WHERE NOT EXISTS ("
                "SELECT 1 FROM events WHERE kind='qq_window_inspected' "
                "AND json_extract(data,'$.source_id')=?)",
                (now(), json.dumps(clean_display(event), ensure_ascii=False), source))
        receipt = self.runtime.qq.ack(generation) if len(previews) == 1 and not missing_preview else None
        return {**event, 'state': 'inspected', 'ack': receipt}

    def _no_pending_rows(self) -> bool:
        with self.runtime.history.db() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM event_inbox WHERE type='qq.signal' AND state!='handled' "
                'AND generation=?', (self.runtime.history.conversation_id,)).fetchone()
        return int(row[0]) == 0

    def _consume(self, signal_id: str | None) -> None:
        """把已终态的 qq.signal 行推进到 handled；与 qq_pending 的 ACK 解耦。"""
        if not signal_id:
            return
        with self.runtime.history.db() as db:
            db.execute("UPDATE event_inbox SET state='handled' WHERE id=? AND state='signal'",
                       (signal_id,))

    def _signals(self) -> list[dict]:
        with self.runtime.history.db() as db:
            rows = db.execute(
                "SELECT * FROM event_inbox WHERE type='qq.signal' AND state='signal' AND generation=? "
                'ORDER BY rowid', (self.runtime.history.conversation_id,)).fetchall()
        return [dict(row) for row in rows]

    # ---- 单条信号 ----
    def _own_change(self, signal, payload, hwnd):
        """Match only draft/clock observations inside a confirmed delivery."""
        preview = self._preview(payload)
        observed = self._parse_time(str(payload.get('observed_at')))
        if not preview or not observed:
            return False
        with self.runtime.history.db() as db:
            rows = db.execute("""
                SELECT m.reply_text,m.updated,m.detail,t.started,k.started,k.finished
                FROM qq_bridge_messages m
                JOIN qq_action_trace k ON k.action_id=m.reply_action AND k.signal_id=m.signal_id
                JOIN qq_action_trace t ON t.action_id=json_extract(m.detail,'$.send.input_action_id')
                     AND t.signal_id=m.signal_id
                JOIN event_inbox e ON e.id=m.signal_id
                WHERE m.state='replied' AND e.generation=? AND m.updated>=?
                  AND k.tool='press_key' AND t.tool='type_text' AND k.phase='send' AND t.phase='send'
                """, (signal.get('generation'), observed.astimezone(timezone.utc).isoformat())).fetchall()
        for text, end, raw, typed, enter, sent in rows:
            proof = json.loads(raw)
            if (proof.get('window_id') != hwnd or
                    proof.get('readback') != 'confirmed:new_matching_outgoing'):
                continue
            start, key, finish, end = map(self._parse_time, (typed, enter, sent, end))
            if not all((start, key, finish, end)) or not start <= observed <= end:
                continue
            if preview == text and observed <= min(start + timedelta(seconds=10), key):
                return True
            if not key <= observed <= finish + timedelta(seconds=6):
                continue
            clocks = {dt.astimezone().strftime('%H:%M') for dt in (key, finish, observed)}
            if preview in clocks:
                return True
            # QQ's divider is not a reserved message. Require the exact
            # post-send sample (clock, divider and newline) seen in 1221.
            if preview == '新消息' and (payload.get('body') or {}).get('event') == 'snapshot-change':
                with self.runtime.history.db() as db:
                    peers = db.execute("""
                        SELECT json_extract(payload,'$.body.name_b64') FROM event_inbox
                        WHERE generation=? AND type='qq.signal' AND source_id LIKE ?
                          AND json_extract(payload,'$.channel')='uia'
                          AND json_extract(payload,'$.body.event')='snapshot-change'
                          AND json_extract(payload,'$.observed_at')=? LIMIT 4
                    """, (signal['generation'], f'uia:{hwnd}:%', payload['observed_at'])).fetchall()
                labels = {peer[0] for peer in peers}
                if len(peers) == 3 and any(labels == {
                        base64.b64encode(v.encode()).decode() for v in (clock, preview, '\n')
                } for clock in clocks):
                    return True
        return False

    def _uia_sample(self, signal, payload, match):
        window = 'uia:' + match[1] + ':%' if match else None
        with self.runtime.history.db() as db:
            rows = db.execute(
                "SELECT payload FROM event_inbox WHERE type='qq.signal' AND generation=? "
                "AND json_extract(payload,'$.channel')='uia' "
                "AND json_extract(payload,'$.body.event')='snapshot-change' "
                "AND ((? IS NULL AND json_extract(payload,'$.observed_at')=?) OR "
                "(source_id LIKE ? AND abs(julianday(json_extract(payload,'$.observed_at'))"
                "-julianday(?)) <= 0.25/86400))",
                (signal.get('generation'), window, payload['observed_at'],
                 window, payload['observed_at'])).fetchall()
        changes = len(rows)
        if window and changes in (2, 3):
            labels = [self._preview(json.loads(row[0])) for row in rows]
            counts = [v for v in labels if re.fullmatch(r'[1-9]\d{0,2}\+?', v)]
            times = [v for v in labels if re.fullmatch(r'(?:[01]?\d|2[0-3]):[0-5]\d', v)]
            # Foreground private chats often have no unread count.
            metadata = times + (counts if changes == 3 else [])
            if (len(times) == 1 and len(counts) == changes - 2
                    and all(labels) and self._preview(payload) in metadata):
                return changes, True
        return changes, False

    def handle(self, signal: dict) -> dict:
        signal_id = signal.get('id')
        try:
            payload = json.loads(signal.get('payload') or '{}')
        except ValueError:
            self._log('payload_unreadable', None, {'signal': signal_id})
            self._consume(signal_id)
            return {'signal': signal_id, 'state': 'rejected', 'reason': 'payload_unreadable',
                    'terminal': True}
        # Opening a chat exposes a batch of historical labels in one UIA sample.
        if payload.get('channel') == 'uia' and payload.get('observed_at'):
            # The guest timestamps each label separately within one sample.
            # Correlate nearby changes only on the same QQ window.
            match = re.match(r'^uia:(\d+):', str(signal.get('source_id') or ''))
            if match and self._own_change(signal, payload, int(match[1])):
                self._log('uia_confirmed_send_echo', None, {'signal': signal_id})
                self._consume(signal_id)
                return {'signal': signal_id, 'state': 'ignored', 'terminal': True}
            changes, metadata = self._uia_sample(signal, payload, match)
            # A refreshed preview also present in an inbound bubble may arrive
            # with history. Only this hint can request a normal identity/body read.
            body = payload.get('body') or {}
            paired = (match and self.config.authorized_names and body.get('event') == 'snapshot-change'
                      and body.get('detail_b64') == base64.b64encode(b'fresh-sidebar-inbound').decode())
            if changes >= 5 and not paired:
                self._log('uia_bulk_redraw', None, {'signal': signal_id, 'changes': changes})
                self._consume(signal_id)
                return {'signal': signal_id, 'state': 'ignored', 'terminal': True}
            if metadata:
                self._log('uia_sidebar_metadata', None, {'signal': signal_id})
                self._consume(signal_id)
                return {'signal': signal_id, 'state': 'ignored', 'terminal': True}
        preview = self._preview(payload)
        if not preview:
            # 没有预览就不足以判断"新消息"：宁可拒绝，也不把历史消息当新任务。
            self._log('preview_missing', None, {'signal': signal_id})
            self._consume(signal_id)
            return {'signal': signal_id, 'state': 'rejected', 'reason': 'preview_missing',
                    'terminal': True}

        woke, why = self.wake()
        if not woke:
            self._log('wake_blocked', None, {'reason': why})
            return {'signal': signal_id, 'state': 'blocked', 'reason': why, 'terminal': False}

        options = {'notification': _message_text(preview)} if self.config.authorized_names else {}
        with _tracing(self.runtime.history, signal_id, 'receive'):
            snapshot, reason = self.reader.read(self.config.authorized_accounts, **options)
        if snapshot is None:
            transient = (reason.endswith('_unknown') or reason in
                         {'qq_window_not_visible', 'conversation_not_located',
                          'qq_window_not_front', 'needs_review'})
            self._log('read_failed', None, {'signal': signal_id, 'reason': reason,
                                            'transient': transient})
            if transient:
                # 断线/托盘/未就绪都是可恢复的：保留 pending，下一 tick 重试。
                return {'signal': signal_id, 'state': 'blocked', 'reason': reason,
                        'terminal': False}
            self._consume(signal_id)
            return {'signal': signal_id, 'state': 'rejected', 'reason': reason, 'terminal': True}

        successor = self._paired_successor(snapshot, preview, signal, payload)
        if successor:
            # Use the transcript prefix for A's dedup key. B still goes through
            # its own normal receive pass before either reply can change the tail.
            snapshot = replace(snapshot, messages=snapshot.messages[:-1])
        reject = self._classify(snapshot, preview, signal)
        if reject:
            self._log('rejected', None, {'signal': signal_id, 'reason': reject, 'nick': snapshot.nick})
            self._consume(signal_id)
            return {'signal': signal_id, 'state': 'rejected', 'reason': reject, 'terminal': True}

        newest = self._target_message(snapshot)
        if newest is None:
            self._log('rejected', None, {'signal': signal_id, 'reason': 'own_message'})
            self._consume(signal_id)
            return {'signal': signal_id, 'state': 'rejected', 'reason': 'own_message',
                    'terminal': True}
        if newest.msg_id:
            key = self._message_key(snapshot.account, newest)
            seen = self.known(key)
        else:
            key, seen = self._notification_key(snapshot, newest, signal)
        if not seen and newest.msg_id:
            legacy = '\x00'.join((snapshot.account, newest.msg_id, newest.text.strip(), str(newest.at or '')))
            legacy_key = hashlib.sha256(legacy.encode('utf-8')).hexdigest()
            seen = self.known(legacy_key)
            if seen:
                key = legacy_key
        if seen and seen.get('state') in {'replied', 'reply_unknown', 'task_submitted',
                                          'reply_pending', 'reply_dispatching', 'reply_blocked', 'reply_skipped'}:
            self._log('duplicate_suppressed', key, {'state': seen.get('state')})
            self._consume(signal_id)
            return {'signal': signal_id, 'state': 'duplicate', 'message_key': key, 'terminal': True}

        observed = str(signal.get('occurred_at') or signal.get('received') or now())
        self._record(key, chat=snapshot.nick, account=snapshot.account, body=newest.text,
                     observed=observed, signal_id=signal_id, state='seen')
        current = self.config_loader() if self.config_loader else self.config
        if not (current.enabled and current.auto_execute and current.account_authorized(snapshot.account)
                and current.chat_name_matches(snapshot.account, snapshot.nick)):
            return {'signal': signal_id, 'state': 'blocked', 'reason': 'execution_permission_changed',
                    'terminal': False}
        task_id = self.console.submit(newest.text, client_id='qq:' + key)
        self._record(key, chat=snapshot.nick, account=snapshot.account, body=newest.text,
                     observed=observed, signal_id=signal_id, state='task_submitted',
                     task_id=task_id)
        self._log('task_submitted', key, {'task_id': task_id})
        if successor:
            self._log('paired_incoming', key, {'signal': signal_id, 'successor': successor})
        reply = self._reply(key, snapshot, task_id, successor)
        self._consume(signal_id)
        return {'signal': signal_id, 'state': reply.get('state'), 'message_key': key,
                'task_id': task_id, 'terminal': True}

    @staticmethod
    def _preview(payload: dict) -> str:
        body = payload.get('body') if isinstance(payload.get('body'), dict) else payload
        channel = payload.get('channel')
        if channel == 'uia' and body.get('event') not in (None, 'snapshot-change'):
            return ''
        if channel == 'uia' and body.get('name_b64'):
            return _decode({'name_b64': body['name_b64']})
        for key in PREVIEW_KEYS:
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return (value.split(' / ', 1)[-1] if channel == 'toast' and key == 'text'
                        else value).strip()
        return ''

    @staticmethod
    def _target_message(snapshot: ChatSnapshot) -> ChatMessage | None:
        incoming = [message for message in snapshot.messages if message.outgoing is False]
        return incoming[-1] if incoming else None

    def _paired_successor(self, snapshot, preview, signal, payload):
        """Require two independent, ordered UIA samples and two adjacent incoming bubbles."""
        prefix = f'uia:{snapshot.window_id}:'
        if (len(snapshot.messages) < 2 or payload.get('channel') != 'uia'
                or not str(signal.get('source_id')).startswith(prefix)
                or (payload.get('body') or {}).get('detail_b64') !=
                base64.b64encode(b'fresh-sidebar-inbound').decode()):
            return None
        first, last = snapshot.messages[-2:]
        a, b = _message_text(first.text), _message_text(last.text)
        if (first.msg_id or last.msg_id or first.outgoing is not False or last.outgoing is not False
                or not b or a == b or a != _message_text(preview)
                or sum(_message_text(m.text) == a for m in snapshot.messages) != 1):
            return None
        start = self._parse_time(str(payload.get('observed_at')))
        if not start:
            return None
        found = False
        for row in self._signals():
            if row['id'] == signal['id']:
                found = True
                continue
            if not found or not str(row['source_id']).startswith(prefix):
                continue
            try:
                other = json.loads(row['payload'])
            except (ValueError, TypeError):
                return None
            if other.get('channel') != 'uia' or not self._preview(other):
                continue
            if not other.get('observed_at'):
                return None
            match = re.match(r'^uia:([0-9]+):', str(row['source_id']))
            _, metadata = self._uia_sample(row, other, match)
            if metadata:
                continue
            end = self._parse_time(str(other.get('observed_at')))
            if (not end or not 0.25 < (end - start).total_seconds() <= 30
                    or row['received'] < signal['received']
                    or _message_text(self._preview(other)) != b
                    or self._classify(snapshot, b, row)):
                return None
            return row['id']
        return None

    def _classify(self, snapshot: ChatSnapshot, preview: str, signal: dict) -> str | None:
        if snapshot.is_group:
            return 'group_chat'
        if not snapshot.account:
            return 'sender_account_evidence_missing'
        if not self.config.account_authorized(snapshot.account):
            return 'account_not_authorized'
        if not self.config.chat_name_matches(snapshot.account, snapshot.nick):
            return 'chat_name_mismatch'
        if not snapshot.fresh:
            return 'window_state_cached'
        if not snapshot.complete:
            return 'window_state_incomplete'
        if all(message.outgoing is None for message in snapshot.messages):
            return 'message_direction_unknown'
        newest = self._target_message(snapshot)
        if newest is None:
            return 'own_message'
        body = _message_text(newest.text)
        needle = _message_text(preview)
        observed = self._parse_time(str(signal.get('occurred_at') or signal.get('received') or ''))
        newest_at = self._parse_time(str(newest.at))
        if not newest.msg_id:
            payload = json.loads(signal.get('payload') or '{}')
            channel = payload.get('channel')
            details = payload.get('body')
            if not self.config.authorized_names or not signal.get('source_id'):
                return 'notification_evidence_missing'
            if channel != 'toast' and (channel != 'uia' or not isinstance(details, dict)
                                       or details.get('event') != 'snapshot-change'):
                return 'notification_evidence_missing'
            received = self._parse_time(str(signal.get('received') or ''))
            if received is None or received < datetime.now(timezone.utc) - SKEW:
                return 'history_notification'
            captured = self._parse_time(str(payload.get('observed_at') or ''))
            if captured is None or abs(received - captured) > SKEW:
                return 'history_notification'
            if snapshot.messages[-1] != newest:
                return 'incoming_message_not_latest'
            if not needle or needle != body:
                return 'preview_mismatch'
        else:
            if not newest.at:
                return 'message_time_missing'
            if needle not in body:
                return 'preview_mismatch'
        if observed is not None and newest_at is not None and newest_at < observed - SKEW:
            return 'history_notification'
        return None

    @staticmethod
    def _parse_time(value: str):
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    @staticmethod
    def _message_key(account: str | None, message: ChatMessage) -> str:
        material = json.dumps([account, message.msg_id], ensure_ascii=False)
        return hashlib.sha256(material.encode('utf-8')).hexdigest()

    def _notification_key(self, snapshot: ChatSnapshot, message: ChatMessage, signal: dict):
        # A foreground redraw can give the same visible conversation a new
        # notification ID. Keep the visible sequence as local dedup evidence.
        transcript = [(item.outgoing, _message_text(item.text)) for item in snapshot.messages]
        material = json.dumps(['visible-incoming', snapshot.account, transcript], ensure_ascii=False)
        key = hashlib.sha256(material.encode('utf-8')).hexdigest()
        received = self._parse_time(str(signal['received']))
        start = (received - NO_ID_DUPLICATE_WINDOW).isoformat()
        end = (received + NO_ID_DUPLICATE_WINDOW).isoformat()
        with self.runtime.history.db() as db:
            existing = db.execute(
                'SELECT * FROM qq_bridge_messages WHERE message_key=? OR signal_id=? '
                'ORDER BY created, message_key LIMIT 1', (key, signal['id'])).fetchone()
            if existing:
                return existing['message_key'], dict(existing)
            candidates = db.execute(
                'SELECT * FROM qq_bridge_messages WHERE account=? '
                'AND julianday(observed) BETWEEN julianday(?) AND julianday(?) '
                'ORDER BY created, message_key', (snapshot.account, start, end)).fetchall()
        for row in candidates:
            if _message_text(row['body']) == _message_text(message.text):
                return row['message_key'], dict(row)
        return key, None

    # ---- 回复 ----
    def _reply(self, key: str, snapshot: ChatSnapshot, task_id: str, successor=None) -> dict:
        with self.runtime.history.db() as db:
            earlier = db.execute("SELECT 1 FROM qq_bridge_messages WHERE account=? AND state='reply_pending' LIMIT 1",
                                 (snapshot.account,)).fetchone()
        if successor or earlier:
            self._record(key, chat=snapshot.nick, account=snapshot.account,
                         body=snapshot.messages[-1].text, observed=now(), state='reply_pending',
                         task_id=task_id, detail={'reason': 'ordered_reply', 'successor': successor})
            return {'state': 'reply_pending', 'reason': 'ordered_reply'}
        if not self.config.auto_reply:
            self._record(key, chat=snapshot.nick, account=snapshot.account,
                         body=snapshot.messages[-1].text, observed=now(), state='reply_pending',
                         task_id=task_id, detail={'reason': 'auto_reply_disabled'})
            return {'state': 'reply_pending', 'reason': 'auto_reply_disabled'}
        outcome = self._task_outcome(task_id)
        if outcome is None:
            self._record(key, chat=snapshot.nick, account=snapshot.account,
                         body=snapshot.messages[-1].text, observed=now(), state='reply_pending',
                         task_id=task_id, detail={'reason': 'task_result_pending'})
            self._log('reply_deferred', key, {'task_id': task_id, 'reason': 'task_result_pending'})
            return {'state': 'reply_pending', 'reason': 'task_result_pending'}
        return self._deliver_task_text(key, task_id, outcome['text'])

    def _deliver_task_text(self, key, task_id, text):
        if text:
            return self._send_reply(key, task_id, text)
        stored = self.known(key) or {}
        self._record(key, chat=stored.get('chat') or '', account=stored.get('account'),
                     body=stored.get('body') or '', observed=now(), state='reply_skipped',
                     task_id=task_id, detail={'reason': 'model_text_unavailable'})
        return {'state': 'reply_skipped', 'reason': 'model_text_unavailable'}

    def _reply_allowed(self, account, name):
        current = self.config_loader() if self.config_loader else self.config
        return (current.enabled and current.auto_reply and current.account_authorized(account)
                and current.chat_name_matches(account, name))

    def _send_reply(self, key: str, task_id: str, summary: str) -> dict:
        text = self.config.reply_prefix + summary
        stored = self.known(key) or {}
        if not self._reply_allowed(stored.get('account'), stored.get('chat')):
            woke, reason = False, 'reply_permission_changed'
        elif getattr(self.console, 'active', None):
            woke, reason = False, 'active_task_present'
        else:
            woke, reason = self.wake()
        if not woke:
            self._record(key, chat=stored.get('chat') or '', account=stored.get('account'),
                         body=stored.get('body') or '', observed=now(), state='reply_pending',
                         task_id=task_id, detail={'reason': reason})
            return {'state': 'reply_pending', 'reason': reason}
        # 发送前重读：同一账号会话 + 输入框在场，才允许输入；同时记下发前基线。
        # Combine baseline and empty-editor checks only on the paired production reader.
        paired = (isinstance(self.writer, QueueChatWriter) and isinstance(self.reader, QueueChatReader)
                  and self.writer.contact_reader is self.reader and bool(self.config.authorized_names))
        with _tracing(self.runtime.history, stored.get('signal_id'), 'prepare'):
            snapshot, reason = self.reader.read(self.config.authorized_accounts,
                                                **({'focus_editor': True} if paired else {}))
        if snapshot is None:
            self._record(key, chat=stored.get('chat') or '', account=stored.get('account'),
                         body=stored.get('body') or '', observed=now(),
                         state='reply_blocked', task_id=task_id, reply_text=text,
                         detail={'reason': reason})
            self._log('reply_blocked', key, {'reason': reason})
            return {'state': 'reply_blocked', 'reason': reason}
        if snapshot.account != stored.get('account'):
            reason = 'reply_target_mismatch'
        elif paired and (snapshot.is_group or not snapshot.fresh or not snapshot.complete
                         or snapshot.nick != stored.get('chat')):
            reason = 'reply_target_mismatch'
        elif not self._reply_allowed(snapshot.account, snapshot.nick):
            reason = 'chat_name_mismatch'
        elif not snapshot.input_present:
            reason = 'reply_input_missing'
        else:
            reason = None
        if reason:
            self._record(key, chat=snapshot.nick, account=snapshot.account,
                         body=stored.get('body') or '', observed=now(), state='reply_blocked',
                         task_id=task_id, reply_text=text, detail={'reason': reason})
            self._log('reply_blocked', key, {'reason': reason})
            return {'state': 'reply_blocked', 'reason': reason}
        baseline = sorted(str(message.msg_id) for message in snapshot.messages
                          if message.outgoing and message.msg_id)
        # 先落"正在派发"+基线，再真正输入：崩溃/未知时不会重发，读回也能配对。
        self._record(key, chat=snapshot.nick, account=snapshot.account,
                     body=stored.get('body') or '', observed=now(), state='reply_dispatching',
                     task_id=task_id, reply_text=text, detail={'baseline': baseline})
        if self.writer is None:
            return {'state': 'reply_blocked', 'reason': 'writer_unavailable'}
        with _tracing(self.runtime.history, stored.get('signal_id'), 'send'):
            sent = (self.writer._send_checked(snapshot, snapshot, text) if paired
                    else self.writer.send(snapshot, text))
        action_id = sent.get('action_id')
        if sent.get('state') == 'aborted':
            reason = sent.get('reason') or 'reply_aborted_before_input'
            self._record(key, chat=snapshot.nick, account=snapshot.account,
                         body=stored.get('body') or '', observed=now(), state='reply_blocked',
                         task_id=task_id, reply_text=text, detail={'reason': reason, 'send': sent})
            self._log('reply_blocked', key, {'task_id': task_id, 'reason': reason})
            return {'state': 'reply_blocked', 'reason': reason}
        if sent.get('state') != 'dispatched':
            self._record(key, chat=snapshot.nick, account=snapshot.account,
                         body=stored.get('body') or '', observed=now(), state='reply_unknown',
                         task_id=task_id, reply_text=text, reply_action=action_id,
                         detail={'send': sent, 'baseline': baseline})
            self._log('reply_unknown', key, {'task_id': task_id, 'result': sent})
            return {'state': 'reply_unknown'}
        matching_before = sum(message.outgoing is True and _message_text(message.text) == _message_text(text)
                              for message in snapshot.messages)
        self._record(key, chat=snapshot.nick, account=snapshot.account, body=stored.get('body') or '',
                     observed=now(), state='reply_dispatching', task_id=task_id, reply_text=text,
                     reply_action=action_id, detail={'baseline': baseline, 'send': sent})
        with _tracing(self.runtime.history, stored.get('signal_id'), 'readback'):
            confirm, why = self._readback(key, text, baseline, matching_before)
        state = 'replied' if confirm else 'reply_unknown'
        self._record(key, chat=snapshot.nick, account=snapshot.account,
                     body=stored.get('body') or '', observed=now(), state=state, task_id=task_id,
                     reply_text=text, reply_action=action_id,
                     detail={'readback': why, 'baseline': baseline, 'send': sent,
                             'window_id': snapshot.window_id})
        self._log('reply_' + state, key, {'task_id': task_id, 'readback': why})
        return {'state': state}

    def _readback(self, key: str, text: str, baseline, matching_before: int) -> tuple[bool, str]:
        """只认发送后才出现的出向消息：历史里相同的文字不算读回成功。"""
        needle = text.replace('\u200b', '').strip()
        before = {str(item) for item in (baseline or [])}
        stored = self.known(key) or {}
        last = 'readback_not_observed'
        for _ in range(3):
            self.sleeper()
            snapshot, reason = self.reader.read(self.config.authorized_accounts)
            if snapshot is None:
                last = 'readback_%s' % reason
                continue
            if snapshot.account != stored.get('account'):
                return False, 'readback_account_changed'
            if not self.config.chat_name_matches(snapshot.account, snapshot.nick):
                return False, 'chat_name_mismatch'
            for message in reversed(snapshot.messages):
                if not message.outgoing:
                    continue
                if not message.msg_id or str(message.msg_id) in before:
                    continue
                if needle in message.text.replace('\u200b', '').strip():
                    return True, 'confirmed:' + str(message.msg_id or '')
            latest = snapshot.messages[-1] if snapshot.messages else None
            if (latest and latest.outgoing is True and _message_text(latest.text) == _message_text(text)
                    and sum(message.outgoing is True and _message_text(message.text) == _message_text(text)
                            for message in snapshot.messages) > matching_before):
                return True, 'confirmed:new_matching_outgoing'
            last = 'readback_no_new_outgoing'
        return False, last

    def _resume_pending_replies(self) -> None:
        with self.runtime.history.db() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM qq_bridge_messages WHERE state='reply_pending' AND task_id IS NOT NULL ORDER BY created,rowid")]
        waiting = set()
        for row in rows:
            if row['account'] in waiting:
                continue
            waiting.add(row['account'])
            successor = json.loads(row['detail'] or '{}').get('successor')
            if successor and any(item['id'] == successor for item in self._signals()):
                continue
            if not self._reply_allowed(row['account'], row['chat']):
                continue
            outcome = self._task_outcome(row['task_id'])
            if outcome is None:
                continue
            self._deliver_task_text(row['message_key'], row['task_id'], outcome['text'])

    def _task_outcome(self, task_id: str) -> dict | None:
        with self.runtime.history.db() as db:
            row = db.execute('SELECT state,result FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['state'] not in TERMINAL_TASK_STATES:
                return None
            state = row['state']
            if state in {'ignored', 'cancelled'}:
                return {'state': state, 'text': ''}
            try:
                result = json.loads(row['result'] or '{}')
            except ValueError:
                result = {}
            text = result.get('model_reply_text') if isinstance(result, dict) else None
            if not isinstance(text, str) or not text.strip():
                messages = db.execute(
                    "SELECT m.text FROM task_routes t JOIN reply_outbox o "
                    "ON o.task_id=t.task_id AND o.run_id=t.active_run "
                    "JOIN messages m ON m.id=o.message_id "
                    "WHERE t.task_id=? AND m.role='assistant' "
                    "AND m.link_kind IN ('model_response','screenshot_reply') ORDER BY m.rowid",
                    (task_id,)).fetchall()
                text = '\n\n'.join(message['text'] for message in messages)
        text = re.sub(r'!\[[^\]\n]*\]\([^\n)]*\)|<img\b[^>]*>', '', text, flags=re.I).strip()
        return {'state': state, 'text': text}
