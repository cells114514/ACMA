"""M3 world-state observations: scoped, time-bounded and invalidatable.

An observation records what was seen at ``observed_at``.  It is evidence of a
past observation, never the current value of the world.  ``query()`` therefore
always returns ``current_value=None`` and ``requires_reobservation=True``,
including for a ``fresh`` item: "fresh" only means the caller-declared
freshness rule still holds at ``as_of``.  It is not an execution authorization.

The module writes only its own SQLite file.  It never dispatches a desktop or
VM action, never calls a model, and never writes the conversation ledger;
source references are verified against existing ledger rows read-only.
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import threading
import uuid

SCHEMA_VERSION = 2
SUBJECT_KINDS = ('environment', 'app', 'window', 'file')
EVENT_KINDS = ('vm_restart', 'app_restart', 'window_invalidated', 'file_changed', 'manual')
STATUSES = ('fresh', 'stale', 'expired', 'invalidated', 'future', 'unknown')
MAX_TTL_SECONDS = 10 * 365 * 24 * 3600
# Ledger object -> (table, column).  A source reference must point at one of
# these; an observation cannot invent evidence that does not exist.
SOURCE_TABLES = {
    'event': ('events', 'seq'),
    'message': ('messages', 'id'),
    'artifact': ('artifacts', 'id'),
    'tool': ('tool_requests', 'call_id'),
    'task': ('tasks', 'id'),
}
CAVEAT = ('这是某次观察的历史值，不是当前事实；过期、失效或未知时不得当作现值，'
          '操作前必须重新观察。旧 token/HWND/坐标/IP 只能作为历史引用。')


def _moment(value, label='时间'):
    """Parse one timezone-aware ISO-8601 value and normalise it to UTC."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError:
            raise ValueError(f'{label} 必须是带时区的 ISO-8601 字符串')
    else:
        raise ValueError(f'{label} 必须是带时区的 ISO-8601 字符串')
    if parsed.tzinfo is None:
        raise ValueError(f'{label} 必须带时区，不能使用本地无时区时间')
    return parsed.astimezone(timezone.utc)


def _stamp(value):
    """Fixed-width UTC text so lexical order equals chronological order."""
    return value.isoformat(timespec='microseconds')


def _ttl(value):
    if value is None:
        return None
    if type(value) is not int or not 1 <= value <= MAX_TTL_SECONDS:
        raise ValueError(f'freshness_seconds 必须是 1–{MAX_TTL_SECONDS} 的整数')
    return value


def _label(value, name, limit, *, required=True):
    if value is None:
        if required:
            raise ValueError(f'{name} 必填')
        return None
    if not isinstance(value, str):
        raise ValueError(f'{name} 必须是字符串')
    value = value.strip()
    if not value:
        if required:
            raise ValueError(f'{name} 不能为空')
        return None
    if len(value) > limit:
        raise ValueError(f'{name} 不能超过 {limit} 字符')
    return value


def _encode(value):
    """Store a typed value without losing bool/int/float/text/json semantics."""
    if isinstance(value, bool):
        return 'bool', json.dumps(value)
    if isinstance(value, int):
        return 'int', json.dumps(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('浮点值必须是有限数')
        return 'float', json.dumps(value)
    if isinstance(value, str):
        if len(value) > 4000:
            raise ValueError('文本值不能超过 4000 字符')
        return 'text', value
    if value is None:
        return 'null', 'null'
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                              separators=(',', ':'), allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError('JSON 值必须是可序列化的有限 JSON')
        if len(text) > 8000:
            raise ValueError('JSON 值不能超过 8000 字符')
        return 'json', text
    raise ValueError('值只能是 bool/int/float/str/None/dict/list')


def _decode(kind, text):
    return text if kind == 'text' else json.loads(text)


class WorldState:
    """Persistent observation store for one owner/profile/device scope.

    ``device`` is required: a missing device would silently mix a VM, the host
    or another target.  ``app``, ``subject`` and ``instance`` identify the
    object inside that device and are supplied per observation.
    """

    def __init__(self, history, *, path=None, owner=None, profile=None, device, clock=None):
        if not callable(clock) and clock is not None:
            raise ValueError('clock 必须是可调用对象或 None')
        self.history = history
        self.path = Path(path or (history.directory / 'world-state.sqlite3'))
        self.owner = _label('local-owner' if owner is None else owner, 'owner', 100)
        self.profile = _label('default' if profile is None else profile, 'profile', 100)
        self.device = _label(device, 'device/VM', 200)
        self.scope = json.dumps([self.owner, self.profile, self.device], ensure_ascii=False)
        self.clock = clock
        self.lock = threading.RLock()
        self._ready = False

    # ---- storage --------------------------------------------------------
    @property
    def scope_info(self):
        return {'owner': self.owner, 'profile': self.profile, 'device': self.device}

    def _now(self):
        value = self.clock() if self.clock is not None else datetime.now(timezone.utc)
        return _moment(value, '注入时钟')

    def _ensure(self):
        if self._ready:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError(f'世界状态库 schema 版本 {version} 不受支持')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS observations(
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, subject_kind TEXT NOT NULL,
                    app TEXT NOT NULL, subject TEXT NOT NULL, attribute TEXT NOT NULL,
                    value TEXT NOT NULL, value_kind TEXT NOT NULL, instance TEXT,
                    source_refs TEXT NOT NULL, observed_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
                    valid_until TEXT, freshness_seconds INTEGER, version INTEGER NOT NULL,
                    content_hash TEXT NOT NULL, note TEXT,
                    invalidated_at TEXT, invalidation_event TEXT, invalidation_reason TEXT,
                    invalidated_by TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS observation_slot
                    ON observations(scope,subject_kind,app,subject,attribute,observed_at);
                CREATE INDEX IF NOT EXISTS observation_group
                    ON observations(scope,subject_kind,app,subject,attribute,observed_at);
                CREATE INDEX IF NOT EXISTS observation_time
                    ON observations(scope,observed_at);
                CREATE TABLE IF NOT EXISTS invalidations(
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, event_id TEXT,
                    dedupe_key TEXT NOT NULL, event_kind TEXT NOT NULL,
                    subject_kind TEXT, app TEXT, subject TEXT, instance TEXT,
                    at TEXT NOT NULL, reason TEXT NOT NULL, source_refs TEXT NOT NULL,
                    content_hash TEXT NOT NULL, matched INTEGER NOT NULL,
                    newly_invalidated INTEGER NOT NULL, retimed INTEGER NOT NULL,
                    created TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS invalidation_key
                    ON invalidations(scope,dedupe_key);
                CREATE INDEX IF NOT EXISTS invalidation_time
                    ON invalidations(scope,at);
                CREATE TABLE IF NOT EXISTS projection_state(
                    scope TEXT PRIMARY KEY, cursor INTEGER NOT NULL DEFAULT 0,
                    adapter_version INTEGER NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS projection_receipts(
                    scope TEXT NOT NULL, source_ref TEXT NOT NULL, item_key TEXT NOT NULL,
                    kind TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT,
                    content_hash TEXT NOT NULL, target_id TEXT, updated TEXT NOT NULL,
                    PRIMARY KEY(scope,source_ref,item_key));
                CREATE INDEX IF NOT EXISTS projection_receipt_time
                    ON projection_receipts(scope,updated);
                CREATE TABLE IF NOT EXISTS projection_retired(
                    scope TEXT NOT NULL, subject_kind TEXT NOT NULL, app TEXT NOT NULL,
                    subject TEXT NOT NULL, instance_key TEXT NOT NULL, instance TEXT,
                    retired_at TEXT NOT NULL, event_id TEXT NOT NULL,
                    PRIMARY KEY(scope,subject_kind,app,subject,instance_key));
            ''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(invalidations)')}
            if 'retimed' not in columns:
                db.execute('ALTER TABLE invalidations ADD COLUMN retimed INTEGER NOT NULL DEFAULT 0')
            db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
            db.commit()
        finally:
            db.close()
        self._ready = True

    @contextmanager
    def db(self):
        with self.lock:
            self._ensure()
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    yield db
            finally:
                db.close()

    # ---- source references ---------------------------------------------
    def _check_sources(self, source_refs):
        """Require real ledger references; never accept an invented source."""
        if not isinstance(source_refs, (list, tuple)) or not 1 <= len(source_refs) <= 20:
            raise ValueError('每条观察必须引用 1–20 个账本来源')
        checked = set()
        with self.history.db() as db:
            for raw in source_refs:
                if not isinstance(raw, str) or not raw.strip():
                    raise ValueError('来源引用必须是非空账本 ID')
                ref = raw.strip()
                if len(ref) > 200:
                    raise ValueError('来源引用不能超过 200 字符')
                prefix, separator, rest = ref.partition(':')
                if not separator or prefix not in SOURCE_TABLES or not rest:
                    raise ValueError('来源引用必须使用账本 ID（event:/message:/artifact:/tool:/task:）')
                table, column = SOURCE_TABLES[prefix]
                if prefix == 'event':
                    if not rest.isdigit() or int(rest) < 1:
                        raise ValueError('event 来源必须是事件序号')
                    argument = int(rest)
                else:
                    argument = rest
                found = db.execute(f'SELECT 1 FROM {table} WHERE {column}=?', (argument,)).fetchone()
                if not found:
                    raise ValueError(f'来源引用不存在于账本：{ref}')
                checked.add(f'event:{argument}' if prefix == 'event' else ref)
        return sorted(checked)

    # ---- observation writes --------------------------------------------
    def record(self, subject_kind, app, subject, attribute, value, *, source_refs,
               observed_at=None, valid_until=None, freshness_seconds=None,
               instance=None, note=None):
        """Store one observation.  Caller must declare a validity rule.

        Duplicate (same object/attribute/time and same content) merges source
        references and returns ``duplicate=True``.  An out-of-order observation
        is kept for history but never replaces a newer one in ``query()``.
        """
        if subject_kind not in SUBJECT_KINDS:
            raise ValueError('subject_kind 只能是 environment/app/window/file')
        app = _label(app, 'app', 300)
        subject = _label(subject, 'subject', 300)
        attribute = _label(attribute, 'attribute', 100)
        instance = _label(instance, 'instance', 200, required=False)
        note = _label(note, 'note', 500, required=False)
        value_kind, encoded = _encode(value)
        sources = self._check_sources(source_refs)
        now = self._now()
        observed = now if observed_at is None else _moment(observed_at, 'observed_at')
        if observed > now:
            raise ValueError('观察时间不能晚于当前注入时钟；不能记录未来观察')
        ttl = _ttl(freshness_seconds)
        until = _moment(valid_until, 'valid_until') if valid_until is not None else None
        if until is not None and until <= observed:
            raise ValueError('valid_until 必须晚于 observed_at')
        if ttl is None and until is None:
            raise ValueError('必须声明 freshness_seconds 或 valid_until，不能默认永不过期')

        identity = {
            'scope': self.scope, 'subject_kind': subject_kind, 'app': app, 'subject': subject,
            'attribute': attribute, 'value': encoded, 'value_kind': value_kind,
            'instance': instance, 'valid_until': _stamp(until) if until else None,
            'freshness_seconds': ttl,
        }
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        group = [self.scope, subject_kind, app, subject, attribute]
        with self.db() as db:
            existing = db.execute('SELECT * FROM observations WHERE scope=? AND subject_kind=? '
                                  'AND app=? AND subject=? AND attribute=? AND observed_at=?',
                                  (*group, _stamp(observed))).fetchone()
            if existing is not None:
                if existing['content_hash'] != digest:
                    raise ValueError('同一对象、属性、观察时间已有不同值；不能猜测哪次观察为准')
                merged = sorted(set(json.loads(existing['source_refs'])) | set(sources))
                db.execute('UPDATE observations SET source_refs=? WHERE id=?',
                           (json.dumps(merged, ensure_ascii=False), existing['id']))
                row = db.execute('SELECT * FROM observations WHERE id=?', (existing['id'],)).fetchone()
                latest = self._latest_observed_at(db, group)
                out_of_order = latest is not None and existing['observed_at'] < latest
                return {'inserted': False, 'duplicate': True, 'out_of_order': out_of_order,
                        'superseded_latest': out_of_order, 'latest_observed_at': latest,
                        'observation': self._view(row, now, is_latest=(row['observed_at'] == latest))}

            latest = self._latest_observed_at(db, group)
            out_of_order = latest is not None and _stamp(observed) < latest
            version = db.execute('SELECT COALESCE(MAX(version),0) FROM observations '
                                 'WHERE scope=? AND subject_kind=? AND app=? AND subject=? AND attribute=?',
                                 group).fetchone()[0] + 1
            identifier = 'obs-' + uuid.uuid4().hex[:20]
            # A late observation can still be older than an event that was
            # already recorded.  Apply the earliest matching event now, so an
            # out-of-order insert cannot bypass an explicit VM/app/window/file
            # invalidation.
            event = self._first_invalidation(db, subject_kind, app, subject, instance, _stamp(observed))
            invalidated = ((_stamp(_moment(event['at'], 'at')), event['event_kind'],
                            event['reason'], event['id']) if event else (None, None, None, None))
            db.execute('INSERT INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (identifier, self.scope, subject_kind, app, subject, attribute, encoded,
                        value_kind, instance, json.dumps(sources, ensure_ascii=False),
                        _stamp(observed), _stamp(now), _stamp(until) if until else None, ttl, version,
                        digest, note, *invalidated))
            row = db.execute('SELECT * FROM observations WHERE id=?', (identifier,)).fetchone()
            latest = self._latest_observed_at(db, group)
            return {'inserted': True, 'duplicate': False, 'out_of_order': out_of_order,
                    'superseded_latest': out_of_order, 'latest_observed_at': latest,
                    'observation': self._view(row, now, is_latest=(row['observed_at'] == latest))}

    def _first_invalidation(self, db, subject_kind, app, subject, instance, observed_at):
        return db.execute('SELECT * FROM invalidations WHERE scope=? AND at>=? '
                          'AND (subject_kind IS NULL OR subject_kind=?) '
                          'AND (app IS NULL OR app=?) AND (subject IS NULL OR subject=?) '
                          'AND (instance IS NULL OR instance=?) ORDER BY at ASC,created ASC LIMIT 1',
                          (self.scope, observed_at, subject_kind, app, subject, instance)).fetchone()

    @staticmethod
    def _latest_observed_at(db, group):
        row = db.execute('SELECT observed_at FROM observations WHERE scope=? AND subject_kind=? '
                         'AND app=? AND subject=? AND attribute=? ORDER BY observed_at DESC LIMIT 1',
                         group).fetchone()
        return row['observed_at'] if row else None

    # ---- deterministic invalidation ------------------------------------
    def invalidate(self, event_kind, *, reason, source_refs, at=None,
                   subject_kind=None, app=None, subject=None, instance=None, event_id=None):
        """Apply one explicit environment event to observations at/before ``at``.

        This is the only invalidation path.  Nothing here powers a VM on/off,
        restarts an app, closes a window or touches a file; the caller supplies
        the event as deterministic input.  Observations newer than the event
        stay fresh, and a replay with the same ``event_id`` (or identical
        content) is idempotent.
        """
        if event_kind not in EVENT_KINDS:
            raise ValueError('event_kind 只能是 ' + '/'.join(EVENT_KINDS))
        reason = _label(reason, 'reason', 500)
        if len(reason) < 5:
            raise ValueError('失效需说明原因（至少 5 字符）')
        if subject_kind is not None and subject_kind not in SUBJECT_KINDS:
            raise ValueError('subject_kind 只能是 environment/app/window/file')
        app = _label(app, 'app', 300, required=False)
        subject = _label(subject, 'subject', 300, required=False)
        instance = _label(instance, 'instance', 200, required=False)
        event_id = _label(event_id, 'event_id', 100, required=False)
        sources = self._check_sources(source_refs)
        now = self._now()
        at_time = now if at is None else _moment(at, 'at')
        if at_time > now:
            raise ValueError('失效事件时间不能晚于当前注入时钟')

        filters = {'subject_kind': subject_kind, 'app': app, 'subject': subject, 'instance': instance}
        identity = {'event_kind': event_kind, 'event_id': event_id, 'at': _stamp(at_time),
                    'reason': reason, **filters}
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        dedupe_key = ('event:' + event_id) if event_id else ('auto:' + digest)
        with self.db() as db:
            existing = db.execute('SELECT * FROM invalidations WHERE scope=? AND dedupe_key=?',
                                  (self.scope, dedupe_key)).fetchone()
            if existing is not None:
                if existing['content_hash'] != digest:
                    raise ValueError('同一 event_id 对应不同事件内容')
                merged = sorted(set(json.loads(existing['source_refs'])) | set(sources))
                db.execute('UPDATE invalidations SET source_refs=? WHERE id=?',
                           (json.dumps(merged, ensure_ascii=False), existing['id']))
                event = db.execute('SELECT * FROM invalidations WHERE id=?', (existing['id'],)).fetchone()
                return {'duplicate': True, 'event': self._event_view(event),
                        'matched': event['matched'], 'newly_invalidated': 0,
                        'already_invalidated': event['matched'], 'retimed': [], 'invalidated': []}

            clauses = ['scope=?', 'observed_at<=?']
            arguments = [self.scope, _stamp(at_time)]
            for name, value in filters.items():
                if value is not None:
                    clauses.append(name + '=?')
                    arguments.append(value)
            rows = db.execute('SELECT id,invalidated_at FROM observations WHERE ' + ' AND '.join(clauses),
                              arguments).fetchall()
            identifier = 'inv-' + uuid.uuid4().hex[:20]
            newly = []
            retimed = []
            at_stamp = _stamp(at_time)
            for row in rows:
                if row['invalidated_at'] is None:
                    db.execute('UPDATE observations SET invalidated_at=?,invalidation_event=?,'
                               'invalidation_reason=?,invalidated_by=? WHERE id=?',
                               (at_stamp, event_kind, reason, identifier, row['id']))
                    newly.append(row['id'])
                elif row['invalidated_at'] > at_stamp:
                    # An earlier event that arrives later still determines the
                    # as_of boundary; the later-first event must not mask it.
                    db.execute('UPDATE observations SET invalidated_at=?,invalidation_event=?,'
                               'invalidation_reason=?,invalidated_by=? WHERE id=?',
                               (at_stamp, event_kind, reason, identifier, row['id']))
                    retimed.append(row['id'])
            matched = len(rows)
            db.execute('INSERT INTO invalidations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (identifier, self.scope, event_id, dedupe_key, event_kind, subject_kind,
                        app, subject, instance, at_stamp, reason,
                        json.dumps(sources, ensure_ascii=False), digest,
                        matched, len(newly), len(retimed), _stamp(now)))
            event = db.execute('SELECT * FROM invalidations WHERE id=?', (identifier,)).fetchone()
            return {'duplicate': False, 'event': self._event_view(event), 'matched': matched,
                    'newly_invalidated': len(newly), 'already_invalidated': matched - len(newly),
                    'retimed': retimed, 'invalidated': newly}

    # ---- read paths -----------------------------------------------------
    def query(self, subject_kind=None, *, app=None, subject=None, attribute=None,
              instance=None, as_of=None, include_history=False, limit=50):
        """Read observations as of an injected time.  Never returns a current value.

        Without ``include_history`` only the latest observation at or before
        ``as_of`` is returned for each (app, subject, attribute).  Older rows
        are never substituted when the latest one is stale or invalidated.
        """
        if subject_kind is not None and subject_kind not in SUBJECT_KINDS:
            raise ValueError('subject_kind 只能是 environment/app/window/file')
        app = _label(app, 'app', 300, required=False)
        subject = _label(subject, 'subject', 300, required=False)
        attribute = _label(attribute, 'attribute', 100, required=False)
        instance = _label(instance, 'instance', 200, required=False)
        if type(include_history) is not bool:
            raise ValueError('include_history 必须是布尔值')
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('limit 必须是 1–200 的整数')
        at = self._now() if as_of is None else _moment(as_of, 'as_of')
        at_stamp = _stamp(at)

        filters = {'subject_kind': subject_kind, 'app': app, 'subject': subject,
                   'attribute': attribute, 'instance': instance}
        clauses = ['o.scope=?', 'o.observed_at<=?']
        arguments = [self.scope, at_stamp]
        for name, value in filters.items():
            if value is not None:
                clauses.append('o.' + name + '=?')
                arguments.append(value)
        if not include_history:
            latest_filter = ('SELECT MAX(o2.observed_at) FROM observations o2 '
                             'WHERE o2.scope=o.scope AND o2.subject_kind=o.subject_kind '
                             'AND o2.app=o.app AND o2.subject=o.subject AND o2.attribute=o.attribute '
                             'AND o2.observed_at<=?')
            latest_arguments = [at_stamp]
            if instance is not None:
                latest_filter += ' AND o2.instance=?'
                latest_arguments.append(instance)
            clauses.append('o.observed_at=(' + latest_filter + ')')
            arguments.extend(latest_arguments)
        sql = ('SELECT o.* FROM observations o WHERE ' + ' AND '.join(clauses) +
               ' ORDER BY o.observed_at DESC,o.id DESC LIMIT ?')
        with self.db() as db:
            rows = db.execute(sql, (*arguments, limit + 1)).fetchall()
            truncated = len(rows) > limit
            rows = rows[:limit]
            future = None
            if not rows and subject is not None and attribute is not None:
                future_clauses = ['scope=?', 'observed_at>?']
                future_arguments = [self.scope, at_stamp]
                for name, value in filters.items():
                    if value is not None:
                        future_clauses.append(name + '=?')
                        future_arguments.append(value)
                found = db.execute('SELECT observed_at FROM observations WHERE ' +
                                   ' AND '.join(future_clauses) +
                                   ' ORDER BY observed_at ASC LIMIT 1', future_arguments).fetchone()
                future = found['observed_at'] if found else None
        items = []
        seen = set()
        for row in rows:
            key = (row['subject_kind'], row['app'], row['subject'], row['attribute'])
            items.append(self._view(row, at, is_latest=(key not in seen)))
            seen.add(key)
        if not items and subject is not None and attribute is not None:
            items = [self._missing_view(filters, future)]
        return {'status': 'ready' if rows else ('unknown' if items else 'empty'),
                'items': items, 'as_of': at_stamp, 'scope': self.scope_info,
                'include_history': include_history, 'limit': limit,
                'truncated_by_limit': truncated, 'readonly': True, 'memory_only': True,
                'current_value_supported': False, 'caveat': CAVEAT}

    def observation(self, observation_id):
        """Read one observation in full, including its historical value."""
        _label(observation_id, 'observation_id', 100)
        now = self._now()
        with self.db() as db:
            row = db.execute('SELECT * FROM observations WHERE scope=? AND id=?',
                             (self.scope, observation_id)).fetchone()
            if row is None:
                raise KeyError(observation_id)
            latest = db.execute('SELECT MAX(observed_at) FROM observations WHERE scope=? AND '
                                'subject_kind=? AND app=? AND subject=? AND attribute=? AND observed_at<=?',
                                (self.scope, row['subject_kind'], row['app'], row['subject'],
                                 row['attribute'], _stamp(now))).fetchone()[0]
        return self._view(row, now, is_latest=(row['observed_at'] == latest))

    def events(self, event_kind=None, *, as_of=None, limit=50):
        """Read invalidation events in this scope for audit."""
        if event_kind is not None and event_kind not in EVENT_KINDS:
            raise ValueError('event_kind 只能是 ' + '/'.join(EVENT_KINDS))
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('limit 必须是 1–200 的整数')
        at = self._now() if as_of is None else _moment(as_of, 'as_of')
        clauses = ['scope=?', 'at<=?']
        arguments = [self.scope, _stamp(at)]
        if event_kind is not None:
            clauses.append('event_kind=?')
            arguments.append(event_kind)
        with self.db() as db:
            rows = db.execute('SELECT * FROM invalidations WHERE ' + ' AND '.join(clauses) +
                              ' ORDER BY at DESC,id DESC LIMIT ?', (*arguments, limit + 1)).fetchall()
            truncated = len(rows) > limit
            rows = rows[:limit]
        return {'status': 'ready' if rows else 'empty', 'events': [self._event_view(row) for row in rows],
                'as_of': _stamp(at), 'scope': self.scope_info, 'limit': limit,
                'truncated_by_limit': truncated, 'readonly': True}

    # ---- views ----------------------------------------------------------
    def _view(self, row, at, *, is_latest):
        observed = _moment(row['observed_at'], 'observed_at')
        until = _moment(row['valid_until'], 'valid_until') if row['valid_until'] else None
        ttl_expiry = (observed + timedelta(seconds=row['freshness_seconds'])
                      if row['freshness_seconds'] is not None else None)
        expiry = min([value for value in (until, ttl_expiry) if value is not None], default=None)
        item = {'observation_id': row['id'], 'scope': self.scope_info,
                'subject_kind': row['subject_kind'], 'app': row['app'], 'subject': row['subject'],
                'attribute': row['attribute'], 'instance': row['instance'],
                'version': row['version'], 'source_refs': json.loads(row['source_refs']),
                'observed_at': row['observed_at'], 'recorded_at': row['recorded_at'],
                'valid_until': row['valid_until'], 'freshness_seconds': row['freshness_seconds'],
                'expires_at': _stamp(expiry) if expiry else None, 'age_seconds': None,
                'note': row['note'], 'is_latest_at_as_of': is_latest,
                'last_observation_only': True, 'historical_value_only': True,
                'execution_reference': False, 'requires_reobservation': True,
                'usable_for_operation': False, 'current_value': None,
                'value_kind': None, 'observed_value': None, 'value': None,
                'invalidated_at': None, 'invalidation_event': None, 'invalidation_reason': None,
                'status': None, 'status_reason': None, 'fresh': False, 'caveat': CAVEAT}
        if observed > at:
            # Do not leak a future observation's value into an earlier as_of view.
            item.update(status='future', status_reason='observation_after_as_of',
                        future_observation_at=row['observed_at'], expires_at=None,
                        source_refs=[], is_latest_at_as_of=False)
            return item
        item['value_kind'] = row['value_kind']
        item['observed_value'] = _decode(row['value_kind'], row['value'])
        item['value'] = item['observed_value']
        item['age_seconds'] = round((at - observed).total_seconds(), 3)
        invalidated = (_moment(row['invalidated_at'], 'invalidated_at')
                       if row['invalidated_at'] else None)
        if invalidated is not None and invalidated <= at:
            item.update(status='invalidated', status_reason='invalidated_by_' + row['invalidation_event'],
                        invalidated_at=row['invalidated_at'],
                        invalidation_event=row['invalidation_event'],
                        invalidation_reason=row['invalidation_reason'])
        elif expiry is not None and at >= expiry:
            # The boundary itself is no longer fresh: valid while as_of < expires_at.
            if until is not None and (ttl_expiry is None or until <= ttl_expiry):
                item.update(status='expired', status_reason='valid_until_passed')
            else:
                item.update(status='stale', status_reason='ttl_exceeded')
        else:
            item.update(status='fresh', status_reason='within_freshness_window')
        item['fresh'] = item['status'] == 'fresh'
        return item

    def _missing_view(self, filters, future):
        return {'observation_id': None, 'scope': self.scope_info,
                'subject_kind': filters['subject_kind'], 'app': filters['app'],
                'subject': filters['subject'], 'attribute': filters['attribute'],
                'instance': filters['instance'], 'version': None, 'source_refs': [],
                'observed_at': None, 'recorded_at': None, 'valid_until': None,
                'freshness_seconds': None, 'expires_at': None, 'age_seconds': None,
                'note': None, 'is_latest_at_as_of': False, 'last_observation_only': True,
                'historical_value_only': True, 'execution_reference': False,
                'requires_reobservation': True, 'usable_for_operation': False,
                'current_value': None, 'value_kind': None, 'observed_value': None, 'value': None,
                'invalidated_at': None, 'invalidation_event': None, 'invalidation_reason': None,
                'status': 'future' if future else 'unknown',
                'status_reason': 'observation_after_as_of' if future else 'no_observation',
                'future_observation_at': future, 'fresh': False, 'caveat': CAVEAT}

    def _event_view(self, row):
        return {'event_id': row['id'], 'caller_event_id': row['event_id'],
                'event_kind': row['event_kind'], 'scope': self.scope_info,
                'subject_kind': row['subject_kind'], 'app': row['app'], 'subject': row['subject'],
                'instance': row['instance'], 'at': row['at'], 'reason': row['reason'],
                'source_refs': json.loads(row['source_refs']), 'matched': row['matched'],
                'newly_invalidated': row['newly_invalidated'], 'retimed': row['retimed'],
                'recorded_at': row['created'], 'readonly': True}
