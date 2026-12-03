"""Deterministic offline projection of confirmed receipts into ``WorldState``.

This module only reads the conversation ledger and writes the caller-provided
world-state database.  It never calls a model, the controller, a VM adapter or a
guest tool, and it never writes a ledger row.  Input is limited to explicit,
field-addressable schemas:

* ``native_tool_result`` ledger events for three read-only observation tools
  (``get_screen_size``, ``get_cursor_position``, ``get_window_state``);
* terminal ``vm_operation_status`` receipts from the fixed Hyper-V adapter;
* caller-attested ``world_state_lifecycle`` events for app/window/file events.

No summary text is parsed, no Shell output is mined, and a queued/running/
timeout/unknown/refused/failed receipt is never treated as an observation or as
a completed lifecycle action.  Projection is idempotent: the ledger cursor,
per-receipt dedupe rows and the adapter's explicit retired-generation rows are
persisted in the world-state database (schema v2).
"""

from datetime import datetime, timezone
import hashlib
import json
import math

from .world_state import CAVEAT, _label, _moment, _stamp

ADAPTER_VERSION = 1
SUPPORTED_TOOLS = ('get_screen_size', 'get_cursor_position', 'get_window_state')
VM_RECEIPT_TOOL = 'vm_operation_status'
LIFECYCLE_KINDS = ('app_restart', 'window_invalidated', 'file_changed')
BAD_STATES = {'queued', 'running', 'unknown', 'refused', 'failed', 'timeout',
              'timed_out', 'cancelled', 'unverified', 'stopped'}

# The validity window is declared by the adapter, not guessed by a model.  The
# rule id and rationale are stored in the observation note so a later reader can
# explain why an item is fresh/stale without inventing a confidence score.
OBSERVATION_RULES = {
    'get_screen_size': {
        'rule_id': 'environment.screen_size.v1',
        'subject_kind': 'environment',
        'attribute': 'screen_size',
        'freshness_seconds': 3600,
        'rationale': '显示几何在分辨率或缩放变化前可复核；1小时后必须重新观察。',
    },
    'get_cursor_position': {
        'rule_id': 'environment.cursor_position.v1',
        'subject_kind': 'environment',
        'attribute': 'cursor_position',
        'freshness_seconds': 30,
        'rationale': '指针位置随时变化，只保留30秒历史窗口。',
    },
    'get_window_state': {
        'rule_id': 'window.title.v1',
        'subject_kind': 'window',
        'attribute': 'title',
        'freshness_seconds': 60,
        'rationale': '窗口标题可随内容或对话框变化，60秒后不再视为新鲜。',
    },
}

LIFECYCLE_RULES = {
    'app_restart': {
        'subject_kind': 'app',
        'reason': '应用重启回执确认；该应用/实例代次的旧观察失效，操作前必须重新观察。',
    },
    'window_invalidated': {
        'subject_kind': 'window',
        'reason': '窗口失效回执确认；该窗口句柄、token和坐标只保留历史引用。',
    },
    'file_changed': {
        'subject_kind': 'file',
        'reason': '文件变化回执确认；该文件旧内容观察失效，操作前必须重新读取。',
    },
}

# Terminal Hyper-V receipts map to a world-state event kind and the exact object
# classes they can retire.  A VM restart does not rewrite files on disk, while a
# checkpoint restore can; that difference is explicit rather than inferred.
VM_LIFECYCLE = {
    'vm_restart': {
        'event_kind': 'vm_restart',
        'subject_kinds': ('environment', 'app', 'window'),
        'expected_state': 'Running',
        'reason': 'VM重启回执确认；客户机环境、应用和窗口旧观察失效。',
    },
    'vm_restore_checkpoint': {
        'event_kind': 'vm_restart',
        'subject_kinds': ('environment', 'app', 'window', 'file'),
        'expected_state': 'Off',
        'reason': 'VM检查点恢复回执确认；客户机环境、应用、窗口和文件旧观察失效。',
    },
    'vm_resume': {
        'event_kind': 'manual',
        'subject_kinds': ('environment', 'app', 'window'),
        'expected_state': 'Running',
        'reason': 'VM从Saved恢复回执确认；旧窗口和截图引用失效，必须重新观察。',
    },
    'vm_shutdown': {
        'event_kind': 'manual',
        'subject_kinds': ('environment', 'app', 'window'),
        'expected_state': 'Off',
        'reason': 'VM关机回执确认；客户机环境、应用和窗口旧观察失效。',
    },
    'vm_start': {
        'event_kind': 'manual',
        'subject_kinds': ('environment', 'app', 'window'),
        'expected_state': 'Running',
        'reason': 'VM从Off启动回执确认；上一客户机会话的旧观察失效。',
    },
}
NOT_INVALIDATING_VM = ('vm_save', 'vm_create_checkpoint')


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _positive_int(value):
    return type(value) is int and value > 0


def _finite_number(value):
    return (type(value) in (int, float) and math.isfinite(value))


def _result(source_ref, *, action, status, reason=None, detail=None, **extra):
    value = {'source_ref': source_ref, 'action': action, 'status': status,
             'reason': reason, 'detail': detail, 'dispatched': False,
             'readonly': True, 'current_value_supported': False}
    value.update(extra)
    return value


class WorldStateProjector:
    """Project explicit receipts from one ledger into one scoped WorldState.

    ``vm_id`` is the identity that a Hyper-V receipt must carry.  It defaults to
    ``state.device``; callers that use a human-readable device label must pass
    the real VM GUID explicitly.  No identity is inferred from the host.
    """

    def __init__(self, history, state, *, vm_id=None):
        self.history = history
        self.state = state
        self.vm_id = _label(state.device if vm_id is None else vm_id, 'vm_id', 200)

    # ---- ledger access (read-only) --------------------------------------
    def _row(self, seq):
        if type(seq) is not int or seq < 1:
            return None
        with self.history.db() as db:
            row = db.execute('SELECT seq,task_id,time,kind,data FROM events WHERE seq=?',
                             (seq,)).fetchone()
        return dict(row) if row is not None else None

    def _payload(self, row):
        try:
            data = json.loads(row['data'])
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        value = dict(data)
        # The ledger row is ground truth for ledger identity; a forged payload
        # cannot move the receipt to another task.
        if value.get('task_id') not in (None, row['task_id']):
            return None
        value['task_id'] = row['task_id']
        value['event_seq'] = row['seq']
        value['ledger_time'] = row['time']
        value['kind'] = row['kind']
        return value

    def _run_order(self, task_id, run_id, seq):
        """Return (run_first_seq, latest_run_first_seq_at_seq) or (None, None)."""
        with self.history.db() as db:
            first = db.execute(
                "SELECT MIN(seq) FROM events WHERE task_id=? AND seq<=? AND "
                "CASE WHEN json_valid(data) THEN json_extract(data,'$.run_id') END=?",
                (task_id, seq, run_id)).fetchone()[0]
            latest = db.execute(
                "SELECT MAX(first_seq) FROM (SELECT MIN(seq) AS first_seq FROM events "
                "WHERE task_id=? AND seq<=? AND "
                "CASE WHEN json_valid(data) THEN json_extract(data,'$.run_id') END IS NOT NULL "
                "GROUP BY CASE WHEN json_valid(data) THEN json_extract(data,'$.run_id') END)",
                (task_id, seq)).fetchone()[0]
        return first, latest

    def _ref_identity(self, ref):
        """Read one ledger reference's task/run/step identity; None if absent."""
        if not isinstance(ref, str) or not ref.startswith('event:'):
            return None
        part = ref.partition(':')[2]
        if not part.isdigit():
            return None
        row = self._row(int(part))
        if row is None:
            return None
        payload = self._payload(row)
        if payload is None:
            return {'task_id': row['task_id'], 'run_id': None, 'step_id': None}
        return {'task_id': row['task_id'], 'run_id': payload.get('run_id'),
                'step_id': payload.get('step_id')}

    # ---- persisted receipts, retired generations and cursor --------------
    def _receipt(self, source_ref, item_key):
        with self.state.db() as db:
            return db.execute(
                'SELECT * FROM projection_receipts WHERE scope=? AND source_ref=? AND item_key=?',
                (self.state.scope, source_ref, item_key)).fetchone()

    def _save_receipt(self, source_ref, item_key, kind, outcome, reason, content_hash, target_id):
        with self.state.db() as db:
            db.execute(
                'INSERT OR REPLACE INTO projection_receipts'
                '(scope,source_ref,item_key,kind,outcome,reason,content_hash,target_id,updated) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (self.state.scope, source_ref, item_key, kind, outcome, reason,
                 content_hash, target_id, _stamp(self.state._now())))

    def _retired(self, subject_kind, app, subject, instance):
        key = '' if instance is None else instance
        with self.state.db() as db:
            return db.execute(
                'SELECT * FROM projection_retired WHERE scope=? AND subject_kind=? '
                'AND app=? AND subject=? AND instance_key=?',
                (self.state.scope, subject_kind, app, subject, key)).fetchone()

    def _app_retired(self, app, instance):
        if not app:
            return None
        key = '' if instance is None else instance
        with self.state.db() as db:
            return db.execute(
                'SELECT * FROM projection_retired WHERE scope=? AND subject_kind=? '
                'AND app=? AND instance_key=? ORDER BY retired_at DESC LIMIT 1',
                (self.state.scope, 'app', app, key)).fetchone()

    def _retire(self, subject_kind, app, subject, instance, retired_at, event_id):
        key = '' if instance is None else instance
        with self.state.db() as db:
            db.execute(
                'INSERT OR REPLACE INTO projection_retired'
                '(scope,subject_kind,app,subject,instance_key,instance,retired_at,event_id) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (self.state.scope, subject_kind, app, subject, key, instance,
                 _stamp(retired_at), event_id))

    def cursor(self):
        """Return the persisted cursor and adapter version for this scope."""
        with self.state.db() as db:
            row = db.execute('SELECT * FROM projection_state WHERE scope=?',
                             (self.state.scope,)).fetchone()
        if row is None:
            return {'cursor': 0, 'adapter_version': None, 'updated': None,
                    'scope': self.state.scope_info}
        if row['adapter_version'] > ADAPTER_VERSION:
            raise ValueError('投影游标由更新版本的适配器写入，不能降级读取')
        return {'cursor': row['cursor'], 'adapter_version': row['adapter_version'],
                'updated': row['updated'], 'scope': self.state.scope_info}

    def _set_cursor(self, cursor):
        with self.state.db() as db:
            db.execute(
                'INSERT OR REPLACE INTO projection_state(scope,cursor,adapter_version,updated) '
                'VALUES(?,?,?,?)',
                (self.state.scope, cursor, ADAPTER_VERSION, _stamp(self.state._now())))

    def _compatible(self):
        with self.state.db() as db:
            row = db.execute('SELECT adapter_version FROM projection_state WHERE scope=?',
                             (self.state.scope,)).fetchone()
        if row is not None and row['adapter_version'] > ADAPTER_VERSION:
            raise ValueError('投影游标由更新版本的适配器写入，不能降级读取')

    # ---- shared validation ----------------------------------------------
    def _identity(self, payload, expected_task_id, expected_run_id, expected_step_id):
        if expected_task_id is not None and payload.get('task_id') != expected_task_id:
            return 'task_identity_mismatch', f"回执任务 {payload.get('task_id')!r} 与期望 {expected_task_id!r} 不一致"
        if expected_run_id is not None and payload.get('run_id') != expected_run_id:
            return 'run_identity_mismatch', f"回执run {payload.get('run_id')!r} 与期望 {expected_run_id!r} 不一致"
        if expected_step_id is not None and payload.get('step_id') != expected_step_id:
            return 'step_identity_mismatch', f"回执step {payload.get('step_id')!r} 与期望 {expected_step_id!r} 不一致"
        return None, None

    def _confirmed(self, result):
        if not isinstance(result, dict):
            return 'missing_result', '回执缺少结构化 result 对象'
        if result.get('error'):
            return 'unconfirmed_receipt', '回执包含 error，不能当作成功观察或生命周期完成'
        if result.get('dispatched') is False:
            return 'unconfirmed_receipt', '回执明确未派发，不能当作成功观察或生命周期完成'
        if result.get('state') in BAD_STATES or result.get('effect') in BAD_STATES:
            return 'unconfirmed_receipt', f"回执状态 {result.get('state') or result.get('effect')} 不是成功终态"
        if result.get('status') in BAD_STATES:
            return 'unconfirmed_receipt', f"回执状态 {result.get('status')} 不是成功终态"
        verification = result.get('verification')
        if isinstance(verification, dict) and verification.get('status') in BAD_STATES:
            return 'unconfirmed_receipt', f"核验状态 {verification.get('status')} 不是成功终态"
        if result.get('fresh') is False:
            return 'stale_receipt', '回执已标记为不新鲜，不能当作新观察'
        if result.get('refused') is True or result.get('timed_out') is True:
            return 'unconfirmed_receipt', '回执为拒绝或超时，不能当作成功终态'
        return None, None

    def _known(self, reason, detail, source_ref, **extra):
        return _result(source_ref, action='skip', status='skipped', reason=reason,
                       detail=detail, **extra)

    def _reject(self, reason, detail, source_ref, **extra):
        return _result(source_ref, action='skip', status='rejected', reason=reason,
                       detail=detail, **extra)

    # ---- observations ---------------------------------------------------
    def project_event(self, event, *, expected_task_id=None,
                      expected_run_id=None, expected_step_id=None):
        """Project one ledger event or sequence number.  Never writes the ledger.

        A non-observation/non-terminal event returns a structured skip; it does
        not raise for ordinary data insufficiency.
        """
        seq = event.get('event_seq') if isinstance(event, dict) else event
        source_ref = f'event:{seq}'
        row = self._row(seq)
        if row is None:
            return self._reject('source_missing', '账本中不存在该事件序号，拒绝虚构来源',
                                source_ref, event_seq=seq)
        payload = self._payload(row)
        if payload is None:
            return self._reject('invalid_event_payload', '账本事件 data 不是有效 JSON 对象',
                                source_ref, event_seq=seq)
        identity_reason, identity_detail = self._identity(
            payload, expected_task_id, expected_run_id, expected_step_id)
        if identity_reason:
            return self._reject(identity_reason, identity_detail, source_ref,
                                event_seq=seq, receipt_identity=self._receipt_identity(payload))
        if payload.get('kind') == 'world_state_lifecycle':
            return self.project_lifecycle(payload)
        if payload.get('kind') != 'native_tool_result':
            return self._known('unsupported_event_kind',
                               '仅支持 native_tool_result 与 world_state_lifecycle 事件',
                               source_ref, event_seq=seq, kind=payload.get('kind'))
        if not payload.get('run_id'):
            return self._reject('missing_run_identity', '观察回执缺少 run_id，不能证明所属run',
                                source_ref, event_seq=seq)
        tool = payload.get('tool')
        if tool == VM_RECEIPT_TOOL:
            return self._project_vm_receipt(payload, source_ref)
        if tool not in OBSERVATION_RULES:
            return self._known('unsupported_tool',
                               f'工具 {tool!r} 不在本切片的只读观察schema内',
                               source_ref, event_seq=seq, tool=tool)
        return self._project_observation(payload, source_ref)

    def _receipt_identity(self, payload):
        return {'source_ref': f"event:{payload.get('event_seq')}",
                'task_id': payload.get('task_id'), 'run_id': payload.get('run_id'),
                'step_id': payload.get('step_id'), 'tool': payload.get('tool'),
                'observed_at': (payload.get('result') or {}).get('observed_at')
                if isinstance(payload.get('result'), dict) else None}

    def _project_observation(self, payload, source_ref):
        tool = payload['tool']
        rule = OBSERVATION_RULES[tool]
        result = payload.get('result')
        reason, detail = self._confirmed(result)
        if reason:
            return self._known(reason, detail, source_ref, event_seq=payload['event_seq'],
                               tool=tool, receipt_identity=self._receipt_identity(payload))

        observed_raw = result.get('observed_at')
        if not observed_raw:
            return self._known('missing_observed_at',
                               '观察回执缺少显式 observed_at；不从事件写入时间猜观察时间',
                               source_ref, event_seq=payload['event_seq'], tool=tool,
                               receipt_identity=self._receipt_identity(payload))
        try:
            observed = _moment(observed_raw, 'observed_at')
        except ValueError as error:
            return self._known('invalid_observed_at', str(error), source_ref,
                               event_seq=payload['event_seq'], tool=tool,
                               receipt_identity=self._receipt_identity(payload))
        if observed > self.state._now():
            return self._known('future_observation', '观察时间晚于注入时钟，不能记录未来观察',
                               source_ref, event_seq=payload['event_seq'], tool=tool,
                               receipt_identity=self._receipt_identity(payload))

        item = self._observation_item(tool, rule, result)
        if item.get('reason'):
            return self._known(item['reason'], item['detail'], source_ref,
                               event_seq=payload['event_seq'], tool=tool,
                               receipt_identity=self._receipt_identity(payload))
        item = item['item']
        content = {'rule': rule['rule_id'], 'subject_kind': item['subject_kind'],
                   'app': item['app'], 'subject': item['subject'],
                   'attribute': item['attribute'], 'value': item['value'],
                   'instance': item['instance'], 'observed_at': _stamp(observed)}
        content_hash = _digest(content)
        item_key = '|'.join((item['subject_kind'], item['app'], item['subject'], item['attribute']))
        existing = self._receipt(source_ref, item_key)
        if existing is not None:
            if existing['content_hash'] != content_hash:
                return self._reject('source_content_changed',
                                    '同一账本事件、同一对象的内容发生变化，拒绝重放',
                                    source_ref, event_seq=payload['event_seq'], tool=tool,
                                    item_key=item_key)
            return _result(source_ref, action='record', status='duplicate',
                           reason=existing['reason'], detail='该来源项已投影，未重复写入',
                           event_seq=payload['event_seq'], tool=tool,
                           item_key=item_key, rule=self._rule_view(rule),
                           observation_id=existing['target_id'])

        first, latest = self._run_order(payload['task_id'], payload['run_id'],
                                        payload['event_seq'])
        if first is None:
            return self._reject('missing_run_identity', '账本中没有该run的事件行',
                                source_ref, event_seq=payload['event_seq'], tool=tool)
        if latest is not None and first < latest:
            saved = self._known('superseded_run',
                                '该回执属于已被同一任务更新run取代的旧run；不用于恢复当前状态',
                                source_ref, event_seq=payload['event_seq'], tool=tool,
                                item_key=item_key, receipt_identity=self._receipt_identity(payload))
            self._save_receipt(source_ref, item_key, 'observation', 'skipped', 'superseded_run',
                               content_hash, None)
            return saved
        retired = self._retired(item['subject_kind'], item['app'], item['subject'],
                                item['instance'])
        if retired is None and item['subject_kind'] == 'window':
            # A window belongs to an application generation: if the app instance
            # was restarted, a window receipt from that generation cannot revive it.
            retired = self._app_retired(item['app'], item['instance'])
        if retired is not None and observed >= _moment(retired['retired_at'], 'retired_at'):
            saved = self._known('stale_generation',
                                f"该实例代次已于 {retired['retired_at']} 失效；延迟回执不能恢复旧状态",
                                source_ref, event_seq=payload['event_seq'], tool=tool,
                                item_key=item_key, receipt_identity=self._receipt_identity(payload))
            self._save_receipt(source_ref, item_key, 'observation', 'skipped', 'stale_generation',
                               content_hash, None)
            return saved

        note = f"适配规则 {rule['rule_id']}：{rule['rationale']}"[:500]
        try:
            recorded = self.state.record(
                item['subject_kind'], item['app'], item['subject'], item['attribute'],
                item['value'], source_refs=[source_ref], observed_at=observed,
                freshness_seconds=rule['freshness_seconds'], instance=item['instance'],
                note=note)
        except ValueError as error:
            outcome = 'future_observation' if '未来观察' in str(error) else 'record_rejected'
            saved = self._known(outcome, str(error), source_ref,
                                event_seq=payload['event_seq'], tool=tool,
                                item_key=item_key, receipt_identity=self._receipt_identity(payload))
            self._save_receipt(source_ref, item_key, 'observation', 'skipped', outcome,
                               content_hash, None)
            return saved
        observation = recorded['observation']
        target = observation['observation_id']
        self._save_receipt(source_ref, item_key, 'observation', 'applied', None,
                           content_hash, target)
        return _result(source_ref, action='record', status='applied', reason=None,
                       detail='已把确认成功的只读观察投影为历史观察；不是当前值',
                       event_seq=payload['event_seq'], tool=tool, item_key=item_key,
                       rule=self._rule_view(rule), observation_id=target,
                       duplicated_observation=bool(recorded.get('duplicate')),
                       observation=observation,
                       receipt_identity=self._receipt_identity(payload))

    def _observation_item(self, tool, rule, result):
        if tool == 'get_screen_size':
            width, height = result.get('width'), result.get('height')
            if not _positive_int(width) or not _positive_int(height):
                return {'reason': 'invalid_schema',
                        'detail': 'get_screen_size 需要正整数 width/height'}
            return {'item': {'subject_kind': rule['subject_kind'], 'app': 'system',
                             'subject': self.state.device, 'attribute': rule['attribute'],
                             'value': {'width': width, 'height': height}, 'instance': None}}
        if tool == 'get_cursor_position':
            x, y = result.get('x'), result.get('y')
            if not _finite_number(x) or not _finite_number(y):
                return {'reason': 'invalid_schema',
                        'detail': 'get_cursor_position 需要有限数值 x/y'}
            return {'item': {'subject_kind': rule['subject_kind'], 'app': 'system',
                             'subject': self.state.device, 'attribute': rule['attribute'],
                             'value': {'x': x, 'y': y}, 'instance': None}}
        app = result.get('app_name')
        title = result.get('window_title')
        pid, window_id = result.get('pid'), result.get('window_id')
        if not isinstance(app, str) or not app.strip():
            return {'reason': 'invalid_schema', 'detail': 'get_window_state 缺少非空 app_name'}
        if not isinstance(title, str):
            return {'reason': 'invalid_schema', 'detail': 'get_window_state 缺少字符串 window_title'}
        if not _positive_int(pid) or not _positive_int(window_id):
            return {'reason': 'invalid_schema', 'detail': 'get_window_state 需要正整数 pid/window_id'}
        return {'item': {'subject_kind': rule['subject_kind'], 'app': app.strip(),
                         'subject': f'window:{pid}:{window_id}', 'attribute': rule['attribute'],
                         'value': title, 'instance': f'pid:{pid}'}}

    @staticmethod
    def _rule_view(rule):
        return {'rule_id': rule['rule_id'], 'freshness_seconds': rule['freshness_seconds'],
                'rationale': rule['rationale'], 'source': 'adapter_declared'}

    # ---- terminal VM lifecycle receipts ---------------------------------
    def _project_vm_receipt(self, payload, source_ref):
        result = payload.get('result')
        if not isinstance(result, dict):
            return self._known('missing_result', 'VM生命周期回执缺少结构化 result',
                               source_ref, event_seq=payload['event_seq'],
                               receipt_identity=self._receipt_identity(payload))
        tool = result.get('tool')
        if tool not in VM_LIFECYCLE:
            if tool in NOT_INVALIDATING_VM:
                return self._known('not_state_invalidating',
                                   f'{tool} 不构成旧状态失效事件', source_ref,
                                   event_seq=payload['event_seq'], tool=tool)
            return self._known('unsupported_vm_tool',
                               f'VM回执工具 {tool!r} 不在支持的生命周期schema内',
                               source_ref, event_seq=payload['event_seq'], tool=tool)
        if result.get('state') != 'succeeded' or result.get('dispatched') is not True:
            return self._known('unconfirmed_receipt',
                               'VM生命周期必须是 succeeded 且 dispatched=true 的终态回执',
                               source_ref, event_seq=payload['event_seq'], tool=tool,
                               receipt_identity=self._receipt_identity(payload))
        operation = result.get('operation_id')
        if not isinstance(operation, str) or len(operation) != 32 or any(
                c not in '0123456789abcdef' for c in operation):
            return self._known('invalid_operation_id',
                               'VM回执 operation_id 必须是32位小写十六进制',
                               source_ref, event_seq=payload['event_seq'], tool=tool)
        if not isinstance(result.get('vm_id'), str) or \
                result['vm_id'].casefold() != self.vm_id.casefold():
            return self._known('device_mismatch',
                               f"VM回执 vm_id={result.get('vm_id')!r} 与投影设备 {self.vm_id!r} 不一致",
                               source_ref, event_seq=payload['event_seq'], tool=tool)
        identity = result.get('identity')
        if isinstance(identity, dict):
            for name, current in (('task_id', payload.get('task_id')),
                                  ('run_id', payload.get('run_id')),
                                  ('step_id', payload.get('step_id'))):
                if identity.get(name) is not None and identity.get(name) != current:
                    reason = {'task_id': 'task_identity_mismatch',
                              'run_id': 'run_identity_mismatch',
                              'step_id': 'step_identity_mismatch'}[name]
                    return self._reject(reason,
                                        f'VM回执 identity.{name} 与账本事件不一致',
                                        source_ref, event_seq=payload['event_seq'], tool=tool)
        after = result.get('after')
        spec = VM_LIFECYCLE[tool]
        if not isinstance(after, dict) or not after.get('state'):
            return self._known('missing_after_state',
                               'VM成功回执缺少独立 after.state，不能证明操作后状态',
                               source_ref, event_seq=payload['event_seq'], tool=tool)
        if after.get('id') is not None and (
                not isinstance(after.get('id'), str)
                or after['id'].casefold() != self.vm_id.casefold()):
            return self._known('device_mismatch',
                               'VM回执 after.id 与投影设备不一致', source_ref,
                               event_seq=payload['event_seq'], tool=tool)
        if after.get('state') != spec['expected_state']:
            return self._known('unconfirmed_receipt',
                               f"VM {tool} 回执 after.state={after.get('state')!r}，"
                               f"期望 {spec['expected_state']}",
                               source_ref, event_seq=payload['event_seq'], tool=tool)
        finished_raw = result.get('finished_at')
        if not finished_raw:
            return self._known('missing_finished_at',
                               'VM成功回执缺少 finished_at，不能确定失效边界',
                               source_ref, event_seq=payload['event_seq'], tool=tool)
        try:
            finished = _moment(finished_raw, 'finished_at')
        except ValueError as error:
            return self._known('invalid_finished_at', str(error), source_ref,
                               event_seq=payload['event_seq'], tool=tool)
        if finished > self.state._now():
            return self._known('future_observation', 'VM回执完成时间晚于注入时钟',
                               source_ref, event_seq=payload['event_seq'], tool=tool)

        items = []
        for subject_kind in spec['subject_kinds']:
            caller_id = f'vm:{operation}:{subject_kind}'
            items.append(self._apply_invalidation(
                source_ref=source_ref, source_refs=[source_ref],
                item_key=f'invalidate:{caller_id}',
                event_kind=spec['event_kind'],
                reason=f"{spec['reason']} 来源工具 {tool}，operation_id={operation}。",
                at=finished, subject_kind=subject_kind, app=None, subject=None,
                instance=None, caller_event_id=caller_id,
                identity=self._receipt_identity(payload)))
        statuses = [item['status'] for item in items]
        status = ('applied' if 'applied' in statuses else
                  'duplicate' if all(value == 'duplicate' for value in statuses) else 'skipped')
        return _result(source_ref, action='invalidate', status=status, reason=None,
                       detail='VM生命周期终态已映射为显式失效事件；没有执行VM操作',
                       event_seq=payload['event_seq'], tool=tool,
                       operation_id=operation, invalidations=items,
                       receipt_identity=self._receipt_identity(payload))

    # ---- explicit app/window/file lifecycle events ----------------------
    def project_lifecycle(self, event, *, source_refs=None,
                          expected_task_id=None, expected_run_id=None,
                          expected_step_id=None):
        """Project one caller-attested lifecycle event with explicit fields.

        The event must say ``state='succeeded'``.  Free text/summary is never
        parsed; a missing app/subject/instance/source/identity is rejected.
        """
        if not isinstance(event, dict):
            raise ValueError('lifecycle 事件必须是对象')
        seq = event.get('event_seq')
        source_ref = f'event:{seq}' if type(seq) is int and seq > 0 else None
        identity_reason, identity_detail = self._identity(
            event, expected_task_id, expected_run_id, expected_step_id)
        if identity_reason:
            return self._reject(identity_reason, identity_detail, source_ref,
                                event_seq=seq, receipt_identity=self._event_identity(event))
        kind = event.get('event_kind')
        if kind not in LIFECYCLE_KINDS:
            return self._known('unsupported_lifecycle',
                               f'生命周期类型 {kind!r} 不在 app_restart/window_invalidated/file_changed 内',
                               source_ref, event_seq=seq, event_kind=kind)
        if (event.get('state') != 'succeeded' or event.get('dispatched') is False
                or event.get('error') or event.get('timed_out') is True):
            return self._known('unconfirmed_lifecycle',
                               '生命周期事件必须是 state=succeeded 且未标记未派发/错误/超时的确认事件',
                               source_ref, event_seq=seq, event_kind=kind)
        raw_at = event.get('occurred_at') or event.get('at')
        if not raw_at:
            return self._known('missing_occurred_at',
                               '生命周期事件缺少显式 occurred_at，不能从事件时间猜',
                               source_ref, event_seq=seq, event_kind=kind)
        try:
            occurred = _moment(raw_at, 'occurred_at')
        except ValueError as error:
            return self._known('invalid_occurred_at', str(error), source_ref,
                               event_seq=seq, event_kind=kind)
        if occurred > self.state._now():
            return self._known('future_observation', '生命周期时间晚于注入时钟',
                               source_ref, event_seq=seq, event_kind=kind)
        event_id = event.get('event_id')
        try:
            event_id = _label(event_id, 'event_id', 80)
        except ValueError as error:
            return self._known('missing_event_id', str(error), source_ref,
                               event_seq=seq, event_kind=kind)
        app = event.get('app')
        subject = event.get('subject')
        instance = event.get('instance')
        for name, value in (('app', app), ('subject', subject),
                            ('instance', instance)):
            if value is not None:
                try:
                    _label(value, name, 300 if name != 'instance' else 200)
                except ValueError as error:
                    if isinstance(value, str) and not value.strip():
                        continue
                    return self._known('invalid_schema', str(error), source_ref,
                                       event_seq=seq, event_kind=kind)
        if kind == 'app_restart':
            if not app or not subject or not instance:
                return self._known('missing_lifecycle_fields',
                                   'app_restart 需要明确 app/subject/instance，避免跨代次混淆',
                                   source_ref, event_seq=seq, event_kind=kind)
        elif kind == 'window_invalidated':
            if not app or not subject:
                return self._known('missing_lifecycle_fields',
                                   'window_invalidated 需要明确 app/subject',
                                   source_ref, event_seq=seq, event_kind=kind)
        elif kind == 'file_changed':
            if not app or not subject:
                return self._known('missing_lifecycle_fields',
                                   'file_changed 需要明确 app/subject',
                                   source_ref, event_seq=seq, event_kind=kind)

        if source_refs is not None and (
                not isinstance(source_refs, (list, tuple))
                or any(not isinstance(ref, str) or not ref.strip() for ref in source_refs)):
            return self._known('invalid_source', 'source_refs 必须是非空字符串数组',
                               source_ref, event_seq=seq, event_kind=kind)
        refs = list(source_refs) if source_refs is not None else []
        if not refs:
            raw_refs = event.get('source_refs') or []
            if not isinstance(raw_refs, (list, tuple)) or any(
                    not isinstance(ref, str) or not ref.strip() for ref in raw_refs):
                return self._known('invalid_source', '事件 source_refs 必须是非空字符串数组',
                                   source_ref, event_seq=seq, event_kind=kind)
            refs = list(raw_refs)
        if source_ref:
            refs = [source_ref] + [ref for ref in refs if ref != source_ref]
        if not refs:
            return self._known('missing_source',
                               '生命周期事件必须引用真实账本来源', source_ref,
                               event_seq=seq, event_kind=kind)
        for ref in refs:
            info = self._ref_identity(ref)
            if info is None:
                if isinstance(ref, str) and ref.startswith('event:'):
                    return self._known('source_missing',
                                       f'来源不存在：{ref}', source_ref,
                                       event_seq=seq, event_kind=kind)
                continue
            if info['task_id'] != event.get('task_id') and event.get('task_id'):
                return self._reject('task_identity_mismatch',
                                    f'来源 {ref} 属于另一任务', source_ref,
                                    event_seq=seq, event_kind=kind)
            if event.get('run_id') and info['run_id'] is not None \
                    and info['run_id'] != event.get('run_id'):
                return self._reject('run_identity_mismatch',
                                    f'来源 {ref} 属于另一run', source_ref,
                                    event_seq=seq, event_kind=kind)
            if event.get('step_id') and info['step_id'] is not None \
                    and info['step_id'] != event.get('step_id'):
                return self._reject('step_identity_mismatch',
                                    f'来源 {ref} 属于另一step', source_ref,
                                    event_seq=seq, event_kind=kind)
        caller_id = f'{kind}:{event_id}'
        if len(caller_id) > 100:
            return self._known('invalid_schema', '拼接后的生命周期事件ID超过100字符',
                               source_ref, event_seq=seq, event_kind=kind)
        effective_source = source_ref or refs[0]
        item = self._apply_invalidation(
            source_ref=effective_source,
            source_refs=refs,
            item_key=f'invalidate:{caller_id}',
            event_kind=kind,
            reason=f"{LIFECYCLE_RULES[kind]['reason']} 事件 {event_id}。",
            at=occurred, subject_kind=LIFECYCLE_RULES[kind]['subject_kind'],
            app=app.strip() if app else None,
            subject=subject.strip() if subject else None,
            instance=instance.strip() if instance else None,
            caller_event_id=caller_id, identity=self._event_identity(event))
        statuses = [item['status']]
        if kind == 'app_restart' and app and instance:
            # One app restart also retires every window observation of that app
            # instance; otherwise a window title could keep looking fresh.
            windows = self._apply_invalidation(
                source_ref=effective_source,
                source_refs=refs,
                item_key=f'invalidate-windows:{caller_id}',
                event_kind=kind,
                reason=f"{LIFECYCLE_RULES[kind]['reason']} 事件 {event_id}；该应用的窗口代次同时失效。",
                at=occurred, subject_kind='window',
                app=app.strip(), subject=None,
                instance=instance.strip(),
                caller_event_id=f'{caller_id}:windows', identity=self._event_identity(event))
            item['window_invalidation'] = windows
            statuses.append(windows['status'])
            item['matched'] = item.get('matched', 0) + windows.get('matched', 0)
            item['status'] = ('applied' if 'applied' in statuses else
                              'duplicate' if all(value == 'duplicate' for value in statuses) else 'skipped')
        if instance is not None and kind in ('app_restart', 'window_invalidated'):
            # A confirmed restart retires the generation even when no observation
            # of it is currently stored: a later receipt from that generation must
            # not resurrect it.
            self._retire('app' if kind == 'app_restart' else 'window',
                         app.strip(), subject.strip(), instance.strip(), occurred, caller_id)
        item['event_kind'] = kind
        item['caller_event_id'] = event_id
        return item

    @staticmethod
    def _event_identity(event):
        return {'source_ref': (f"event:{event.get('event_seq')}"
                               if isinstance(event.get('event_seq'), int) else None),
                'task_id': event.get('task_id'), 'run_id': event.get('run_id'),
                'step_id': event.get('step_id')}

    # ---- one invalidation item ------------------------------------------
    def _apply_invalidation(self, *, source_ref, source_refs, item_key, event_kind,
                            reason, at, subject_kind, app, subject, instance,
                            caller_event_id, identity):
        refs = sorted({ref for ref in source_refs if isinstance(ref, str) and ref.strip()})
        content = {'event_kind': event_kind, 'at': _stamp(at), 'reason': reason,
                   'source_refs': refs,
                   'subject_kind': subject_kind, 'app': app, 'subject': subject,
                   'instance': instance, 'event_id': caller_event_id}
        content_hash = _digest(content)
        existing = self._receipt(source_ref, item_key)
        if existing is not None:
            if existing['content_hash'] != content_hash:
                return _result(source_ref, action='invalidate', status='rejected',
                               reason='source_content_changed',
                               detail='同一账本事件、同一失效项内容发生变化，拒绝重放',
                               item_key=item_key, event_id=existing['target_id'],
                               receipt_identity=identity)
            return _result(source_ref, action='invalidate', status='duplicate',
                           reason=None, detail='该失效项已投影，未重复写入',
                           item_key=item_key, event_id=existing['target_id'],
                           receipt_identity=identity)
        try:
            applied = self.state.invalidate(
                event_kind, reason=reason, source_refs=refs, at=at,
                subject_kind=subject_kind, app=app, subject=subject,
                instance=instance, event_id=caller_event_id)
        except ValueError as error:
            self._save_receipt(source_ref, item_key, 'invalidation', 'skipped',
                               'invalidation_rejected', content_hash, None)
            return _result(source_ref, action='invalidate', status='skipped',
                           reason='invalidation_rejected', detail=str(error),
                           item_key=item_key, event_id=caller_event_id,
                           receipt_identity=identity)
        target = applied['event']['event_id']
        self._save_receipt(source_ref, item_key, 'invalidation', 'applied', None,
                           content_hash, target)
        return _result(source_ref, action='invalidate',
                       status='duplicate' if applied.get('duplicate') else 'applied',
                       reason=None,
                       detail='已应用显式失效事件；没有执行任何VM/应用/窗口/文件操作',
                       item_key=item_key, event_id=target,
                       caller_event_id=caller_event_id, source_refs=refs,
                       matched=applied.get('matched'),
                       newly_invalidated=applied.get('newly_invalidated'),
                       retimed=applied.get('retimed'),
                       invalidation=applied.get('event'), receipt_identity=identity)

    # ---- replay ---------------------------------------------------------
    def replay(self, *, after=None, limit=200):
        """Read ledger events after a persisted cursor and project supported ones.

        Unsupported events only advance the cursor.  Supported events with
        insufficient fields produce a structured skip/reject.  The cursor moves
        only after an event has been fully processed; per-item receipts make a
        crash-then-resume idempotent.
        """
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('limit 必须是 1–500 的整数')
        if after is not None and (type(after) is not int or after < 0):
            raise ValueError('after 必须是 >=0 的整数')
        self._compatible()
        persisted = self.cursor()['cursor']
        start = persisted if after is None else after
        events = self.history.events(after=start, limit=limit)
        results = []
        # An explicit historical replay may start below the persisted cursor,
        # but it must never move the cursor backwards.
        cursor = max(start, persisted)
        for event in events:
            seq = event.get('event_seq')
            if type(seq) is not int:
                continue
            cursor = max(cursor, seq)
            kind = event.get('kind')
            try:
                if kind == 'native_tool_result':
                    tool = event.get('tool')
                    if tool in OBSERVATION_RULES or tool == VM_RECEIPT_TOOL:
                        results.append(self.project_event(seq))
                elif kind == 'world_state_lifecycle':
                    results.append(self.project_lifecycle(event))
            except (ValueError, KeyError, TypeError) as error:
                results.append(_result(f'event:{seq}', action='skip', status='rejected',
                                       reason='adapter_error',
                                       detail=f'{type(error).__name__}: {str(error)[:200]}',
                                       event_seq=seq))
        if events:
            self._set_cursor(cursor)
        counts = {'applied': 0, 'duplicate': 0, 'skipped': 0, 'rejected': 0}
        for result in results:
            counts[result['status']] = counts.get(result['status'], 0) + 1
        return {'status': 'ready' if events else 'empty',
                'adapter_version': ADAPTER_VERSION,
                'cursor_before': start, 'cursor_after': cursor,
                'scanned': len(events), 'projected': len(results),
                'applied': counts['applied'], 'duplicates': counts['duplicate'],
                'skipped': counts['skipped'] + counts['rejected'],
                'counts': counts, 'results': results,
                'has_more': len(events) == limit,
                'scope': self.state.scope_info,
                'readonly_ledger': True, 'dispatched': False,
                'current_value_supported': False, 'caveat': CAVEAT}
