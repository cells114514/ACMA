"""M2 semantic memory: entities, assertions, evidence, aliases, corrections.

Design rules enforced here:
- identity is (scope, type): equal names never merge across types or scopes;
- every assertion keeps its evidence references and is never deleted;
- user correction vs observable change are different transitions;
- an inference stays pending until a person confirms it;
- read/write only; this module never dispatches a desktop or VM action.
"""
import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

EVIDENCE_TYPES={'explicit','observation','third_party','inference'}
STATES={'valid','pending','conflict','expired','invalidated'}
ENTITY_TYPES={'person','organization','device','project','place','other'}


def now():
    return datetime.now(timezone.utc).isoformat()


def stamp(value):
    if value is None:
        return now()
    return moment(value)


def moment(value):
    """Parse one timestamp with an explicit offset and normalise to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError('时间必须是带时区的 ISO-8601 字符串')
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('时间格式非法：' + value[:40])
    if parsed.tzinfo is None:
        raise ValueError('时间必须带时区')
    return parsed.astimezone(timezone.utc)


class SemanticMemory:
    def __init__(self, history, *, path=None, owner=None, profile=None, source_verifier=None,
                 suppression_hook=None):
        self.history = history
        self.source_verifier = source_verifier
        self.suppression_hook = suppression_hook
        self.path = path or (history.directory / 'semantic.sqlite3')
        self.scope = json.dumps([owner or 'local-owner', profile or 'default'])
        self.lock = threading.RLock()
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS entities(id TEXT PRIMARY KEY,scope TEXT,type TEXT,name TEXT,status TEXT,created TEXT,merged_into TEXT);
                CREATE TABLE IF NOT EXISTS aliases(scope TEXT,entity_id TEXT,text TEXT,origin TEXT,created TEXT,PRIMARY KEY(scope,entity_id,text));
                CREATE TABLE IF NOT EXISTS assertions(id TEXT PRIMARY KEY,scope TEXT,subject TEXT,predicate TEXT,object_kind TEXT,object_value TEXT,
                    evidence_type TEXT,status TEXT,recorded_at TEXT,valid_from TEXT,valid_to TEXT,source_refs TEXT,content_hash TEXT,
                    supersedes TEXT,reason TEXT,updated_at TEXT);
                CREATE TABLE IF NOT EXISTS conflicts(id TEXT PRIMARY KEY,scope TEXT,subject TEXT,predicate TEXT,left_id TEXT,right_id TEXT,reason TEXT,created TEXT);
                CREATE INDEX IF NOT EXISTS assertion_subject ON assertions(scope,subject,predicate,status);''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(assertions)')}
            if 'source_types' not in columns:
                db.execute("ALTER TABLE assertions ADD COLUMN source_types TEXT NOT NULL DEFAULT '[]'")
            if 'sources_verified' not in columns:
                db.execute('ALTER TABLE assertions ADD COLUMN sources_verified INTEGER NOT NULL DEFAULT 0')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:yield db
        finally:db.close()

    # ---- entities -------------------------------------------------------
    def create_entity(self, entity_type, name, *, aliases=None, entity_id=None):
        if entity_type not in ENTITY_TYPES:raise ValueError('未知实体类型')
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200:raise ValueError('实体名称应为1–200字符')
        identifier = entity_id or 'ent-' + uuid.uuid4().hex[:20]
        with self.lock, self.db() as db:
            db.execute('INSERT INTO entities VALUES(?,?,?,?,?,?,?)', (identifier, self.scope, entity_type, name.strip(), 'active', now(), None))
            for text in [name, *(aliases or [])]:
                if isinstance(text, str) and text.strip():
                    db.execute('INSERT OR IGNORE INTO aliases VALUES(?,?,?,?,?)', (self.scope, identifier, text.strip(), 'user' if text == name else 'alias', now()))
        return self.entity(identifier)

    def entity(self, identifier):
        with self.db() as db:
            row = db.execute('SELECT * FROM entities WHERE scope=? AND id=?', (self.scope, identifier)).fetchone()
            if not row:raise KeyError(identifier)
            aliases = [r['text'] for r in db.execute('SELECT text FROM aliases WHERE scope=? AND entity_id=? ORDER BY text', (self.scope, identifier))]
        return {**dict(row), 'aliases': aliases, 'scope': json.loads(self.scope)}

    def find(self, name, entity_type=None):
        """Exact alias lookup inside one type; never fuzzy, never cross-type."""
        if not isinstance(name, str) or not name.strip():raise ValueError('名称不能为空')
        query = ['a.scope=?', 'a.text=?']
        args = [self.scope, name.strip()]
        if entity_type is not None:
            if entity_type not in ENTITY_TYPES:raise ValueError('未知实体类型')
            query.append('e.type=?')
            args.append(entity_type)
        with self.db() as db:
            rows = db.execute('SELECT e.* FROM entities e JOIN aliases a ON a.scope=e.scope AND a.entity_id=e.id WHERE ' + ' AND '.join(query) + ' AND e.merged_into IS NULL', args).fetchall()
        return [self.entity(row['id']) for row in rows]

    def merge(self, source_id, target_id, *, reason):
        """Explicit merge only; the source row is kept for audit."""
        if not isinstance(reason, str) or len(reason.strip()) < 5:raise ValueError('合并需说明原因')
        with self.lock, self.db() as db:
            source = db.execute('SELECT * FROM entities WHERE scope=? AND id=?', (self.scope, source_id)).fetchone()
            target = db.execute('SELECT * FROM entities WHERE scope=? AND id=?', (self.scope, target_id)).fetchone()
            if not source or not target:raise KeyError('entity')
            if source['type'] != target['type']:raise ValueError('不同实体类型不能合并')
            for row in db.execute('SELECT text FROM aliases WHERE scope=? AND entity_id=?', (self.scope, source_id)):
                db.execute('INSERT OR IGNORE INTO aliases VALUES(?,?,?,?,?)', (self.scope, target_id, row['text'], 'merge', now()))
            db.execute("UPDATE entities SET status='merged',merged_into=? WHERE scope=? AND id=?", (target_id, self.scope, source_id))
            db.execute('INSERT INTO assertions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('ent-merge-' + uuid.uuid4().hex[:12], self.scope, source_id, 'merged_into', 'entity', target_id,
                        'explicit', 'valid', now(), now(), None, json.dumps([]), 'merge', None, reason.strip(), now(),
                        json.dumps(['internal']), 0))
        return self.entity(target_id)

    # ---- assertions -----------------------------------------------------
    def _assertion(self, identifier):
        with self.db() as db:
            row = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?', (self.scope, identifier)).fetchone()
        if not row:raise KeyError(identifier)
        value = dict(row)
        value['source_refs'] = json.loads(value['source_refs'])
        value['source_types'] = json.loads(value.get('source_types') or '[]')
        value['sources_verified'] = bool(value.get('sources_verified'))
        return value

    LEDGER_SOURCES = {'task': ('tasks', 'id'), 'message': ('messages', 'id'), 'event': ('events', 'seq'),
                      'artifact': ('artifacts', 'id'), 'tool': ('tool_requests', 'call_id')}

    @staticmethod
    def suppression_key(subject, predicate, value):
        return 'semantic:%s|%s|%s' % (subject, predicate, value)

    def _check_suppressed(self, subject, predicate, value):
        hook = self.suppression_hook
        if not callable(hook):
            return
        if hook(self.suppression_key(subject, predicate, value)):
            raise ValueError('该内容已被用户遗忘，写入被抑制；如确需恢复，请由用户重新确认来源')

    def _verified_sources(self, refs):
        """Every reference must resolve to a real ledger row (or indexed source).

        A reference that cannot be verified never becomes a confirmed fact: the
        caller gets an error instead of a silently plausible-looking string.
        """
        if callable(self.source_verifier):
            value = self.source_verifier(list(refs))
            if isinstance(value, tuple) and len(value) == 2:
                return [str(item) for item in value[0]], [str(item) for item in value[1]]
            return [str(item) for item in value], ['injected']
        parsed = []
        with self.history.db() as db:
            for raw in refs:
                prefix, _, rest = raw.partition(':')
                rest = rest.strip()
                if not prefix or not rest:
                    raise ValueError('来源引用必须使用 前缀:标识（task:/message:/event:/artifact:/tool:/source:）')
                if prefix in self.LEDGER_SOURCES:
                    table, column = self.LEDGER_SOURCES[prefix]
                    argument = int(rest) if prefix == 'event' and rest.isdigit() else rest
                    if prefix == 'event' and not rest.isdigit():
                        raise ValueError('event 引用必须是数字序号')
                    if db.execute(f'SELECT 1 FROM {table} WHERE {column}=?', (argument,)).fetchone() is None:
                        raise ValueError('来源引用不存在于账本：' + raw)
                elif prefix == 'source':
                    if not self._source_exists(rest):
                        raise ValueError('来源引用无法验证（知识索引不可用或不含该 ID）：' + raw)
                else:
                    raise ValueError('未知来源类型：' + prefix)
                parsed.append((raw, prefix))
        return sorted({raw for raw, _ in parsed}), sorted({prefix for _, prefix in parsed})

    def _source_exists(self, identifier):
        knowledge = getattr(self.history, '_knowledge', None)
        if knowledge is None or not getattr(knowledge, 'enabled', False):
            return False
        with knowledge.db() as db:
            return db.execute('SELECT 1 FROM sources WHERE scope=? AND id=?', (knowledge.scope, identifier)).fetchone() is not None

    def _active(self, db, subject, predicate):
        return db.execute("SELECT * FROM assertions WHERE scope=? AND subject=? AND predicate=? AND status IN ('valid','conflict','pending') ORDER BY recorded_at", (self.scope, subject, predicate)).fetchall()

    def _mark_conflict(self, db, identifier, differing):
        db.execute("UPDATE assertions SET status='conflict',updated_at=? WHERE id=?", (now(), identifier))
        for row in differing:
            db.execute("UPDATE assertions SET status='conflict',updated_at=? WHERE id=?", (now(), row['id']))
            existing = db.execute(
                'SELECT 1 FROM conflicts WHERE scope=? AND ((left_id=? AND right_id=?) OR (left_id=? AND right_id=?))',
                (self.scope, row['id'], identifier, identifier, row['id'])).fetchone()
            if existing is None:
                db.execute('INSERT INTO conflicts VALUES(?,?,?,?,?,?,?,?)',
                           ('cfl-' + uuid.uuid4().hex[:12], self.scope, row['subject'], row['predicate'], row['id'],
                            identifier, 'unresolved_explicit_conflict', now()))

    def add(self, subject, predicate, value, *, evidence_type, source_refs, valid_from=None, object_kind='literal', confirm=False):
        if not isinstance(subject, str) or not subject:raise ValueError('subject 必填')
        if not isinstance(predicate, str) or not 1 <= len(predicate) <= 100:raise ValueError('predicate 应为1–100字符')
        if not isinstance(value, str) or not 1 <= len(value) <= 2000:raise ValueError('value 应为1–2000字符')
        if evidence_type not in EVIDENCE_TYPES:raise ValueError('未知证据类型')
        if object_kind not in {'literal', 'entity'}:raise ValueError('未知客体类型')
        if not isinstance(source_refs, list) or not 1 <= len(source_refs) <= 20 or not all(isinstance(x, str) and x for x in source_refs):
            raise ValueError('每条断言需引用1–20个来源')
        source_refs, source_types = self._verified_sources(source_refs)
        self._check_suppressed(subject, predicate, value)
        try:self.entity(subject)
        except KeyError:raise ValueError('主体实体不存在；请先创建实体，不按名称猜造')
        if object_kind == 'entity':
            try:self.entity(value)
            except KeyError:raise ValueError('客体实体不存在')
        started = stamp(valid_from)
        status = 'valid' if evidence_type != 'inference' else ('valid' if confirm else 'pending')
        with self.lock, self.db() as db:
            identifier = self._write_assertion(db, subject, predicate, value, evidence_type=evidence_type,
                                               source_refs=source_refs, source_types=source_types,
                                               started=started, object_kind=object_kind, status=status)
        return self._assertion(identifier)

    def _write_assertion(self, db, subject, predicate, value, *, evidence_type, source_refs, source_types,
                         started, object_kind='literal', status='valid'):
        """Transaction-bound write shared by ``add`` and the reflection writer.

        The caller owns the connection/transaction; this method performs no
        commit and opens no second connection, so a receipt written on the same
        ``db`` shares one atomic commit with the assertion change.
        """
        digest = hashlib.sha256(json.dumps([subject, predicate, value, evidence_type], ensure_ascii=False).encode()).hexdigest()
        existing = self._active(db, subject, predicate)
        same = next((row for row in existing if row['object_value'] == value and row['status'] in {'valid', 'pending', 'conflict'}), None)
        differing = []
        if same:
            identifier = same['id']
            refs = sorted(set(json.loads(same['source_refs'])) | set(source_refs))
            types = sorted(set(json.loads(same['source_types'] or '[]')) | set(source_types))
            db.execute('UPDATE assertions SET source_refs=?,source_types=?,sources_verified=1,updated_at=? WHERE id=?',
                       (json.dumps(refs), json.dumps(types), now(), identifier))
            if same['status'] == 'pending' and evidence_type in {'explicit', 'observation'}:
                # A pending value may only be promoted when the whole group is
                # clean: any other valid *or unresolved conflict* keeps it
                # conflicted instead of silently choosing a side.
                differing = [row for row in existing
                             if row['object_value'] != value and row['status'] in {'valid', 'conflict'}]
                if differing:
                    self._mark_conflict(db, identifier, differing)
                else:
                    db.execute("UPDATE assertions SET status='valid',updated_at=? WHERE id=?", (now(), identifier))
        else:
            identifier = 'asr-' + uuid.uuid4().hex[:20]
            db.execute('INSERT INTO assertions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (identifier, self.scope, subject, predicate, object_kind, value, evidence_type, status,
                        now(), started, None, json.dumps(sorted(set(source_refs))), digest, None, None, now(),
                        json.dumps(source_types), 1))
            differing = [row for row in existing if row['object_value'] != value and row['status'] in {'valid', 'conflict'}]
            if differing and status == 'valid':
                self._mark_conflict(db, identifier, differing)
        return identifier

    @contextmanager
    def transaction(self, immediate=True):
        """Open one connection and one explicit transaction for atomic writes."""
        with self.lock:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()

    def confirm(self, assertion_id, *, source_refs):
        """A person confirms a *pending* inference; nothing else changes state."""
        if not isinstance(source_refs, list) or not source_refs:raise ValueError('确认需引用来源')
        refs, types = self._verified_sources(source_refs)
        row = self._assertion(assertion_id)
        self._check_suppressed(row['subject'], row['predicate'], row['object_value'])
        with self.lock, self.db() as db:
            self._confirm_in_tx(db, assertion_id, refs, types, require_user_source=False)
        return self._assertion(assertion_id)

    def _confirm_in_tx(self, db, assertion_id, refs, types, *, require_user_source=True):
        row = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?', (self.scope, assertion_id)).fetchone()
        if not row:raise KeyError(assertion_id)
        if row['evidence_type'] != 'inference':raise ValueError('只有推断需要确认')
        if row['status'] != 'pending':
            raise ValueError('只有待确认（pending）的推断可以确认；失效/冲突/已确认项不能复活')
        if require_user_source and not {'message', 'user_supplement'} & set(types):
            raise ValueError('确认必须引用用户消息或用户补充来源')
        merged = sorted(set(json.loads(row['source_refs'])) | set(refs))
        merged_types = sorted(set(json.loads(row['source_types'] or '[]')) | set(types))
        db.execute('UPDATE assertions SET source_refs=?,source_types=?,sources_verified=1,updated_at=? WHERE id=?',
                   (json.dumps(merged), json.dumps(merged_types), now(), assertion_id))
        differing = [other for other in db.execute(
            "SELECT * FROM assertions WHERE scope=? AND subject=? AND predicate=? AND status IN ('valid','conflict') AND id!=?",
            (self.scope, row['subject'], row['predicate'], assertion_id)).fetchall()]
        if differing:
            self._mark_conflict(db, assertion_id, differing)
            return 'conflict'
        db.execute("UPDATE assertions SET status='valid',updated_at=? WHERE id=?", (now(), assertion_id))
        return 'valid'

    def correct(self, subject, predicate, value, *, source_refs, reason, expected_id=None):
        """User correction: the previous fact was wrong, not merely older.

        ``expected_id`` is required: a correction must name the assertion it
        replaces instead of guessing by subject/predicate.
        """
        if not isinstance(reason, str) or len(reason.strip()) < 5:raise ValueError('纠正需说明原因')
        if not expected_id:
            raise ValueError('纠正必须提供 expected_id（要替换的断言 ID），不按主体/谓词猜测目标')
        refs, types = self._verified_sources(source_refs)
        self._check_suppressed(subject, predicate, value)
        with self.lock, self.db() as db:
            identifier = self._correct_in_tx(db, subject, predicate, value, refs, types,
                                             target_id=expected_id, reason=reason.strip(),
                                             require_user_source=False)
        return self._assertion(identifier)

    def _correct_in_tx(self, db, subject, predicate, value, refs, types, *, target_id, reason,
                       require_user_source=True, object_kind='literal'):
        if not target_id:
            raise ValueError('纠错必须指定目标断言')
        if require_user_source and not {'message', 'user_supplement'} & set(types):
            raise ValueError('纠错必须引用用户消息或用户补充来源')
        target = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?',
                            (self.scope, target_id)).fetchone()
        if target is None:raise KeyError(target_id)
        if target['subject'] != subject or target['predicate'] != predicate:
            raise ValueError('纠错目标与被纠正事实的主体/谓词不一致')
        if target['object_value'] == value:
            merged = sorted(set(json.loads(target['source_refs'])) | set(refs))
            merged_types = sorted(set(json.loads(target['source_types'] or '[]')) | set(types))
            db.execute('UPDATE assertions SET source_refs=?,source_types=?,sources_verified=1,updated_at=? WHERE id=?',
                       (json.dumps(merged), json.dumps(merged_types), now(), target_id))
            return target_id
        if target['status'] not in {'valid', 'conflict', 'pending'}:
            raise ValueError('已失效/过期事实不能通过纠错复活')
        status = 'valid'
        identifier = self._write_assertion(db, subject, predicate, value, evidence_type='explicit',
                                           source_refs=refs, source_types=types, started=now(),
                                           object_kind=object_kind, status=status)
        db.execute("UPDATE assertions SET status='invalidated',valid_to=?,reason=?,updated_at=? "
                   'WHERE scope=? AND id=?', (now(), reason, now(), self.scope, target_id))
        db.execute('UPDATE assertions SET supersedes=?,reason=?,updated_at=? WHERE id=?',
                   (target_id, reason, now(), identifier))
        others = [row for row in db.execute(
            "SELECT * FROM assertions WHERE scope=? AND subject=? AND predicate=? "
            "AND status IN ('valid','conflict') AND id != ?",
            (self.scope, subject, predicate, identifier)).fetchall()]
        if others:
            self._mark_conflict(db, identifier, others)
        else:
            db.execute("UPDATE assertions SET status='valid',updated_at=? WHERE id=?", (now(), identifier))
        return identifier

    def change(self, subject, predicate, value, *, source_refs, reason, object_kind='literal',
               observed_at=None, expected_id=None):
        """Observable change over time: close the previous validity, keep its evidence."""
        refs, types = self._verified_sources(source_refs)
        self._check_suppressed(subject, predicate, value)
        when = moment(observed_at) if observed_at is not None else moment(now())
        if when > moment(now()):
            raise ValueError('观察时间不能晚于当前时钟；未来时间不能用于改变现状')
        with self.lock, self.db() as db:
            if expected_id:
                target = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?',
                                    (self.scope, expected_id)).fetchone()
                if target is None:raise KeyError(expected_id)
            else:
                rows = self._active(db, subject, predicate)
                target = next((row for row in rows if row['status'] == 'valid'), None)
            identifier = self._change_in_tx(db, subject, predicate, value, refs, types,
                                            target_id=target['id'] if target else None,
                                            reason=reason or '观察值变化', observed_at=when.isoformat(),
                                            object_kind=object_kind)
        return self._assertion(identifier)

    def _change_in_tx(self, db, subject, predicate, value, refs, types, *, target_id, reason,
                      observed_at, object_kind='literal'):
        observed = moment(observed_at)
        if observed > moment(now()):
            raise ValueError('观察时间不能晚于当前时钟；未来时间不能用于改变现状')
        target = None
        if target_id:
            target = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?',
                                (self.scope, target_id)).fetchone()
            if target is None:raise KeyError(target_id)
            if target['subject'] != subject or target['predicate'] != predicate:
                raise ValueError('变化目标与被更新事实的主体/谓词不一致')
            if target['valid_from'] and observed <= moment(target['valid_from']):
                raise ValueError('观察时间早于或等于既有事实的生效时间；迟到观察不能失效较新事实')
        status = 'valid'
        identifier = self._write_assertion(db, subject, predicate, value, evidence_type='observation',
                                           source_refs=refs, source_types=types, started=observed.isoformat(),
                                           object_kind=object_kind, status=status)
        if target is not None and target['id'] != identifier:
            db.execute("UPDATE assertions SET status='expired',valid_to=?,reason=?,updated_at=? "
                       'WHERE scope=? AND id=?', (observed.isoformat(), reason, now(), self.scope, target['id']))
            db.execute('UPDATE assertions SET supersedes=?,updated_at=? WHERE id=?', (target['id'], now(), identifier))
        others = [row for row in db.execute(
            "SELECT * FROM assertions WHERE scope=? AND subject=? AND predicate=? "
            "AND status IN ('valid','conflict') AND id != ?",
            (self.scope, subject, predicate, identifier)).fetchall()]
        if others:
            self._mark_conflict(db, identifier, others)
        else:
            db.execute("UPDATE assertions SET status='valid',updated_at=? WHERE id=?", (now(), identifier))
        return identifier

    def invalidate(self, assertion_id, *, reason):
        if not isinstance(reason, str) or len(reason.strip()) < 5:raise ValueError('失效需说明原因')
        with self.lock, self.db() as db:
            db.execute("UPDATE assertions SET status='invalidated',valid_to=?,reason=?,updated_at=? WHERE scope=? AND id=?",
                       (stamp(None), reason.strip(), now(), self.scope, assertion_id))
        return self._assertion(assertion_id)

    def resolve_conflict(self, subject, predicate, keep_id, *, reason, source_refs):
        if not isinstance(reason, str) or len(reason.strip()) < 5:raise ValueError('解决冲突需说明原因')
        if not isinstance(source_refs, list) or not source_refs:raise ValueError('解决冲突需引用来源')
        refs, types = self._verified_sources(source_refs)
        with self.lock, self.db() as db:
            rows = db.execute("SELECT * FROM assertions WHERE scope=? AND subject=? AND predicate=? AND status='conflict'", (self.scope, subject, predicate)).fetchall()
            if not any(row['id'] == keep_id for row in rows):raise ValueError('保留项不在此冲突中')
            for row in rows:
                if row['id'] == keep_id:
                    merged = sorted(set(json.loads(row['source_refs'])) | set(refs))
                    merged_types = sorted(set(json.loads(row['source_types'] or '[]')) | set(types))
                    db.execute("UPDATE assertions SET status='valid',source_refs=?,source_types=?,sources_verified=1,updated_at=? WHERE id=?",
                               (json.dumps(merged), json.dumps(merged_types), now(), row['id']))
                else:
                    db.execute("UPDATE assertions SET status='invalidated',valid_to=?,reason=?,updated_at=? WHERE id=?", (stamp(None), reason.strip(), now(), row['id']))
        return self._assertion(keep_id)

    def query(self, subject, predicate=None, *, include_historical=False):
        self.entity(subject)
        with self.db() as db:
            if predicate:
                rows = db.execute('SELECT * FROM assertions WHERE scope=? AND subject=? AND predicate=? ORDER BY recorded_at', (self.scope, subject, predicate)).fetchall()
            else:
                rows = db.execute('SELECT * FROM assertions WHERE scope=? AND subject=? ORDER BY recorded_at', (self.scope, subject)).fetchall()
        values = []
        for row in rows:
            value = dict(row)
            value['source_refs'] = json.loads(value['source_refs'])
            if not include_historical and value['status'] not in {'valid', 'pending'}:continue
            values.append(value)
        return values

    def conflicts(self):
        with self.db() as db:
            rows = db.execute('SELECT * FROM conflicts WHERE scope=? ORDER BY created', (self.scope,)).fetchall()
        return [dict(row) for row in rows]

    # ---- read path (M5 minimal adapter) ---------------------------------
    def assertion(self, identifier):
        """Read one assertion in full, for budget-omitted bodies (readback path)."""
        if not isinstance(identifier, str) or not identifier:
            raise ValueError('assertion_id 必填')
        with self.db() as db:
            row = db.execute('SELECT a.*,e.type AS entity_type,e.name AS entity_name,e.status AS entity_status '
                             'FROM assertions a JOIN entities e ON e.scope=a.scope AND e.id=a.subject '
                             'WHERE a.scope=? AND a.id=?', (self.scope, identifier)).fetchone()
            if not row:
                raise KeyError(identifier)
            aliases = [r['text'] for r in db.execute('SELECT text FROM aliases WHERE scope=? AND entity_id=? ORDER BY text', (self.scope, row['subject']))]
        item = dict(row)
        item['source_refs'] = json.loads(item['source_refs'])
        item['scope'] = json.loads(item['scope'])
        item['aliases'] = aliases
        item['certainty'] = {'valid': 'confirmed', 'pending': 'unconfirmed', 'conflict': 'conflicted',
                             'expired': 'historical', 'invalidated': 'historical'}[row['status']]
        item['certain'] = row['status'] == 'valid'
        return item

    def search(self, query, *, states=('valid',), limit=10, include_historical_alias=False):
        """Keyword read over assertions; default returns confirmed facts only.

        Pending/conflict/historical rows are returned only when explicitly asked
        for in ``states``, and each row carries ``certainty`` so a caller cannot
        present an unconfirmed or conflicting item as a settled fact.
        """
        from .knowledge import terms
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ValueError('语义检索词应为1–500字符')
        if not isinstance(states, (list, tuple)) or not states or set(states) - STATES:
            raise ValueError('states 只能是 valid/pending/conflict/expired/invalidated')
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('语义检索最多返回1–20项')
        wanted = terms(query)
        placeholders = ','.join('?' for _ in states)
        with self.db() as db:
            rows = db.execute('SELECT a.*,e.type AS entity_type,e.name AS entity_name,e.status AS entity_status '
                              'FROM assertions a JOIN entities e ON e.scope=a.scope AND e.id=a.subject '
                              f'WHERE a.scope=? AND a.status IN ({placeholders}) ORDER BY a.recorded_at DESC',
                              (self.scope, *states)).fetchall()
            aliases = {}
            for row in db.execute('SELECT entity_id,text FROM aliases WHERE scope=?', (self.scope,)):
                aliases.setdefault(row['entity_id'], []).append(row['text'])
        scored = []
        for row in rows:
            names = ' '.join([row['entity_name'], *aliases.get(row['subject'], [])])
            haystack = ' '.join([names, row['predicate'], row['object_value']])
            counts = terms(haystack)
            score = sum(min(count, counts[word]) for word, count in wanted.items())
            if score <= 0:
                continue
            item = dict(row)
            item['source_refs'] = json.loads(item['source_refs'])
            item['scope'] = json.loads(item['scope'])
            item['aliases'] = sorted(aliases.get(row['subject'], []))
            item['certainty'] = {'valid': 'confirmed', 'pending': 'unconfirmed',
                                 'conflict': 'conflicted', 'expired': 'historical',
                                 'invalidated': 'historical'}[row['status']]
            item['certain'] = row['status'] == 'valid'
            scored.append((score, item))
        scored.sort(key=lambda pair: (-pair[0], pair[1]['recorded_at'] or ''))
        return [item for _, item in scored[:limit]]
