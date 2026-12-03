"""SAMG-3e 真机验收的唯一执行入口（很薄：准备 → 隔离演练 → [停服务时的窄入口]）。

用法（都不需要管理员、都不重载服务）：
    python scripts/samg_acceptance_run.py prepare
    python scripts/samg_acceptance_run.py isolate            # A→B→A 全链，临时实例
    python scripts/samg_acceptance_run.py status  --ledger=<会话目录>
    python scripts/samg_acceptance_run.py arm-ledger    --ledger=<会话目录> \
           --tasks=<目标A>,<目标B> --confirm-stopped
    python scripts/samg_acceptance_run.py disarm-ledger --ledger=<会话目录> --confirm-stopped

安全边界（第六批复核后）：
- 本脚本**绝不**构造第二个 `Console` 指向正式库：那会跑租约恢复、加载独立的后台设置，
  且进程锁不共享。正式库只允许两种接触方式：
  ① 只读（`status`，`mode=ro` 打开）；
  ② 停服务后的窄入口（`arm-ledger`/`disarm-ledger`），**只读写账本行**，
     不构造 Console、不启动任何后台组件，且必须显式 `--confirm-stopped`。
- 验证用专用临时实例（独立账本 + 隔离控制队列 + 假模型），实机阶段之前不会启动
  物理 GUI 桥接。
"""
import json
import time
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT / 'scripts'))

PAGES = ROOT / 'artifacts' / 'samg-e2e' / 'pages'
LEDGER_FILE = 'conversation.sqlite3'


def _pages():
    PAGES.mkdir(parents=True, exist_ok=True)
    (PAGES / 'page-a.html').write_text(
        '<!doctype html><meta charset="utf-8"><title>ACMA 验收页 A</title>'
        '<h1>验收页 A</h1><p>这是目标 A 要读取的本地页面。</p>'
        '<ol><li>第一点</li><li>第二点</li><li>第三点</li></ol>', encoding='utf-8')
    (PAGES / 'page-b.html').write_text(
        '<!doctype html><meta charset="utf-8"><title>ACMA 验收页 B</title>'
        '<h1>验收页 B</h1><button id="go" onclick="document.title=\'已点击\'">点击我</button>',
        encoding='utf-8')
    return {'page_a': str(PAGES / 'page-a.html'), 'page_b': str(PAGES / 'page-b.html')}


class LedgerDB:
    """只暴露 `db()` 的账本适配器：让 AcceptanceBudget 直接作用于现有账本文件。

    刻意不是 ConversationStore/Console：不建表以外的任何组件、不跑租约恢复。
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / LEDGER_FILE

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None,
                                     check_same_thread=False)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA busy_timeout=5000')
            yield connection
        finally:
            connection.close()


def _budget(directory):
    from acma.acceptance_budget import AcceptanceBudget
    return AcceptanceBudget(LedgerDB(directory))


def prepare(budget_calls=8, seconds=300):
    """不需要用户操作：页面 + 启动参数 + 管理员入口 + 临时实例上的编排核对。"""
    import samg_e2e_preflight as preflight

    report = {'time': datetime.now().isoformat(timespec='seconds'),
              'network': 'none', 'guest_touched': False, 'service_reloaded': False,
              'model_calls_real': 0, 'console_constructed_on_live_ledger': False}
    report['pages'] = _pages()
    report['launcher'] = preflight.check_launcher()
    report['admin_entry'] = preflight.check_admin_entry()
    orchestrated = preflight.run_orchestrated_smoke()
    report['orchestrated'] = {'ok': orchestrated['ok'],
                              'checks': [(c['check'], c['ok']) for c in orchestrated['checks']]}
    report['ok'] = bool(report['launcher']['ok'] and not report['admin_entry']['problems']
                        and orchestrated['ok'])
    out = ROOT / 'artifacts' / 'samg-e2e' / ('acceptance-prep-%s.json'
                                            % report['time'].replace(':', ''))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    report['report'] = str(out)
    return report


def isolate(budget_calls=8, seconds=300):
    """在专用临时实例里跑完整的 A→B→A，A/B/A 共享同一份预算。

    假模型、独立账本与隔离控制队列；不启动物理 GUI 桥接，不发真实模型。
    """
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from acma.console_service import Console
    from acma.conversation import ConversationStore
    from acma.control import Store

    class Routed(BaseChatModel):
        scripts: dict = {}
        cursors: dict = {}
        calls: list = []

        @property
        def _llm_type(self):
            return 'acma-acceptance-isolated'

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            text = '\n'.join(str(getattr(m, 'content', '')) for m in messages)
            task = next((key for key in self.scripts if key in text), None)
            self.calls.append(task)
            script = self.scripts.get(task) or ['完成。']
            index = self.cursors.get(task, 0)
            action = script[min(index, len(script) - 1)]
            self.cursors[task] = index + 1
            if isinstance(action, dict):
                message = AIMessage(content='', tool_calls=[{
                    'name': action['name'], 'args': action['args'],
                    'id': 'c-%s-%d' % (task, self.cursors[task]), 'type': 'tool_call'}])
            else:
                message = AIMessage(content=str(action))
            return ChatResult(generations=[ChatGeneration(message=message)])

    checks = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        history = ConversationStore(base / 'console')
        control = Store(base / 'queue')
        console = Console(history, control)
        control.set_mode('running')
        first = console.submit('目标 A：读取测试页 A。')
        second = console.submit('目标 B：点击测试页 B。')
        outsider = console.submit('历史任务：不应被认领')
        before = {key: history.setting(key, None)
                  for key in ('summary_model_enabled', 'memory_reflection', 'task_budget_calls')}
        started = console.start_acceptance([first, second], total_calls=budget_calls,
                                           seconds=seconds, expected=[first, second])
        with history.db() as db:
            states = {row[1] for row in db.execute('SELECT task_id,state FROM event_inbox')}
        checks.append({'check': 'ready_before_any_claim', 'ok': states == {'received'},
                       'states': sorted(states), 'allowlist': started['allowlist'],
                       'total_calls': started['total_calls']})
        checks.append({'check': 'no_production_settings_written',
                       'ok': before == {key: history.setting(key, None) for key in before},
                       'settings': before})

        def script(target):
            return [{'name': 'propose_goal',
                     'args': {'kind': 'select', 'goal_id': target,
                              'reason_code': 'higher_value'}},
                    '本轮完成。']

        model = Routed(scripts={first: script(second), second: script(first)}, cursors={}, calls=[])
        console._model_for = lambda scope, config=None: model
        try:
            for _ in range(4):
                console.dispatch_once(wait=True)
        finally:
            console.stopping.set()
        status = console.acceptance_status()
        with history.db() as db:
            switches = [dict(r) for r in db.execute(
                'SELECT phase,settled,source_goal_id,target_goal_id FROM orchestration_switches '
                'ORDER BY seq')]
            runs = [row[0] for row in db.execute('SELECT task_id FROM task_runs ORDER BY rowid')]
            wakes = [row[0] for row in db.execute(
                "SELECT source_id FROM event_inbox WHERE type='task.wake' ORDER BY rowid")]
        checks.append({'check': 'a_b_a_committed',
                       'ok': len(switches) == 2
                             and all(row['phase'] == 'switch_committed' and row['settled']
                                     for row in switches),
                       'switches': [(row['source_goal_id'][-6:], row['target_goal_id'][-6:])
                                    for row in switches]})
        checks.append({'check': 'shared_budget_across_runs',
                       'ok': 0 < status['calls_used'] <= budget_calls
                             and status['calls_used'] == len(model.calls),
                       'calls_used': status['calls_used'], 'model_calls': len(model.calls),
                       'remaining': status['remaining']})
        checks.append({'check': 'outsider_never_ran', 'ok': outsider not in runs,
                       'runs': [task[-6:] for task in runs]})
        checks.append({'check': 'wake_per_return', 'ok': len(wakes) == 2 and len(set(wakes)) == 2,
                       'wakes': [key.split(':')[-1][-6:] for key in wakes]})
        # 收尾：等执行体收尾后可逆还原
        console.stopping.set()
        for thread in list(console.task_threads.values()):
            thread.join(timeout=30)
        stopped = None
        error = None
        try:
            stopped = console.stop_acceptance()
        except ValueError as failure:
            error = str(failure)
        checks.append({'check': 'reversible_teardown',
                       'ok': bool(stopped) and not stopped['active']
                             and console.allowlist() is None,
                       'error': error,
                       'allowlist': None if stopped is None else stopped['allowlist']})
        return {'ok': all(item['ok'] for item in checks), 'checks': checks,
                'budget': status, 'model_calls': len(model.calls)}


TERMINAL_STATES = {'answered', 'verified', 'error', 'cancelled', 'stopped', 'timed_out', 'refused'}
FAILURE_STATES = {'error', 'stopped', 'timed_out', 'failed', 'refused'}


def _rows(connection, sql, params=()):
    return [dict(row) for row in connection.execute(sql, params)]


READ_TOOLS = {'get_window_state', 'get_desktop_state', 'get_accessibility_tree'}
CLICK_TOOLS = {'click', 'double_click'}
INPUT_TOOLS = {'click', 'double_click', 'right_click', 'type_text', 'press_key',
               'hotkey', 'scroll', 'drag', 'move_cursor', 'set_value'}
VISIBLE_KEYS = {'title', 'caption', 'name', 'text', 'value', 'label', 'accessibility_tree',
                'tree', 'elements', 'windows', 'window', 'nodes', 'rows', 'content', 'pid',
                'window_id'}
HIDDEN_KEYS = {'stdout', 'stderr', 'error', 'errors', 'arguments', 'args', 'command', 'script',
               'prompt', 'messages', 'params', 'instruction', 'spec', 'input', 'echo'}
SUCCESS_STATE = 'succeeded'      # `control.py:TERMINAL` 里的成功终态，唯一可信的成功字段


def _visible_strings(node, depth=0):
    """只从**可见**字段取文本：跳过 stdout/stderr/error/参数回显，避免伪造证据。"""
    if depth > 12 or node is None:
        return []
    if isinstance(node, str):
        return [node]
    if isinstance(node, (int, float, bool)):
        return []
    if isinstance(node, list):
        found = []
        for item in node:
            found.extend(_visible_strings(item, depth + 1))
        return found
    if isinstance(node, dict):
        found = []
        for key, value in node.items():
            if str(key).lower() in HIDDEN_KEYS:
                continue
            if str(key).lower() in VISIBLE_KEYS or isinstance(value, (dict, list)):
                found.extend(_visible_strings(value, depth + 1))
        return found
    return []


def _envelope_facts(row):
    """`p2_desktop_agent.py:688` 的 `tool_result`：**成功态与参数**的可信来源（外层信封）。"""
    try:
        payload = json.loads(row['data'] or '{}')
    except ValueError:
        return None
    arguments = payload.get('arguments') or {}
    return {'seq': row['seq'], 'time': row['time'], 'task_id': row['task_id'],
            'tool': payload.get('tool'), 'state': payload.get('state'),
            'action_id': payload.get('action_id'),
            'pid': arguments.get('pid'), 'window_id': arguments.get('window_id'),
            'arguments': arguments,
            'result': payload.get('result') if isinstance(payload.get('result'), dict) else {},
            'refused': bool((payload.get('result') or {}).get('error')
                            or (payload.get('result') or {}).get('refusal'))}


def _native_facts(row):
    """`deep_agent.py:721` 的 `native_tool_result`：内层是**裸结果**（观测字段），无 state。"""
    try:
        payload = json.loads(row['data'] or '{}')
    except ValueError:
        return None
    result = payload.get('result') if isinstance(payload.get('result'), dict) else {}
    call_id = str(payload.get('call_id') or '')
    call_run = call_id.split(':')[0] if ':' in call_id else None
    declared_run = payload.get('run_id')
    title = result.get('window_title') or result.get('title') or ''
    receipt = result.get('receipt') if isinstance(result.get('receipt'), dict) else {}
    return {'seq': row['seq'], 'time': row['time'], 'task_id': row['task_id'],
            'tool': payload.get('tool'),
            'receipt': receipt,
            'call_id': call_id,
            'action_id': receipt.get('action_id'),
            'receipt_state': receipt.get('state'),
            'receipt_token': receipt.get('element_token'),
            'readback_source': result.get('readback_source') or receipt.get('readback_source'),
            'run_id': call_run or declared_run,
            'run_conflict': bool(call_run and declared_run and call_run != declared_run),
            'pid': result.get('pid') or receipt.get('pid'),
            'window_id': result.get('window_id') or receipt.get('window_id'),
            'title': str(title), 'observed_at': result.get('observed_at'),
            'fresh': result.get('fresh'),
            'cached': bool(result.get('cached')),
            'coordinate_token_injected': result.get('coordinate_token_injected'),
            'capture': result.get('capture'),
            'screenshot_width': result.get('screenshot_width'),
            'screenshot_height': result.get('screenshot_height'),
            'snapshot_id': result.get('snapshot_id'),
            'elements': result.get('elements') if isinstance(result.get('elements'), list) else [],
            'refused': bool(result.get('error') or result.get('refusal') or result.get('refused')),
            'visible': ' '.join(_visible_strings(result))}


def _epoch(ts):
    """把混用格式的时间转成 epoch 秒：带偏移的按偏移，朴素时间按本机时区。

    解析失败返回 None（调用方回退到字符串比较，绝不当作相等）。
    """
    text = str(ts or '').strip()
    if not text:
        return None
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        from datetime import datetime
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    try:
        return value.timestamp() if value.tzinfo is not None else value.astimezone().timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _time_ge(left, right):
    """left >= right，混用格式也成立；无法解析时退回字符串比较。"""
    a, b = _epoch(left), _epoch(right)
    if a is None or b is None:
        return str(left or '') >= str(right or '')
    return a >= b


def _time_between(value, lower, upper):
    v, lo, hi = _epoch(value), _epoch(lower), _epoch(upper)
    if None in (v, lo, hi):
        return False
    return lo <= v <= hi


def _norm_ts(value):
    text = str(value or '').strip().replace(' ', 'T')
    return text[:26]


def _as_envelope_fact(item):
    """信封既可能是原始行，也可能已转成 facts dict。"""
    if isinstance(item, dict) and 'tool' in item:
        return item
    try:
        return _envelope_facts(item) or {}
    except Exception:
        return {}


def _frame_contains(frame, x, y):
    """截图坐标系下，点 (x,y) 是否落在元素框内（保守：四边都含）。"""
    try:
        left = float(frame.get('x')); top = float(frame.get('y'))
        width = float(frame.get('w')); height = float(frame.get('h'))
    except (TypeError, ValueError):
        return False
    return left <= float(x) <= left + width and top <= float(y) <= top + height


def _envelopes_by_action(envelopes):
    index = {}
    for env in envelopes:
        action = env.get('action_id')
        if action and action not in index:
            index[str(action)] = env
    return index


def _dispatch_evidence(env):
    """派发证据的三态：'dispatched' | 'refused_before_dispatch' | 'unknown'。

    - `result.dispatch` 结构或 `dispatched=True` → dispatched；
    - `effect=refused` / `refusal` / `dispatched is False` → 明确的**派发前拒绝**（不是未知）；
    - 只有 null/缺失 → unknown（既不算已派发，也不当作 false 来定罪）。
    """
    result = env.get('result') or {}
    dispatch = result.get('dispatch')
    if isinstance(dispatch, dict) and dispatch.get('tool'):
        return {'state': 'dispatched', 'tool': dispatch.get('tool'),
                'guard': dispatch.get('guard'), 'delivery_mode': dispatch.get('delivery_mode')}
    if result.get('dispatched') is True:
        return {'state': 'dispatched', 'tool': env.get('tool'), 'guard': None, 'delivery_mode': None}
    if result.get('refusal') or result.get('effect') == 'refused' or result.get('dispatched') is False:
        return {'state': 'refused_before_dispatch', 'tool': env.get('tool')}
    return {'state': 'unknown', 'tool': env.get('tool')}


def _coordinate_strict(natives, click_fact, click_env, target, button_name, *,
                       injected=False, batch_id=None, goal_b=None, audit_rows=None):
    """坐标 opt-in 严格校验：capture 必须由**同一 B run 的成功 native read** 产生并三处相等。"""
    arguments = (click_env or {}).get('arguments') or {}
    if str(arguments.get('coordinate_space') or '') != 'screenshot_pixels':
        return False, 'coordinate_space_not_screenshot_pixels'
    for key in ('x', 'y'):
        value = arguments.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return False, 'coordinate_point_not_integer'
    for key in ('w', 'h'):
        value = arguments.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            return False, 'coordinate_box_not_numeric'
    if arguments.get('element_token') or (click_fact or {}).get('receipt_token'):
        return False, 'coordinate_click_carries_token'
    capture = str(arguments.get('capture') or '')
    if not capture:
        return False, 'coordinate_capture_missing'
    if str(target.get('capture_action') or '') != capture:
        return False, 'coordinate_capture_mismatch'
    x, y = arguments.get('x'), arguments.get('y')
    if x is None or y is None:
        return False, 'coordinate_point_missing'
    run_id = str((click_fact or {}).get('run_id') or '')
    pid, wid = (click_fact or {}).get('pid'), (click_fact or {}).get('window_id')
    seq = (click_fact or {}).get('seq')
    bound = [f for f in (natives or [])
             if str(f.get('capture') or '') == capture
             and f.get('tool') in READ_TOOLS
             and str(f.get('run_id') or '') == run_id
             and (f.get('pid'), f.get('window_id')) == (pid, wid)
             and not f.get('refused')
             and not f.get('cached')
             and f.get('fresh') is not False
             and not f.get('run_conflict')
             and str(f.get('receipt_state') or '') == SUCCESS_STATE
             and str(f.get('readback_source') or '') != 'cached_observation'
             and seq is not None and f.get('seq') is not None and f.get('seq') < seq]
    if not bound:
        return False, 'coordinate_capture_unbound'
    fact = bound[0]
    if str((fact.get('receipt') or {}).get('action_id') or '') != capture:
        return False, 'coordinate_capture_receipt_mismatch'
    width = fact.get('screenshot_width')
    height = fact.get('screenshot_height')
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return False, 'coordinate_screenshot_size_missing'
    if not (0 <= x < width and 0 <= y < height):
        return False, 'coordinate_point_outside_screenshot'
    native_buttons = [e for e in (fact.get('elements') or [])
                      if isinstance(e, dict) and str(e.get('role')) == 'Button'
                      and str(e.get('label') or e.get('name') or '').strip() == str(button_name).strip()
                      and e.get('enabled') is True]
    frame = (native_buttons[0].get('screenshot_frame') if native_buttons else None) or {}
    if not all(k in frame for k in ('x', 'y', 'w', 'h')):
        return False, 'coordinate_native_frame_missing'
    if not all(isinstance(frame[k], int) and not isinstance(frame[k], bool)
               and frame[k] > 0 for k in ('w', 'h')):
        return False, 'coordinate_native_frame_invalid'
    if not (frame['x'] <= x < frame['x'] + frame['w']
            and frame['y'] <= y < frame['y'] + frame['h']):
        return False, 'coordinate_point_outside_button'
    enabled = [e for e in (fact.get('elements') or [])
               if isinstance(e, dict) and str(e.get('role')) == 'Button'
               and str(e.get('label') or e.get('name') or '').strip() == str(button_name).strip()
               and e.get('enabled') is True
               and not e.get('element_token')]
    if len(enabled) != 1:
        return False, 'coordinate_target_not_unique_enabled'
    if len(bound) != 1:
        return False, 'coordinate_capture_not_unique'
    mark = fact.get('coordinate_token_injected')
    if injected:
        raw_token = str((target or {}).get('token') or '')
        if not raw_token:
            return False, 'injected_requires_raw_envelope_token'
        if enabled[0].get('element_token'):
            return False, 'injected_native_button_still_has_token'
        expected = {'scope': {'batch_id': batch_id, 'task_id': goal_b,
                              'run_id': run_id, 'pid': pid, 'window_id': wid},
                    'action_id': capture, 'capture': capture,
                    'original_had_token': True}
        if not isinstance(mark, dict):
            return False, 'injected_native_mark_missing'
        mark_scope = mark.get('scope') or {}
        want_scope = {'batch_id': str(batch_id), 'task_id': str(goal_b),
                      'run_id': str(run_id), 'pid': str(pid), 'window_id': str(wid)}
        got_scope = {k: str(mark_scope.get(k)) for k in want_scope}
        if got_scope != want_scope:
            return False, 'injected_native_mark_scope_mismatch'
        if (str(mark.get('action_id')) != capture or str(mark.get('capture')) != capture
                or mark.get('original_had_token') is not True):
            return False, 'injected_native_mark_action_mismatch'
        rows = []
        for row in (audit_rows or []):
            body = row.get('data') if isinstance(row, dict) else None
            if not isinstance(body, dict):
                continue
            scope = body.get('scope') or {}
            if (str(scope.get('batch_id')) != str(batch_id)
                    or str(scope.get('task_id')) != str(goal_b)
                    or str(scope.get('run_id')) != str(run_id)
                    or str(scope.get('pid')) != str(pid)
                    or str(scope.get('window_id')) != str(wid)):
                continue
            if (str(body.get('action_id')) != capture
                    or str(body.get('capture')) != capture
                    or body.get('original_had_token') is not True):
                continue
            rows.append((row, body))
        if len(rows) != 1:
            return False, 'injected_audit_row_not_unique'
        audit_row, _ = rows[0]
        pre_seq = (target or {}).get('pre_seq')
        for lo, hi in ((pre_seq, audit_row.get('seq')), (audit_row.get('seq'), fact.get('seq')),
                       (fact.get('seq'), (click_fact or {}).get('seq'))):
            if lo is None or hi is None or not (lo < hi):
                return False, 'injected_timeline_invalid'
        return True, 'injected'
    if isinstance(mark, dict):
        return False, 'natural_profile_rejects_injected_view'
    return True, 'ok'


def _native_capture_target(envelopes, click_env, name, role):
    """精确链路：click.arguments.capture → 前置读取信封(action_id) → 该读取结果里的按钮截图框。

    要求（缺一即 gap）：capture 恰好等于某个**成功读取**信封的 action_id；同 pid/window；
    该读取早于点击；其 result.elements 里存在 role/label 精确匹配且 screenshot_frame 含点击点。
    """
    arguments = click_env.get('arguments') or {}
    capture = str(arguments.get('capture') or '')
    x, y = arguments.get('x'), arguments.get('y')
    if not capture or x is None or y is None:
        return None, 'no_capture_coordinates'
    pre = None
    indexed = _envelopes_by_action(envelopes) if isinstance(envelopes, (list, tuple)) else (envelopes or {})
    candidate = indexed.get(capture) if isinstance(indexed, dict) else None
    for env in ([candidate] if candidate else []):
        if env.get('tool') not in READ_TOOLS:
            return None, 'capture_action_not_read'
        if env.get('state') != SUCCESS_STATE or env.get('refused'):
            return None, 'capture_action_not_succeeded'
        if (env.get('pid'), env.get('window_id')) != (click_env.get('pid'), click_env.get('window_id')):
            return None, 'capture_different_window'
        if env.get('seq') is not None and click_env.get('seq') is not None \
                and not env['seq'] < click_env['seq']:
            return None, 'capture_not_before_click'
        pre = env
        break
    if pre is None:
        return None, 'capture_action_missing'
    for element in (pre.get('result') or {}).get('elements') or []:
        if not isinstance(element, dict):
            continue
        label = element.get('label') or element.get('name') or ''
        if name and str(label).strip() != str(name).strip():
            continue
        if role and str(element.get('role') or '') != str(role):
            continue
        frame = element.get('screenshot_frame') or element.get('frame')
        if not isinstance(frame, dict) or not _frame_contains(frame, x, y):
            continue
        return {'name': str(label), 'role': element.get('role'),
                'token': element.get('element_token'), 'frame': frame,
                'snapshot_id': (pre.get('result') or {}).get('snapshot_id'),
                'capture_action': capture, 'pre_action': pre.get('action_id'),
                'pre_seq': pre.get('seq'),
                'pre_action': pre.get('action_id'),
                'window_title': (pre.get('result') or {}).get('window_title'),
                'elements': (pre.get('result') or {}).get('elements') or []}, None
    return None, 'geometry_not_on_target'


def _dispatched_input_between(envelopes, start_seq, end_seq, *, candidate_seq):
    """两次动作之间是否有其它**已派发**的输入动作（竞争输入）。"""
    hits = []
    for env in envelopes:
        if env.get('tool') not in INPUT_TOOLS:
            continue
        seq = env.get('seq')
        if seq is None or start_seq is None or end_seq is None:
            continue
        if seq == candidate_seq or not (start_seq < seq < end_seq):
            continue
        result = env.get('result') or {}
        if result.get('dispatch') or result.get('dispatched') is True:
            hits.append({'tool': env.get('tool'), 'seq': seq, 'action_id': env.get('action_id')})
    return hits


def _control_match(natives, click_fact, name, role, page_marker=None, web_fixture=None):
    """点击的 token 必须对到**同 run、同窗口、点击之前**那次真实 UIA 记录里的预期按钮。"""
    for fact in natives:
        if fact['tool'] not in READ_TOOLS or fact['refused'] or fact['receipt'] is None:
            continue
        if fact['run_id'] != click_fact['run_id']:
            continue
        if (fact['pid'], fact['window_id']) != (click_fact['pid'], click_fact['window_id']):
            continue
        if fact['seq'] >= click_fact['seq']:
            continue
        for element in fact.get('elements') or []:
            if not isinstance(element, dict):
                continue
            token = element.get('element_token')
            if token != click_fact['receipt_token']:
                continue
            label = element.get('label') or element.get('name') or ''
            element_role = element.get('role') or ''
            if str(label).strip() == str(name).strip() and str(element_role) == str(role):
                control = {'name': label, 'role': element_role, 'token': token,
                           'from_seq': fact['seq'],
                           'page_marker': _page_marker(fact, page_marker)}
                if web_fixture:
                    # web opt-in：读取本身必须真实成功、新鲜、来自绑定的 B 窗口与精确夹具页面。
                    if (str(fact.get('pid')) != str(web_fixture.get('b_pid'))
                            or str(fact.get('window_id')) != str(web_fixture.get('b_window_id'))):
                        return None
                    if str(fact.get('receipt_state') or '') != SUCCESS_STATE:
                        return None
                    if fact.get('run_conflict'):
                        return None
                    if fact.get('cached') or fact.get('fresh') is False:
                        return None
                    if str(fact.get('readback_source') or '') == 'cached_observation':
                        return None
                    if element.get('enabled') is not True:
                        return None
                    expected = str(web_fixture.get('b_title') or 'ACMA-FX-B-68')
                    if not _web_title_matches(fact.get('title'), expected):
                        return None
                    control['mode'] = 'token'
                return control
    return None


def _page_marker(fact, marker=None):
    """用夹具特征核对页面：可访问性树/标题里出现夹具标记即可（不假设 DOM id 在 UIA 里）。

    `marker` 为空时沿用旧的“验收页”判定，保证浏览器夹具的既有证据不变。
    """
    texts = [str(fact.get('title') or '')]
    for element in fact.get('elements') or []:
        if isinstance(element, dict):
            texts.append(str(element.get('label') or ''))
            texts.append(str(element.get('name') or ''))
            texts.append(str(element.get('value') or ''))
    if marker:
        wanted = str(marker).strip()
        return any(wanted and wanted in text for text in texts)
    return any('验收页' in text for text in texts)


def budget_expired_override(report):
    return False


def _click_identity(b_click):
    """已配对的点击证据：直接用 _native_facts 的已解析字段，不再二次解析 raw data。"""
    facts = b_click[0] or {}
    receipt = b_click[1] or {}
    return {'action_id': receipt.get('action_id') or facts.get('action_id'),
            'pid': facts.get('pid'),
            'window_id': facts.get('window_id'),
            'token': facts.get('receipt_token'),
            'control': b_click[2],
            'run': str(facts.get('run_id') or ''),
            'call_id': str(facts.get('call_id') or ''),
            'seq': facts.get('seq'),
            'tool': str(facts.get('tool') or 'click'),
            'run_conflict': bool(facts.get('run_conflict'))}


def assess(directory, tasks, *, expect_b_marker='已点击', expect_batch_id=None,
           web_fixture=None, coordinate_fixture=None, coordinate_injected=False,
           expect_button_name='点击我', expect_button_role='Button', expect_page_marker='ACMA 验收页 B',
           expect_a_marker=None, native_click=False):
    """只读判定（生产字段契约；不能可靠证明就显式 evidence_gap，绝不给 passed）。

    - `acceptance_budget` 必须存在，`tasks` 与监视目标一致，`batch_id` 与监视启动时锁定的一致；
    - 有序成对：本批 A→B（settled）→ B→A（settled）；
    - 唤醒：B→A 的 `settlement.wake.event` 必须存在并与真实 task.wake 一致、已 handled；
    - B：同一 B run（`call_id` 前缀）内，先成功 click、后成功读窗口，**同一 pid/window_id**，
      且窗口 `title` **精确等于**期望标记（子串不算）；
    - A：`task_runs.event_id == wake` 的轮次里的成功可见读取；`call_id` 与 `run_id` 若同时存在必须一致；
    """
    import sqlite3
    directory = Path(directory)
    uri = 'file:%s?mode=ro' % str(directory / LEDGER_FILE).replace('\\', '/')
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        batch = connection.execute('SELECT tasks,started,batch_id,total_calls,calls_used,deadline '
                                  'FROM acceptance_budget WHERE id=1').fetchone()
        routes = {row['task_id']: row['state'] for row in connection.execute(
            'SELECT task_id,state FROM task_routes')}
        switches = _rows(connection, 'SELECT seq,switch_id,source_goal_id,target_goal_id,phase,'
                                     'settled,settlement,created_at FROM orchestration_switches ORDER BY seq')
        wakes = _rows(connection, "SELECT id,task_id,source_id,state,attempts,occurred_at "
                                  "FROM event_inbox WHERE type='task.wake' ORDER BY rowid")
        observations = _rows(connection, 'SELECT goal_id,epoch,observed_at FROM goal_observations')
        runs = _rows(connection, 'SELECT id,task_id,event_id,state,started,finished FROM task_runs ORDER BY rowid')
        tool_rows = _rows(connection, 'SELECT seq,time,task_id,data FROM events '
                                      'WHERE kind=? ORDER BY seq', ('native_tool_result',))
        envelope_rows = _rows(connection, 'SELECT seq,time,task_id,data FROM events '
                                         'WHERE kind=? ORDER BY seq', ('tool_result',))
        outcomes = {}
        for row in connection.execute("SELECT task_id,data FROM events "
                                      "WHERE kind='authoritative_task_outcome' ORDER BY seq"):
            try:
                payload = json.loads(row['data'] or '{}')
            except ValueError:
                continue
            outcomes[row['task_id']] = (payload.get('report') or {}).get('state')
    finally:
        connection.close()
    ordered = list(tasks or [])
    report = {'tasks': ordered, 'routes': {task: routes.get(task) for task in ordered},
              'outcomes': {task: outcomes.get(task) for task in ordered},
              'batch': None if batch is None else {'started': batch['started'],
                                                   'batch_id': batch['batch_id']},
              'gaps': [], 'checks': {}}
    if len(ordered) != 2:
        report.update(verdict='evidence_gap', reason='acceptance_tasks_unavailable')
        return report
    goal_a, goal_b = ordered
    if batch is None:
        report['gaps'].append('acceptance_batch_missing')
    else:
        batch_tasks = [item.strip() for item in str(batch['tasks'] or '').split(',') if item.strip()]
        if sorted(batch_tasks) != sorted(ordered):
            report['gaps'].append('acceptance_batch_tasks_mismatch')
        if expect_batch_id and batch['batch_id'] != expect_batch_id:
            report['gaps'].append('batch_identity_drifted')
    started = (batch['started'] or '') if batch is not None else ''
    report['batch'] = {**(report['batch'] or {}), 'started': started,
                       'locked_batch_id': expect_batch_id}

    def in_batch(event_time):
        return bool(started) and _time_ge(event_time, started)

    scoped = [row for row in switches
              if row['source_goal_id'] in (goal_a, goal_b) and row['target_goal_id'] in (goal_a, goal_b)
              and in_batch(row['created_at'])]
    committed = [row for row in scoped if row['phase'] == 'switch_committed']
    first = next((row for row in committed
                  if row['source_goal_id'] == goal_a and row['target_goal_id'] == goal_b), None)
    second = None
    if first is not None:
        second = next((row for row in committed
                       if row['seq'] > first['seq'] and row['source_goal_id'] == goal_b
                       and row['target_goal_id'] == goal_a), None)
    report['checks']['switch_pair'] = None if (first is None or second is None) else {
        'a_to_b': first['switch_id'], 'b_to_a': second['switch_id']}
    if first is None or second is None or not first['settled'] or not second['settled']:
        report['gaps'].append('ordered_settled_pair')
        first = first if (first is not None and first['settled']) else None
        second = second if (second is not None and second['settled']) else None
    try:
        settlement = json.loads((second or {}).get('settlement') or '{}')
    except ValueError:
        settlement = {}
    wake_event = (settlement.get('wake') or {}).get('event')
    resume_wake = None
    if second is not None and isinstance(wake_event, str) and wake_event:
        resume_wake = next((row for row in wakes
                            if row['task_id'] == goal_a and row['id'] == wake_event
                            and str(row['source_id']) == 'resume:%s:%s' % (goal_a, second['switch_id'])),
                           None)
    target_wakes = [row for row in wakes if row['task_id'] == goal_b
                    and str(row['source_id']).startswith('resume:')]
    report['checks']['target_wake'] = None if not target_wakes else {
        'id': target_wakes[-1]['id'], 'state': target_wakes[-1]['state'],
        'attempts': target_wakes[-1].get('attempts')}
    report['checks']['resume_wake'] = None if resume_wake is None else {
        'id': resume_wake['id'], 'state': resume_wake['state']}
    if resume_wake is None or resume_wake['state'] != 'handled':
        report['gaps'].append('resume_wake_missing_or_not_handled')
    # B：先用**最小 receipt 的 action_id** 把 native 事件绑到同一次调用（不靠相邻顺序）
    envelopes = [fact for fact in (_envelope_facts(row) for row in envelope_rows) if fact
                 and fact['task_id'] == goal_b]
    natives = [fact for fact in (_native_facts(row) for row in tool_rows) if fact
               and fact['task_id'] == goal_b]
    # B 分段上界：
    #  - 有回切（second）时用回切时间；
    #  - 只有 A→B 时，用**该切换 wake 关联的 B run 的真实区间**（started→finished，
    #    未结束则退到本批 deadline），保证 B 的点击/回读可独立判定；
    #  - 都不可证时保持 (None, None)，不得猜。
    upper_from_batch = None
    try:
        if batch is not None and batch['deadline'] and float(batch['deadline']) > 0:
            upper_from_batch = time.strftime('%Y-%m-%dT%H:%M:%S',
                                             time.gmtime(float(batch['deadline'])))
    except Exception:
        upper_from_batch = None
    if upper_from_batch is None:
        # 没有可用批截止时，用 B 已出现事件的最晚时间作为"截至评估时"的上界（可证、单调）
        times = [row['time'] for row in tool_rows
                 if row['task_id'] == goal_b and row.get('time')]
        if times:
            upper_from_batch = max(times)
    if first and second:
        window = (first['created_at'], second['created_at'])
    elif first:
        switch_settlement = {}
        try:
            import json as _json
            switch_settlement = _json.loads(first.get('settlement') or '{}')
        except Exception:
            switch_settlement = {}
        wake_event = (switch_settlement.get('wake') or {}).get('event')
        # 关联证据：该 wake 的发生时间（缺失则用切换时间）；B 的 run 只要在其之后启动即属本段
        wake_row = next((row for row in wakes if wake_event and row['id'] == wake_event), None)
        anchor = (wake_row or {}).get('occurred_at') or first['created_at']
        candidates = [row for row in runs
                      if row['task_id'] == goal_b and row.get('started')
                      and _norm_ts(row['started']) >= _norm_ts(anchor)]
        b_run = min(candidates, key=lambda row: _norm_ts(row['started'])) if candidates else None
        upper = None
        if b_run is not None:
            upper = b_run.get('finished') or upper_from_batch
        window = (first['created_at'], upper) if upper else (None, None)
    else:
        window = (None, None)

    def _norm(ts):
        text = str(ts or '').strip()
        if not text:
            return ''
        text = text.replace(' ', 'T')
        return text[:26]

    def in_window(fact):
        return bool(window[0] and window[1]
                    and _time_between(fact['time'], window[0], window[1]))

    by_action = {fact['action_id']: fact for fact in envelopes if fact['action_id']}
    bound = []
    paired = set()
    for fact in natives:
        if fact['run_conflict']:
            continue                     # 旧事件/归属矛盾不参与绑定
        if fact['receipt']:
            envelope = by_action.get(fact['action_id'])
            if envelope is None:
                continue
            envelope = _as_envelope_fact(envelope)
            bound.append((fact, envelope))
            paired.add(_as_envelope_fact(envelope).get('action_id'))
        elif native_click and fact['tool'] in CLICK_TOOLS:
            # 无回执的原生点击：只在**全局唯一**时与信封配对（存在多个候选即歧义，不猜）
            candidates = []
            for env in envelope_rows:
                facts = _as_envelope_fact(env)
                if (facts.get('task_id') == fact['task_id'] and facts.get('tool') == fact['tool']
                        and facts.get('action_id') not in paired and env['seq'] < fact['seq']):
                    candidates.append((env, facts))
            unclaimed_natives = [f for f in natives
                                 if f['tool'] in CLICK_TOOLS and not f['receipt']
                                 and f['task_id'] == fact['task_id']]
            if len(candidates) != 1 or len(unclaimed_natives) != 1:
                continue
            envelope, facts = candidates[0]
            candidate = dict(fact)
            candidate['pid'] = fact['pid'] or facts.get('pid')
            candidate['window_id'] = fact['window_id'] or facts.get('window_id')
            candidate['action_id'] = facts.get('action_id')
            bound.append((candidate, facts))
            paired.add(facts.get('action_id'))

    # 点击：自己证明目标控件（点击时带 token + 说明落在哪个窗口），不要求回读带 token
    ordered = list(tasks or [])
    audit_rows = []
    if coordinate_injected and len(ordered) == 2 and directory is not None:
        _path = Path(directory) / LEDGER_FILE
        if _path.exists():
            _con = sqlite3.connect('file:%s?mode=ro' % _path.as_posix(), uri=True, timeout=5)
            try:
                try:
                    for _row in _con.execute(
                            "SELECT seq, task_id, data FROM events WHERE kind=? AND task_id=?",
                            ('coordinate_token_injected', str(ordered[1]))):
                        try:
                            audit_rows.append({'seq': _row[0], 'task_id': _row[1],
                                               'data': json.loads(_row[2] or '{}')})
                        except Exception:
                            continue
                except sqlite3.Error:
                    audit_rows = []
            finally:
                _con.close()

    b_click = None
    rejected = {'click': [], 'read': []}
    # 独立回读窗口的右端：点击之后第一条同 pid/window、成功、非同一 action 的读取信封
    _reads_after = {}
    for env in envelope_rows:
        facts = _as_envelope_fact(env)
        if facts.get('tool') not in READ_TOOLS or facts.get('state') != SUCCESS_STATE:
            continue
        _reads_after.setdefault((facts.get('pid'), facts.get('window_id')), []).append(
            (facts.get('seq'), facts.get('action_id')))
    observation_seq = {}

    def _observation_seq_for(click_action):
        click_env = _envelopes_by_action([_as_envelope_fact(env) for env in envelope_rows]).get(click_action)
        if click_env is None:
            return None
        click_fact = click_env
        candidates = [seq for seq, action in _reads_after.get(
            (click_fact.get('pid'), click_fact.get('window_id')), [])
            if seq is not None and click_fact.get('seq') is not None and seq > click_fact['seq']]
        return min(candidates) if candidates else None
    for fact, envelope in bound:
        if not in_window(fact) or envelope['tool'] not in CLICK_TOOLS:
            continue
        native_shape = bool(native_click and not fact['receipt'] and not envelope['refused']
                            and envelope['state'] in {'unverified', 'unknown'})
        # 标准 token 路线的"效果待独立确认"：回执自带 token/action 且派发明确，
        # 单独不算成功，必须再有更晚的独立新鲜回读把标题从初始变成期望值。
        receipt_unverified = bool(fact['receipt'] and fact['receipt_state'] == 'unverified'
                                  and fact['receipt_token'] and not envelope['refused']
                                  and fact['pid'] and fact['window_id'])
        if receipt_unverified:
            dispatch_state = _dispatch_evidence(envelope)
            if dispatch_state['state'] != 'dispatched':
                rejected['click'].append('unverified_click_dispatch_' + dispatch_state['state'])
                continue
        if not native_shape and not receipt_unverified \
                and (envelope['state'] != SUCCESS_STATE or envelope['refused']):
            rejected['click'].append('envelope_not_succeeded')
            continue
        if not native_shape and not receipt_unverified and fact['receipt_state'] != SUCCESS_STATE:
            rejected['click'].append('receipt_not_succeeded')
            continue
        if not native_shape and not receipt_unverified \
                and (not fact['receipt_token'] or not fact['pid'] or not fact['window_id']):
            rejected['click'].append('target_control_unproven')
            continue
        if fact['refused']:
            rejected['click'].append('error_or_refusal_payload')
            continue
        if native_shape:
            fact['pid'] = fact['pid'] or envelope.get('pid')
            fact['window_id'] = fact['window_id'] or envelope.get('window_id')
        # 旧默认（浏览器夹具）保持原语义；显式传入非同默认标记时才按标记核对，
        # 以免既有浏览器证据的判定口径发生变化。
        marker_for_control = expect_page_marker if expect_page_marker != 'ACMA 验收页 B' else None
        if coordinate_fixture:
            if (str(fact.get('pid')) != str(coordinate_fixture.get('b_pid'))
                    or str(fact.get('window_id')) != str(coordinate_fixture.get('b_window_id'))):
                rejected['click'].append('coordinate_window_mismatch')
                continue
            if fact.get('cached') or fact.get('fresh') is False:
                rejected['click'].append('coordinate_cached_read')
                continue
            control = None
        else:
            control = _control_match(natives, fact, expect_button_name, expect_button_role,
                                     marker_for_control, web_fixture=web_fixture)
            if control is not None and coordinate_fixture:
                control = None
        if control is None:
            if web_fixture or (not native_click):
                rejected['click'].append('control_not_in_pre_click_uia')
                continue
            # 原生 opt-in：只受理 capture→前置读取 action 的精确链路
            envelope_facts = [_as_envelope_fact(env) for env in envelope_rows]
            target, reason = _native_capture_target(envelope_facts, envelope,
                                                    expect_button_name, expect_button_role)
            if target is None:
                rejected['click'].append('native_capture_' + str(reason))
                continue
            if coordinate_fixture:
                ok_c, why_c = _coordinate_strict(
                    natives, fact, envelope, target, expect_button_name,
                    injected=bool(coordinate_injected),
                    batch_id=(str(batch['batch_id']) if batch is not None else None),
                    goal_b=(str(ordered[1]) if len(ordered) > 1 else None),
                    audit_rows=audit_rows)
                if not ok_c:
                    rejected['click'].append(why_c)
                    continue
                injected_ok = (why_c == 'injected')
            dispatch_state = _dispatch_evidence(envelope)
            if dispatch_state['state'] != 'dispatched':
                rejected['click'].append('native_dispatch_' + dispatch_state['state'])
                continue
            competing = _dispatched_input_between(
                envelope_facts, target.get('pre_seq'),
                _observation_seq_for(envelope.get('action_id')),
                candidate_seq=envelope.get('seq'))
            if competing:
                rejected['click'].append('native_competing_input')
                continue
            control = {'name': target['name'], 'role': target['role'],
                       'token': (None if (coordinate_fixture and injected_ok) else target['token']),
                       'injected': bool(coordinate_fixture and injected_ok),
                       'from_seq': target.get('pre_seq'),
                       'page_marker': _page_marker({'title': target.get('window_title') or '',
                                                    'elements': target.get('elements') or []},
                                                   expect_page_marker),
                       'mode': 'capture_coordinates', 'frame': target['frame'],
                       'snapshot_id': target['snapshot_id'],
                       'capture_action': target['capture_action']}
        b_click = (fact, envelope, control)
        break
    # 独立回读：另一条 action_id、时间更晚、同一 run/window、真实新鲜、标题精确
    b_read_env = None
    b_read_native = None
    if b_click is not None:
        click_fact, click_env, click_control = b_click
        for fact, envelope in bound:
            if not in_window(fact) or envelope['tool'] not in READ_TOOLS:
                continue
            if fact['action_id'] == click_fact['action_id']:
                rejected['read'].append('same_action_as_click')
                continue
            if fact['run_id'] != click_fact['run_id']:
                rejected['read'].append('different_run')
                continue
            if (fact['pid'], fact['window_id']) != (click_fact['pid'], click_fact['window_id']):
                rejected['read'].append('different_window')
                continue
            if fact['seq'] <= click_fact['seq']:
                rejected['read'].append('not_after_click')
                continue
            if envelope['state'] != SUCCESS_STATE or envelope['refused']:
                rejected['read'].append('envelope_not_succeeded')
                continue
            if fact['receipt_state'] != SUCCESS_STATE:
                rejected['read'].append('receipt_not_succeeded')
                continue
            if fact['refused']:
                rejected['read'].append('error_or_refusal_payload')
                continue
            if fact['readback_source'] == 'cached_observation':
                rejected['read'].append('cached_observation')
                continue
            if (envelope['tool'], envelope['pid'], envelope['window_id']) != \
                    (fact['receipt'].get('tool'), fact['receipt'].get('pid'),
                     fact['receipt'].get('window_id')):
                rejected['read'].append('envelope_receipt_mismatch')
                continue
            if web_fixture:
                if fact.get('cached') or fact.get('fresh') is False:
                    rejected['read'].append('cached_read')
                    continue
                if (str(fact.get('pid')) != str(web_fixture.get('b_pid'))
                        or str(fact.get('window_id')) != str(web_fixture.get('b_window_id'))):
                    rejected['read'].append('window_mismatch')
                    continue
                if not _web_title_matches(fact['title'], expect_b_marker):
                    rejected['read'].append('title_mismatch')
                    continue
            elif str(fact['title']).strip() != str(expect_b_marker).strip():
                rejected['read'].append('title_mismatch')
                continue
            b_read_env = envelope
            b_read_native = fact
            break
    report['rejected_candidates'] = rejected
    b_observation = any(row['goal_id'] == goal_b and in_batch(row['observed_at'])
                        and (not first or _time_ge(row['observed_at'], first['created_at']))
                        for row in observations)
    report['checks']['b_evidence'] = {
        'click': None if b_click is None else _click_identity(b_click),
        'read_envelope': None if b_read_env is None else {'action_id': b_read_env['action_id'],
                                                          'pid': b_read_env['pid'],
                                                          'window_id': b_read_env['window_id']},
        'read_native': None if b_read_native is None else {'title': b_read_native['title'],
                                                           'pid': b_read_native['pid'],
                                                           'window_id': b_read_native['window_id'],
                                                           'run': b_read_native['run_id'],
                                                           'action_id': b_read_native['action_id']},
        'observation': b_observation}
    if b_click is None:
        report['gaps'].append('b_click_target_unproven')
    elif not b_click[2].get('page_marker') and str(b_click[0]['title']).strip() != str(expect_page_marker).strip():
        report['gaps'].append('b_fixture_page_unverified')
    if b_read_native is None:
        report['gaps'].append('b_same_run_window_exact_title_readback')
    # A：必须是该 wake 开启的那一轮 run 里的新可见读取（裸结果 + run 归属一致）
    wake_run = None
    a_read = None
    a_mismatch = []
    if resume_wake is not None:
        wake_run = next((row for row in runs
                         if row['task_id'] == goal_a and row['event_id'] == resume_wake['id']), None)
    if wake_run is not None:
        for row in tool_rows:
            if row['task_id'] != goal_a:
                continue
            fact = _native_facts(row)
            if not fact or fact['tool'] not in READ_TOOLS or fact['refused']:
                continue
            if fact['run_conflict'] or fact['run_id'] != wake_run['id']:
                continue
            if not fact['receipt'] or fact['receipt_state'] != SUCCESS_STATE:
                continue
            if fact['readback_source'] == 'cached_observation':
                continue
            a_envelope = next((env for env in envelope_rows
                               if env['task_id'] == goal_a
                               and (_envelope_facts(env) or {}).get('action_id') == fact['action_id']), None)
            a_env_fact = _envelope_facts(a_envelope) if a_envelope is not None else None
            if a_env_fact is None or a_env_fact['state'] != SUCCESS_STATE:
                continue
            if (a_env_fact['tool'], a_env_fact['pid'], a_env_fact['window_id']) != \
                    (fact['receipt'].get('tool'), fact['receipt'].get('pid'),
                     fact['receipt'].get('window_id')):
                continue
            if not fact['visible'].strip():
                continue
            fixture = web_fixture or coordinate_fixture
            if fixture:
                if fact.get('cached') or fact.get('fresh') is False:
                    rejected['read'].append('a_cached_read')
                    continue
                a_pid = fixture.get('a_pid')
                if coordinate_fixture and not a_pid:
                    rejected['read'].append('a_binding_missing')
                    continue
                if a_pid is not None and (str(fact.get('pid')) != str(a_pid)
                        or str(fact.get('window_id')) != str(fixture.get('a_window_id'))):
                    rejected['read'].append('a_window_mismatch')
                    continue
            if web_fixture:
                if expect_a_marker and not _web_title_matches(fact['title'], expect_a_marker):
                    a_mismatch.append(str(fact['title']).strip())
                    continue
            elif expect_a_marker and str(fact['title']).strip() != str(expect_a_marker).strip():
                a_mismatch.append(str(fact['title']).strip())
                continue
            a_read = fact
            break
    a_observation = None
    if wake_run is not None:
        for row in observations:
            if row['goal_id'] != goal_a:
                continue
            if str(row['observed_at'] or '') < str(wake_run['started'] or ''):
                continue
            epoch_floor = settlement.get('epoch')
            if isinstance(epoch_floor, int) and row['epoch'] is not None and int(row['epoch']) < epoch_floor:
                continue
            a_observation = {'epoch': row['epoch'], 'observed_at': row['observed_at']}
    report['checks']['a_evidence'] = {
        'wake_run': None if wake_run is None else wake_run['id'],
        'read': None if a_read is None else {'run': a_read['run_id'], 'conflict': a_read['run_conflict']},
        'observation': a_observation,
        'expected_marker': expect_a_marker,
        'mismatched_titles': a_mismatch[:3],
        'observation_source': ('goal_observations' if a_observation is not None
                                else 'wake_run_read')}
    if expect_a_marker and a_read is None and a_mismatch:
        report['gaps'].append('a_window_marker_mismatch')
    a_read_in_run = bool(a_read and _time_ge(a_read.get('observed_at') or '',
                                             wake_run.get('started') if wake_run else ''))
    if wake_run is None or a_read is None or not a_read_in_run:
        report['gaps'].append('a_new_read_in_wake_run')
        if a_read is None and wake_run is not None:
            report['gaps'].append('a_read_binding_missing')
    failed = [task for task in ordered
              if routes.get(task) in FAILURE_STATES or outcomes.get(task) in FAILURE_STATES]
    if failed:
        report.update(verdict='failed_early', reason='target_failed:%s' % failed[-1])
        return report
    if not report['gaps']:
        report.update(verdict='passed', reason='batch_scoped_ordered_pair_with_run_window_level_evidence')
        return report
    budget = None
    if batch is not None:
        budget = {'total_calls': batch['total_calls'], 'calls_used': batch['calls_used'],
                  'deadline': batch['deadline']}
    report['budget_snapshot'] = budget
    calls_exhausted = bool(budget and budget['total_calls'] is not None
                           and budget['calls_used'] is not None
                           and budget['calls_used'] >= budget['total_calls'])
    deadline_passed = bool(budget and budget['deadline'] and time.time() >= float(budget['deadline']))
    target_wake = report['checks'].get('target_wake') or {}
    wake_unclaimed = bool(target_wake) and int(target_wake.get('attempts') or 0) == 0
    if calls_exhausted and not budget_expired_override(report):
        report.update(verdict='budget_exhausted',
                      reason='calls_used>=total_calls:' + ','.join(report['gaps']))
        return report
    if deadline_passed:
        report.update(verdict='wall_clock_expired', reason='deadline_passed:' + ','.join(report['gaps']))
        return report
    if any(routes.get(task) not in TERMINAL_STATES for task in ordered):
        reason = 'evidence_pending:' + ','.join(report['gaps'])
        if wake_unclaimed:
            reason = 'wake_not_claimed:' + reason
        report.update(verdict='running', reason=reason)
        return report
    report.update(verdict='evidence_gap', reason='missing:' + ','.join(report['gaps']))
    return report


def settled_forward_switches(directory, tasks):
    """只读：统计本批 A→B 方向、committed+settled 的切换数（旧/错批不计）。"""
    path = Path(directory) / LEDGER_FILE
    if not path.exists() or len(tasks) < 2:
        return 0
    connection = sqlite3.connect('file:%s?mode=ro' % path.as_posix(), uri=True, timeout=5)
    try:
        try:
            row = connection.execute(
                "SELECT COUNT(*) FROM orchestration_switches WHERE phase='switch_committed' "
                "AND settled=1 AND source_goal_id=? AND target_goal_id=?",
                (str(tasks[0]), str(tasks[1]))).fetchone()
        except sqlite3.Error:
            return 0
        return int(row[0] if row else 0)
    finally:
        connection.close()


def _web_title_matches(actual, expected):
    """web 夹具标题归一：精确匹配，或 `标题 - 配置文件 - Microsoft Edge` 且剥 U+200B。"""
    title = str(actual or '').replace('\u200b', '')
    if title == expected:
        return True
    parts = title.split(' - ')
    return (len(parts) in (2, 3) and parts[0] == expected
            and parts[-1] == 'Microsoft Edge'
            and (len(parts) == 2 or bool(parts[1].strip())))


def _recovery_runs_finished(directory, wake_run, b_run):
    """opt-in：A 恢复 run 与 B 恢复 run 都必须已结束（schema 兼容旧小库）。"""
    path = Path(directory) / LEDGER_FILE
    if not path.exists():
        return False, 'no_ledger'
    connection = sqlite3.connect('file:%s?mode=ro' % path.as_posix(), uri=True, timeout=5)
    try:
        try:
            rows = {r[0]: dict(zip(('state', 'finished'), (r[1], r[2])))
                    for r in connection.execute(
                        'SELECT id, state, finished FROM task_runs WHERE id IN (?, ?)',
                        (str(wake_run or ''), str(b_run or '')))}
        except sqlite3.Error:
            return False, 'runs_schema_unsupported'
    finally:
        connection.close()
    for run_id in (wake_run, b_run):
        row = rows.get(str(run_id or ''))
        if not row:
            return False, 'run_missing:%s' % run_id
        if str(row.get('state') or '') in ('running', 'claimed', 'in_progress'):
            return False, 'run_active:%s' % run_id
        if not str(row.get('finished') or '').strip():
            return False, 'run_unfinished:%s' % run_id
    return True, 'ok'


def third_switch_evidence(directory, tasks, batch_id=None, click=None, marker=None,
                         web_fixture=False, read_native=None, window_title=None, completed_recovery=None):
    """只读：本批第三条 A→B 是否由产品 advisory 驱动，且带唯一 wake/run 绑定。"""
    path = Path(directory) / LEDGER_FILE
    if not path.exists() or len(tasks) < 2:
        return False, 'no_ledger'
    source, target = str(tasks[0]), str(tasks[1])
    connection = sqlite3.connect('file:%s?mode=ro' % path.as_posix(), uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        try:
            switches = [dict(r) for r in connection.execute(
                "SELECT seq, switch_id, phase, settled, source_goal_id, target_goal_id, "
                "decision_id, settlement, run_id FROM orchestration_switches "
                "WHERE source_goal_id IN (?, ?) AND target_goal_id IN (?, ?) "
                "ORDER BY seq", (source, target, source, target))]
        except sqlite3.Error as error:
            return False, 'switch_query_error:%s' % str(error)[:60]
        try:
            runs = [dict(r) for r in connection.execute(
                'SELECT id, task_id, event_id FROM task_runs')]
        except sqlite3.Error as error:
            return False, 'run_query_error:%s' % str(error)[:60]
        try:
            inbox = [dict(r) for r in connection.execute(
                "SELECT id, task_id, source_id, state FROM event_inbox "
                "WHERE type='task.wake' AND source='switch'")]
        except sqlite3.Error as error:
            return False, 'wake_query_error:%s' % str(error)[:60]
        try:
            advisory_rows = [json.loads(row[0]) for row in connection.execute(
                "SELECT data FROM events WHERE task_id=? AND kind='samg4_advisory'",
                (source,))]
        except sqlite3.Error as error:
            return False, 'advisory_query_error:%s' % str(error)[:60]
    finally:
        connection.close()
    ordered = sorted((row for row in switches
                      if str(row['phase']) == 'switch_committed' and row.get('settled')),
                     key=lambda row: row.get('seq') or 0)
    if len(ordered) < 3:
        return False, 'chain_incomplete'
    first, second, third = ordered[-3], ordered[-2], ordered[-1]
    def ab(row):
        return (str(row['source_goal_id']) == source
                and str(row['target_goal_id']) == target)
    def ba(row):
        return (str(row['source_goal_id']) == target
                and str(row['target_goal_id']) == source)
    if not (ab(first) and ba(second) and ab(third)):
        return False, 'chain_order_invalid'
    decision = str(third.get('decision_id') or '')
    if not decision.startswith('advisory:'):
        return False, 'third_not_product_advisory'
    source_run = str(third.get('run_id') or '')
    matched = [item for item in advisory_rows
               if str(item.get('target') or '') == target
               and (batch_id is None or str(item.get('batch_id') or '') == str(batch_id))
               and decision == 'advisory:%s:%s' % (item.get('plan_id'), item.get('run_id'))
               and (not source_run
                    or str(item.get('run_id') or '') == source_run)]
    if not matched:
        return False, 'third_advisory_unbound'
    try:
        settlement = json.loads(third.get('settlement') or '{}')
    except Exception:
        settlement = {}
    event_id = (settlement.get('wake') or {}).get('event')
    if not event_id:
        return False, 'third_wake_missing'
    wakes = [row for row in inbox if str(row['id']) == str(event_id)]
    if len(wakes) != 1:
        return False, 'third_wake_not_unique'
    wake = wakes[0]
    if str(wake.get('task_id')) != target:
        return False, 'third_wake_wrong_target'
    if str(wake.get('source_id') or '') != 'resume:%s:%s' % (target, third['switch_id']):
        return False, 'third_wake_source_mismatch'
    if str(wake.get('state')) not in {'handled', 'done'}:
        return False, 'third_wake_%s' % wake.get('state')
    bound = [row for row in runs if str(row.get('event_id') or '') == str(event_id)]
    if len(bound) != 1:
        return False, 'third_run_not_unique'
    if str(bound[0].get('task_id')) != target:
        return False, 'third_run_wrong_target'
    if completed_recovery is not None:
        want = completed_recovery
        if (str(first.get('switch_id')) != str(want.get('a_to_b'))
                or str(second.get('switch_id')) != str(want.get('b_to_a'))):
            return False, 'recovery_pair_mismatch'
        if not source_run or source_run != str(want.get('a_run') or ''):
            return False, 'recovery_a_run_mismatch'
        a_wake = str(want.get('a_wake') or '')
        if not a_wake:
            return False, 'recovery_a_wake_missing'
        a_rows = [row for row in runs
                  if str(row.get('task_id')) == source
                  and str(row.get('event_id') or '') == a_wake]
        if len(a_rows) != 1:
            return False, 'recovery_a_run_not_unique'
        if str(a_rows[0].get('id')) != source_run:
            return False, 'recovery_a_run_unbound'
        ok_runs, why_runs = _recovery_runs_finished(directory, source_run,
                                                   str(bound[0].get('id') or ''))
        if not ok_runs:
            return False, why_runs
    if click is None:
        return True, 'complete'
    pid = click.get('pid')
    window_id = click.get('window_id') or click.get('hwnd')
    action_id = click.get('action_id')
    if not pid or not window_id:
        return False, 'click_evidence_incomplete'
    run_id_bound = str(bound[0].get('id') or '')
    connection = sqlite3.connect('file:%s?mode=ro' % path.as_posix(), uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        try:
            rows = [dict(r) for r in connection.execute(
                "SELECT seq, time, task_id, kind, data FROM events WHERE task_id=? "
                "AND kind='native_tool_result' ORDER BY seq", (target,))]
            envelopes = [dict(r) for r in connection.execute(
                "SELECT seq, time, task_id, kind, data FROM events WHERE task_id=? "
                "AND kind='tool_result' ORDER BY seq", (target,))]
        except sqlite3.Error as error:
            return False, 'event_query_error:%s' % str(error)[:60]
    finally:
        connection.close()

    def payload(row):
        try:
            return json.loads(row.get('data') or '{}')
        except Exception:
            return {}

    def own_run(row):
        body = payload(row)
        call_id = str(body.get('call_id') or '')
        run_field = str(body.get('run_id') or '')
        if not call_id.startswith(run_id_bound + ':'):
            return False
        if run_field and run_field != run_id_bound:
            return False          # 外层 run_id 与 call_id 冲突 → 不算本 run
        return True

    def envelope_index():
        index = {}
        for row in envelopes:
            body = payload(row)
            key = str(body.get('action_id') or body.get('call_id') or '')
            if key:
                index.setdefault(key, []).append(body)
        return index

    ENVELOPES = envelope_index()

    def success_pair(body):
        result = body.get('result') or {}
        receipt = result.get('receipt') or {}
        if str(receipt.get('state') or '') not in {'succeeded', 'ok', 'complete'}:
            return False
        key = str(receipt.get('action_id') or body.get('call_id') or '')
        if not key:
            return False
        want_tool = str(body.get('tool') or '')
        for item in ENVELOPES.get(key, []):
            state = str(item.get('state') or item.get('status') or '')
            if state != 'succeeded':          # 空/ok/finished 不算成功
                continue
            if item.get('refusal') or item.get('error'):
                continue
            if str(item.get('tool') or '') != want_tool:
                continue
            arguments = item.get('arguments') or {}
            if str(arguments.get('pid')) != str(pid):
                continue
            if str(arguments.get('window_id')) != str(window_id):
                continue
            return True
        return False

    allowed_action = str((click or {}).get('action_id') or '')
    allowed_run = str((click or {}).get('run') or '')
    allowed_tool = str((click or {}).get('tool') or 'click')
    allowed_call = str((click or {}).get('call_id') or '')
    allowed_seq = (click or {}).get('seq')
    inputs = set()
    unknown_inputs = 0
    reads = []
    for row in rows:
        body = payload(row)
        tool = str(body.get('tool') or '')
        result = body.get('result') or {}
        receipt = result.get('receipt') or {}
        action_id = str(receipt.get('action_id') or '')
        call_id = str(body.get('call_id') or '')
        event_run = str(body.get('run_id') or (call_id.split(':', 1)[0] if ':' in call_id else ''))
        if tool in INPUT_TOOLS:
            if (allowed_seq is not None and row.get('seq') == allowed_seq
                    and tool == allowed_tool and not own_run(row)):
                continue                      # assess 已配对的原派发行（非恢复 run、同工具）
            if (str((result.get('verification') or {}).get('status') or '') == 'refused'
                    and result.get('dispatched') is False
                    and not result.get('action_id') and not result.get('receipt')
                    and not result.get('dispatch')):
                continue                      # 明确 false 且无派发结构证据才算未派发
            if own_run(row):
                inputs.add(action_id or ('seq:%s' % row.get('seq')))
                continue
            if (allowed_action and allowed_run and allowed_call and action_id == allowed_action
                    and tool == allowed_tool and event_run == allowed_run
                    and call_id == allowed_call):
                continue                      # 同一派发：action/tool/run/完整 call_id 全等
            if action_id:
                inputs.add('foreign:%s' % action_id)
            else:
                unknown_inputs += 1
            continue
        if not own_run(row):
            continue
        if tool != 'get_window_state' or not isinstance(result, dict):
            continue
        if str(result.get('pid')) != str(pid):
            continue
        if str(result.get('window_id') or result.get('hwnd')) != str(window_id):
            continue
        title = result.get('window_title')
        title_matches = (_web_title_matches(title, marker) if web_fixture
                         else str(title or '') == str(marker))
        if not title_matches:
            continue
        if result.get('cached') or result.get('fresh') is False or result.get('error'):
            continue
        if not success_pair(body):
            continue
        reads.append(row)
    if not reads:
        return False, 'recovery_read_missing'
    if inputs:
        replayed = {item for item in inputs
                    if allowed_action and item == allowed_action}
        if replayed:
            return False, 'click_replayed_in_recovery_run'
        return False, 'input_during_recovery:%d' % len(inputs)
    if unknown_inputs:
        return False, 'unknown_input_during_recovery:%d' % unknown_inputs
    return True, 'complete'


def accepted_forward_select(directory, tasks, now=None, window=60, expect=None):
    """只读：本批源 A 的当前 run 是否有指向 B 的、未被取代的 accepted select。"""
    import datetime as _dt
    path = Path(directory) / LEDGER_FILE
    if not path.exists() or len(tasks) < 2:
        return None
    source, target = str(tasks[0]), str(tasks[1])
    connection = sqlite3.connect('file:%s?mode=ro' % path.as_posix(), uri=True, timeout=5)
    try:
        try:
            run_row = connection.execute(
                "SELECT id FROM task_runs WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                (source,)).fetchone()
            if run_row is None:
                return None
            run_id = str(run_row[0])
            latest = connection.execute(
                "SELECT decision_id, time, kind, goal_id, outcome, reject_reason "
                "FROM orchestration_decisions WHERE run_id=? "
                "ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
        except sqlite3.Error:
            return None
    finally:
        connection.close()
    if latest is None:
        return None
    decision_id, raw_time, kind, goal_id, outcome, reject = latest
    # 该 run 的最新决定若不是"选中 B 且已接受"，一律不宽限（含转提别目标/被撤销）
    if str(kind) != 'select' or str(goal_id) != target:
        return None
    if str(outcome) != 'accepted' or reject:
        return None
    if not decision_id:
        return None
    moment = now or _dt.datetime.now(_dt.timezone.utc)
    try:
        stamp = _dt.datetime.fromisoformat(str(raw_time))
        age = (moment - stamp).total_seconds()
    except (ValueError, TypeError):
        return None
    if expect is not None:
        if (str(expect.get('run_id') or '') != str(run_id)
                or str(expect.get('decision_id') or '') != str(decision_id)):
            return None
    if age < 0:
        return None
    if age > window and expect is None:
        return None
    return {'age': age, 'run_id': run_id, 'decision_id': str(decision_id)}


def early_stop_reason(calls_used, switches, threshold):
    """阈值内没有任何本批 A→B settled 切换 → 返回早停原因（否则 None）。"""
    if threshold is None:
        return None
    try:
        used = int(calls_used or 0)
        have = int(switches or 0)
        limit = int(threshold)
    except (TypeError, ValueError):
        return None
    if have > 0:
        return None
    if used >= limit:
        return 'no_forward_switch_by_%d_calls' % limit
    return None


def monitor(directory, tasks, *, timeout=330, poll=5, sleep=time.sleep, clock=time.monotonic,
            web_fixture=None, coordinate_fixture=None, expect_batch_id=None,
            coordinate_injected=False,
            base=None, page_marker=None, b_marker=None, a_marker=None,
            button_name=None, button_role=None, native_click=False,
            switch_after_calls=None, settle_grace=5, require_third_switch=False):
    """轮询直到**权威判定**给出终局（失败/通过/结束），或到达 timeout。"""
    _pinned = None
    started = clock()
    locked_batch = expect_batch_id or read_status(directory).get('acceptance', {}).get('batch_id')
    history = []
    grace_since = None
    injected_grace_since = None
    recovery_grace_since = None
    while True:
        markers = {}
        if page_marker: markers['expect_page_marker'] = page_marker
        if b_marker: markers['expect_b_marker'] = b_marker
        if a_marker: markers['expect_a_marker'] = a_marker
        if button_name: markers['expect_button_name'] = button_name
        if button_role: markers['expect_button_role'] = button_role
        if native_click: markers['native_click'] = True
        sample = assess(directory, tasks, expect_batch_id=locked_batch,
                        web_fixture=web_fixture, coordinate_fixture=coordinate_fixture,
                        coordinate_injected=coordinate_injected,
                        **markers)
        status = read_status(directory)
        acceptance = status.get('acceptance') or {}
        current_batch = acceptance.get('batch_id')
        if locked_batch and current_batch and str(current_batch) != str(locked_batch):
            sample['verdict'] = 'batch_changed'
            sample['locked_batch'] = locked_batch
            sample['current_batch'] = current_batch
            sample['elapsed'] = round(clock() - started, 1)
            history.append(sample)
            break
        sample.update(calls_used=acceptance.get('calls_used'),
                      remaining_seconds=acceptance.get('remaining_seconds'),
                      elapsed=round(clock() - started, 1))
        history.append(sample)
        if (web_fixture and require_third_switch and sample['verdict'] == 'running'
                and str(current_batch or '') == str(locked_batch or '')):
            gaps = sample.get('gaps') or []
            checks = sample.get('checks') or {}
            b_ev = checks.get('b_evidence') or {}
            a_ev = checks.get('a_evidence') or {}
            pair = checks.get('switch_pair') or {}
            resume_wake = checks.get('resume_wake') or {}
            if ('a_read_binding_missing' in gaps and 'a_new_read_in_wake_run' in gaps
                    and b_ev.get('click') and b_ev.get('read_native')):
                ok_third, how_third = third_switch_evidence(
                    directory, tasks, batch_id=locked_batch,
                    click=b_ev.get('click'), marker=b_marker,
                    web_fixture=bool(web_fixture),
                    completed_recovery={'a_run': a_ev.get('wake_run'),
                                        'a_wake': resume_wake.get('id'),
                                        'a_to_b': pair.get('a_to_b'),
                                        'b_to_a': pair.get('b_to_a')})
                if ok_third:
                    if recovery_grace_since is None:
                        recovery_grace_since = clock()
                    elif clock() - recovery_grace_since >= settle_grace:
                        sample['verdict'] = 'incomplete_a_recovery_evidence'
                        sample['reason'] = 'a_recovery_read_missing_after_completed_runs'
                        break
                else:
                    sample['recovery_precheck'] = how_third
                    recovery_grace_since = None
            else:
                recovery_grace_since = None
        if sample['verdict'] != 'running':
            if require_third_switch and sample['verdict'] == 'passed':
                checks = sample.get('checks') or {}
                click_evidence = (checks.get('b_evidence') or {}).get('click')
                ok, reason = third_switch_evidence(
                    directory, tasks,
                    batch_id=locked_batch or (acceptance.get('batch_id')),
                    click=click_evidence, marker=b_marker,
                    web_fixture=bool(web_fixture),
                    read_native=(checks.get('b_evidence') or {}).get('read_native'),
                    window_title=(web_fixture or {}).get('b_title')
                    if isinstance(web_fixture, dict) else None)
                if not ok:
                    current_batch = (acceptance.get('batch_id'))
                    total = acceptance.get('total_calls')
                    used = acceptance.get('calls_used')
                    deadline = acceptance.get('deadline')
                    now_epoch = time.time()
                    if (locked_batch and current_batch
                            and str(current_batch) != str(locked_batch)):
                        sample['verdict'] = 'batch_changed'
                    elif isinstance(total, int) and isinstance(used, int) and used >= total:
                        sample['verdict'] = 'budget_exhausted'
                        sample['reason'] = 'calls_used>=total_calls'
                    elif isinstance(deadline, (int, float)) and now_epoch >= float(deadline):
                        sample['verdict'] = 'wall_clock_expired'
                        sample['reason'] = 'acceptance_deadline_reached'
                    elif clock() - started >= timeout:
                        sample['verdict'] = 'incomplete_third_switch'
                        sample['reason'] = reason
                    else:
                        sample['verdict'] = 'running'
                        sample['waiting_for'] = 'third_switch:%s' % reason
            if sample['verdict'] != 'running':
                break
        if acceptance.get('remaining_seconds') is not None and float(acceptance['remaining_seconds']) <= 0:
            # 墙钟到期（300 秒）：保留有界退出，但不与"调用数耗尽"混为一谈
            sample['verdict'] = 'wall_clock_expired'
            break
        reason = None
        if switch_after_calls:          # 仅 opt-in 才开库统计，避免额外只读开销
            reason = early_stop_reason(acceptance.get('calls_used'),
                                       settled_forward_switches(directory, tasks),
                                       switch_after_calls)
            _found = accepted_forward_select(
                directory, tasks,
                expect=_pinned if grace_since is not None else None)
            if _found is not None and grace_since is None:
                _pinned = {'run_id': _found.get('run_id'),
                           'decision_id': _found.get('decision_id')}
            # 注入 profile：软阈值到达但本批 settled 前向切换仍为 0 时，开一次**独立**有界窗口
            # （accepted 行可能暂不可见或已超过 accepted_forward_select 的 60s age 限制）。
            if (reason and coordinate_injected and acceptance.get('active')
                    and locked_batch and str(current_batch or '') == str(locked_batch)):
                # 注入 profile：软阈值到达即用**同一个**窗口，迟到 accepted 不另开
                if injected_grace_since is None:
                    injected_grace_since = clock()
                    reason = None
                elif clock() - injected_grace_since < settle_grace:
                    reason = None
            if reason and _found is not None and not coordinate_injected:
                # 已有 accepted 但尚未结算的本批 A→B：给一次有界结算宽限
                if grace_since is None:
                    grace_since = clock()
                    reason = None
                elif clock() - grace_since < settle_grace:
                    reason = None
                else:
                    reason = 'no_settled_switch_after_grace'
            elif grace_since is not None:
                # 已正序 settle 或提议失效：结束宽限计时，回到普通轮询，且不再重新授权
                grace_since = None
        if reason and reason == 'no_settled_switch_after_grace':
            sample['verdict'] = 'early_stop_no_switch'
            sample['early_stop'] = reason
            sample['grace_seconds'] = settle_grace
            break
        if reason:
            sample['verdict'] = 'early_stop_no_switch'
            sample['early_stop'] = reason
            sample['forward_switches'] = settled_forward_switches(directory, tasks)
            break
        if clock() - started >= timeout:
            sample['verdict'] = 'monitor_timeout'
            break
        if grace_since is None:
            sleep(poll)
        else:
            remaining = settle_grace - (clock() - grace_since)
            sleep(max(0.001, min(poll, remaining)) if remaining > 0 else poll)
    final = history[-1]
    final['samples'] = len(history)
    final['stopped_at_seconds'] = final['elapsed']
    return final


def read_status(directory):
    """只读查看现有账本里的验收状态（不构造 Console，不写库）。"""
    path = Path(directory) / LEDGER_FILE
    if not path.exists():
        return {'ok': False, 'error': 'ledger_not_found: %s' % path}
    connection = sqlite3.connect('file:%s?mode=ro' % path.as_posix(), uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        try:
            row = connection.execute(
                'SELECT tasks,total_calls,calls_used,deadline,active,armed_by,note,batch_id '
                'FROM acceptance_budget WHERE id=1').fetchone()
        except sqlite3.Error as error:
            return {'ok': True, 'active': False, 'note': 'no_acceptance_table',
                    'detail': str(error)}
        allow = connection.execute(
            "SELECT value FROM settings WHERE key='dispatch_allowlist'").fetchone()
        return {'ok': True, 'acceptance': dict(row) if row else None,
                'allowlist': allow[0] if allow else None}
    finally:
        connection.close()


def arm_ledger(directory, tasks, budget_calls=8, seconds=300):
    """停服务后的窄入口：只写账本行（不构造 Console、不启动后台组件）。"""
    budget = _budget(directory)
    return budget.open(tasks, budget_calls, seconds, armed_by='stopped-service')


def disarm_ledger(directory):
    return _budget(directory).close()


BASE = 'http://127.0.0.1:8766'


def _opener(base=BASE):
    """用受保护渠道：先 GET / 拿 `acma_console` cookie，再发 POST。"""
    import http.cookiejar
    import urllib.request
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    with opener.open(base + '/', timeout=10) as response:
        response.read()
    cookies = {cookie.name: cookie.value for cookie in jar}
    if 'acma_console' not in cookies:
        raise RuntimeError('没有拿到控制台 cookie；确认服务是本机控制台进程（127.0.0.1:8766）')
    opener.addheaders = [('Origin', base)]
    return opener


def _request(opener, base, path, payload=None):
    import json as _json
    import urllib.error
    import urllib.request
    data = None if payload is None else _json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(base + path, data=data,
                                     method='GET' if payload is None else 'POST',
                                     headers={'Content-Type': 'application/json'})
    try:
        with opener.open(request, timeout=60) as response:
            return _json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        detail = error.read().decode('utf-8', 'replace')
        raise RuntimeError('HTTP %d %s: %s' % (error.code, path, detail))


def live_status(base=BASE):
    return _request(_opener(base), base, '/api/acceptance')


def live_trace(base=BASE, limit=40):
    """只读：取当前批次定向的派发观测（复用 /api/acceptance 的同一认证）。"""
    payload = _request(_opener(base), base, '/api/acceptance')
    acceptance = payload.get('acceptance') or {}
    records = payload.get('dispatch_trace') or []
    batch_id = acceptance.get('batch_id')
    records = [record for record in records if record.get('batch_id') in (None, batch_id)][-limit:]
    return {'batch_id': batch_id, 'count': len(records),
            'calls_used': acceptance.get('calls_used'),
            'active': acceptance.get('active'), 'records': records}


def trace_guard(expect_batch, base=BASE, min_records=1):
    """开跑后早期判据：当前批 trace 必须非空且批次匹配；否则调用方应安全关批。"""
    payload = live_trace(base)
    ok = bool(payload.get('batch_id')) and payload.get('batch_id') == expect_batch \
        and payload.get('count', 0) >= min_records
    return {'ok': ok, 'batch_id': payload.get('batch_id'), 'expected': expect_batch,
            'count': payload.get('count'), 'calls_used': payload.get('calls_used'),
            'reason': None if ok else ('batch_mismatch' if payload.get('batch_id') != expect_batch
                                       else 'trace_empty')}


def save_trace(path, base=BASE):
    """pause 之前保存快照：先写 trace，再交由调用方 pause。"""
    payload = live_trace(base)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return payload


def live_ready(base=BASE):
    state = _request(_opener(base), base, '/api/state')
    keys = ('controller', 'worker_ready', 'worker_error', 'model_loop', 'active_task')
    return {key: state.get(key) for key in keys}


def live_arm(goals, total_calls=8, seconds=300, base=BASE, samg4_fixture=False,
             coordinate_token_injection=None):
    """受保护 arm。`samg4_fixture` 默认不出现：只有显式 opt-in 才带上这个键。"""
    payload = {'goals': list(goals), 'total_calls': total_calls, 'seconds': seconds}
    if samg4_fixture:
        payload['samg4_fixture'] = True
    if coordinate_token_injection is not None:
        payload['coordinate_token_injection'] = coordinate_token_injection
    return _request(_opener(base), base, '/api/acceptance/arm', payload)


def live_disarm(base=BASE):
    return _request(_opener(base), base, '/api/acceptance/disarm', {})


def live_resume(base=BASE):
    """验收专用 resume：只放开控制器，不走通用 /api/control/resume 的历史分支。"""
    return _request(_opener(base), base, '/api/acceptance/resume', {})


def live_pause(base=BASE):
    return _request(_opener(base), base, '/api/control/pause', {})


def main(argv):
    mode = argv[0] if argv else 'prepare'
    if mode in {'live-trace-guard', 'trace-guard'}:
        expect = argv[1] if len(argv) > 1 else None
        if not expect:
            print(json.dumps({'ok': False, 'reason': 'expect_batch_required'}, ensure_ascii=False))
            return 2
        result = trace_guard(expect)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['ok'] else 1
    if mode in {'live-trace', 'trace'}:
        path = argv[1] if len(argv) > 1 else str(ROOT / 'artifacts' / 'samg-e2e' / 'acceptance-trace.json')
        print(json.dumps(save_trace(path), ensure_ascii=False, indent=2))
        return 0
    if mode in {'live-watch', 'monitor'}:
        directory = ROOT / 'runtime' / 'console'
        status = read_status(directory)
        tasks = (status.get('acceptance') or {}).get('tasks') or []
        if isinstance(tasks, str):
            tasks = [item.strip() for item in tasks.split(',') if item.strip()]
        if len(tasks) != 2:
            print(json.dumps({'ok': False, 'reason': 'acceptance_tasks_unavailable', 'tasks': tasks},
                             ensure_ascii=False))
            return 2
        flags = {}
        for token in argv[1:]:
            if isinstance(token, str) and token.startswith('--') and '=' in token:
                key, value = token[2:].split('=', 1)
                flags[key.strip()] = value.strip()
        base_arg = next((token for token in argv[1:] if not str(token).startswith('--')), None)
        native_click = str(flags.get('native-click', '')).strip().lower() in {'1', 'true', 'yes'}
        final = monitor(directory, tasks, base=base_arg, native_click=native_click,
                    page_marker=flags.get('page-marker'),
                    b_marker=flags.get('b-marker'),
                    a_marker=flags.get('a-marker'),
                    button_name=flags.get('button-name'),
                    button_role=flags.get('button-role'))
        print(json.dumps(final, ensure_ascii=False, indent=2))
        return 0 if final['verdict'] == 'passed' else 1
    rest = argv[1:]
    options = {key for key in rest if key.startswith('--')}
    values = {}
    for key in rest:
        if key.startswith('--') and '=' in key:
            name, value = key.lstrip('-').split('=', 1)
            values[name] = value
    budget = int(values.get('budget', 8))
    seconds = int(values.get('seconds', 300))
    if mode in {'live-status', 'live-ready', 'live-arm', 'live-disarm', 'live-resume',
                'live-pause'}:
        base = values.get('base', BASE)
        try:
            if mode == 'live-status':
                result = live_status(base)
            elif mode == 'live-ready':
                result = live_ready(base)
            elif mode == 'live-arm':
                goals = [item for item in (values.get('goals') or '').split('|') if item.strip()]
                if len(goals) != 2:
                    print('需要 --goals=<目标A>|<目标B>（用竖线分隔两个目标）')
                    return 2
                # `options` 里的元素带前导 `--`（见上文 rest 的构造），比较必须带破折号；
                # 早先写成裸名 'samg4-fixture' 会恒为 False，导致 opt-in 被静默丢弃。
                result = live_arm(goals, budget, seconds, base,
                                  samg4_fixture='--samg4-fixture' in options)
            elif mode == 'live-disarm':
                result = live_disarm(base)
            elif mode == 'live-resume':
                result = live_resume(base)
            else:
                result = live_pause(base)
        except RuntimeError as error:
            print('失败：', error)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if mode == 'prepare':
        report = prepare(budget, seconds)
        print('pages        :', report['pages']['page_a'])
        print('launcher ok  :', report['launcher']['ok'], report['launcher']['problems'])
        print('admin entry  :', report['admin_entry']['user_action'])
        print('orchestrated :', report['orchestrated']['ok'])
        for name, ok in report['orchestrated']['checks']:
            print('  %-28s %s' % (name, ok))
        print('ok           :', report['ok'])
        print('report       :', report['report'])
        return 0 if report['ok'] else 1
    if mode == 'isolate':
        report = isolate(budget, seconds)
        for check in report['checks']:
            print('  %-28s %s' % (check['check'], check['ok']))
        print('budget       :', report['budget'])
        print('ok           :', report['ok'])
        return 0 if report['ok'] else 1
    if mode == 'status':
        ledger = values.get('ledger')
        if not ledger:
            print('需要 --ledger=<会话目录>')
            return 2
        print(json.dumps(read_status(ledger), ensure_ascii=False, indent=2))
        return 0
    if mode in {'arm-ledger', 'disarm-ledger'}:
        if '--confirm-stopped' not in options:
            print('窄入口只允许在服务完全停止后使用：需要 --confirm-stopped')
            return 2
        ledger = values.get('ledger')
        if not ledger:
            print('需要 --ledger=<会话目录>')
            return 2
        if mode == 'arm-ledger':
            tasks = [item for item in (values.get('tasks') or '').split(',') if item]
            if len(tasks) != 2:
                print('需要 --tasks=<目标A>,<目标B>')
                return 2
            status = arm_ledger(ledger, tasks, budget, seconds)
        else:
            status = disarm_ledger(ledger)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    print('未知模式：', mode)
    return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
