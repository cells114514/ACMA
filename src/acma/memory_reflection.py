"""M5 B1: frozen reflection outbox + fenced queue + deterministic semantic writer.

Scope is deliberately narrow: this module never calls a model, never touches the
guest, and writes only the semantic layer. The outbox lives in the ledger
database and is frozen inside the same transaction as the terminal event; jobs
reuse ``memory-jobs.sqlite3``; the authoritative receipt lives in the semantic
database next to the assertion, in one explicit transaction.
"""
import hashlib
import json
import uuid
from datetime import datetime, timezone

TERMINAL = {'answered', 'verified', 'cancelled', 'error', 'needs_human'}
KINDS = {'semantic_facts'}
ALLOWED_REF_PREFIXES = {'event', 'message', 'user_supplement'}
AUTO_VALID = {'explicit', 'observation'}
BAD_RECEIPT_STATES = {'failed', 'timed_out', 'refused', 'unknown', 'unverified', 'stopped', 'cancelled'}
BAD_EFFECTS = {'unverifiable', 'refused', 'failed', 'unknown', 'not_verified'}
BAD_VERIFICATION = {'refused', 'unknown', 'unverified', 'not_verified', 'skipped'}


def now():
    return datetime.now(timezone.utc).isoformat()


class Rejected(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Suppressed(Exception):
    """The target fact was explicitly forgotten; this write must not happen."""


class HashConflict(Exception):
    """Same idempotency key with a different content hash; requires a person."""


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _ref_kind(ref):
    if not isinstance(ref, str) or ':' not in ref:
        raise Rejected('invalid_source')
    prefix, _, value = ref.partition(':')
    if prefix not in ALLOWED_REF_PREFIXES or not value:
        raise Rejected('invalid_source')
    return prefix, value


def receipt_ok(result, tool=None):
    """Judge one tool receipt: success must be explicit, not merely "no error".

    Failures, non-terminal states, unknown/insufficient fields and contradictory
    flags are rejected. Read-only tools without a uniform state/effect flag are
    accepted only through their declared success structure.
    """
    if not isinstance(result, dict) or not result:
        return False
    state = result.get('state')
    if state in BAD_RECEIPT_STATES or state in {'queued', 'running', 'waiting', 'pending', 'starting'}:
        return False
    if result.get('error') or result.get('ok') is False or result.get('dispatched') is False:
        return False
    if result.get('ok') is True and result.get('error'):
        return False
    if result.get('effect') in BAD_EFFECTS:
        return False
    verification = result.get('verification')
    if isinstance(verification, dict) and verification.get('status') in BAD_VERIFICATION | {'waiting'}:
        return False
    if state in {'succeeded', 'ok', 'completed', 'verified'}:
        return True
    if state is not None:
        return False
    if tool == 'list_windows':
        return isinstance(result.get('windows'), list)
    if tool == 'list_apps':
        return isinstance(result.get('apps'), list)
    if tool == 'get_window_state':
        return isinstance(result.get('title'), str) or isinstance(result.get('window_title'), str)
    if tool == 'get_screen_size':
        return (type(result.get('width')) is int and result['width'] > 0
                and type(result.get('height')) is int and result['height'] > 0)
    if tool == 'get_cursor_position':
        return all(isinstance(result.get(key), (int, float)) for key in ('x', 'y'))
    return False


def _snapshot_hash(generation, task, run, terminal_seq, step, events, messages, inherited):
    return _sha(_canonical({'generation': generation, 'task': task, 'run': run,
                            'terminal': {'seq': terminal_seq, 'step': step},
                            'events': events, 'messages': messages,
                            'inherit': sorted(inherited)}))


class ReflectionOutbox:
    """Frozen terminal snapshots in the ledger, materialized into jobs."""

    def __init__(self, history, jobs, *, owner='local-owner', profile='default'):
        self.history = history
        self.jobs = jobs
        self.owner = owner
        self.profile = profile
        self.scope = json.dumps([owner, profile], ensure_ascii=False)
        if jobs.scope != self.scope:
            raise ValueError('outbox 与作业队列作用域不一致：%s != %s' % (self.scope, jobs.scope))
        self._ready = False

    def ensure_schema(self):
        if self._ready:
            return
        with self.history.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS reflection_outbox(
                id TEXT PRIMARY KEY, scope TEXT NOT NULL, generation TEXT NOT NULL, task_id TEXT NOT NULL,
                run_id TEXT NOT NULL, terminal_seq INTEGER NOT NULL, terminal_step_id TEXT,
                input_event_seqs TEXT NOT NULL, input_message_ids TEXT NOT NULL,
                input_supplement_ids TEXT NOT NULL, inherit_refs TEXT NOT NULL,
                snapshot_hash TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL,
                job_id TEXT, created TEXT NOT NULL,
                UNIQUE(scope,generation,task_id,run_id,terminal_seq,kind))''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(reflection_outbox)')}
            if 'message_snapshot' not in columns:
                db.execute("ALTER TABLE reflection_outbox ADD COLUMN message_snapshot TEXT NOT NULL DEFAULT '[]'")
            if 'event_snapshot' not in columns:
                db.execute("ALTER TABLE reflection_outbox ADD COLUMN event_snapshot TEXT NOT NULL DEFAULT '[]'")
            if 'message_exclusions' not in columns:
                db.execute("ALTER TABLE reflection_outbox ADD COLUMN message_exclusions TEXT NOT NULL DEFAULT '[]'")
            if 'event_exclusions' not in columns:
                db.execute("ALTER TABLE reflection_outbox ADD COLUMN event_exclusions TEXT NOT NULL DEFAULT '[]'")
        self._ready = True

    def _ensure(self):
        self.ensure_schema()

    @staticmethod
    def _schema_ready(conn):
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='reflection_outbox'").fetchone() is not None

    def _terminal_state(self, terminal):
        payload = json.loads(terminal['data'])
        result = payload.get('result') if isinstance(payload.get('result'), dict) else {}
        return payload.get('state') or result.get('state'), payload

    def record_terminal(self, task_id, run_id, state, *, result=None, kind='semantic_facts',
                        inherit_refs=(), generation=None, pending_actions=0):
        """Simulate the real completion contract for isolated tests.

        Production B3 calls :meth:`freeze` on the connection that writes
        ``session_finished``; this helper writes the same tables/format so the
        contract is exercised without enabling a production hook.
        """
        self.ensure_schema()
        if state not in TERMINAL:
            raise ValueError('不是允许的终态：' + str(state))
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            route = db.execute('SELECT active_run FROM task_routes WHERE task_id=? AND generation=?',
                               (task_id, generation or self.history.conversation_id)).fetchone()
            if route is None or route['active_run'] != run_id:
                raise Rejected('run_not_active')
            existing = db.execute("SELECT seq FROM events WHERE task_id=? AND kind='session_finished' "
                                  'ORDER BY seq DESC LIMIT 1', (task_id,)).fetchone()
            if existing is not None:
                terminal_state, payload = self._terminal_state(db.execute(
                    'SELECT * FROM events WHERE seq=?', (existing['seq'],)).fetchone())
                if payload.get('run_id') == run_id and terminal_state == state:
                    row = db.execute('SELECT * FROM reflection_outbox WHERE scope=? AND task_id=? '
                                     'AND run_id=? ORDER BY created DESC LIMIT 1',
                                     (self.scope, task_id, run_id)).fetchone()
                    if row is not None:
                        return self._outbox_dict(row, duplicate=True)
            body = {**(result or {}), 'state': state}
            db.execute('UPDATE task_runs SET state=?,finished=? WHERE id=? AND task_id=?',
                       (state, now(), run_id, task_id))
            db.execute('UPDATE task_routes SET state=?,version=version+1 WHERE task_id=?', (state, task_id))
            db.execute('UPDATE tasks SET state=?,finished=?,result=? WHERE id=?',
                       (state, now(), json.dumps(body, ensure_ascii=False), task_id))
            terminal_seq = db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                                      (task_id, now(), 'session_finished',
                                       json.dumps({'kind': 'session_finished', 'task_id': task_id,
                                                   'run_id': run_id, 'result': body},
                                                  ensure_ascii=False))).lastrowid
            outbox = self.freeze(db, task_id, run_id, terminal_seq, kind=kind,
                                 inherit_refs=inherit_refs, generation=generation,
                                 pending_actions=pending_actions)
        return outbox

    def freeze(self, conn, task_id, run_id, terminal_seq, *, kind='semantic_facts',
               inherit_refs=(), generation=None, pending_actions=0):
        """Validate and insert the outbox row on the caller's transaction.

        The caller owns the connection and the transaction. Schema creation must
        happen via :meth:`ensure_schema` before the transaction starts; opening a
        second write connection here could deadlock on our own BEGIN IMMEDIATE.
        """
        if not self._schema_ready(conn):
            raise RuntimeError('reflection_outbox schema not initialised; call ensure_schema() before the transaction')
        if kind not in KINDS:
            raise ValueError('未知作业类型')
        if type(pending_actions) is not int or pending_actions < 0:
            raise ValueError('pending_actions 必须是非负整数')
        generation = generation or self.history.conversation_id
        if generation != self.history.conversation_id:
            raise Rejected('stale_generation')
        task = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if task is None:
            raise Rejected('unknown_task')
        terminal = conn.execute('SELECT * FROM events WHERE seq=?', (terminal_seq,)).fetchone()
        if terminal is None or terminal['task_id'] != task_id:
            raise Rejected('terminal_not_found')
        terminal_state, payload = self._terminal_state(terminal)
        if payload.get('kind') != 'session_finished':
            raise Rejected('terminal_kind_mismatch')
        if payload.get('run_id') != run_id or terminal_state != task['state']:
            raise Rejected('terminal_identity_mismatch')
        if pending_actions:
            raise Rejected('pending_actions')
        route = conn.execute('SELECT active_run,source_message_id FROM task_routes WHERE task_id=? AND generation=?',
                             (task_id, generation)).fetchone()
        if route is None or route['active_run'] != run_id:
            raise Rejected('run_not_active')
        run = conn.execute('SELECT task_id,event_id FROM task_runs WHERE id=?', (run_id,)).fetchone()
        if run is None or run['task_id'] != task_id:
            raise Rejected('unknown_run')
        events = [row for row in conn.execute(
            'SELECT seq,kind,data FROM events WHERE task_id=? AND seq<? ORDER BY seq',
            (task_id, terminal_seq)).fetchall()]
        # Independent entry association: the run row names its inbox event; the
        # ledger's event_received row for that inbox id is the run's entry event.
        entry_seq = None
        if run['event_id']:
            for row in events:
                data = json.loads(row['data'])
                if row['kind'] == 'event_received' and data.get('event_id') == run['event_id']:
                    entry_seq = row['seq']
                    break
        frozen, frozen_events, event_exclusions = [], [], []
        for row in events:
            data = json.loads(row['data'])
            event_run = data.get('run_id')
            if event_run == run_id:
                include = True
            elif row['seq'] == entry_seq:
                include = True
            else:
                include = False
            if not include:
                event_exclusions.append({'seq': row['seq'],
                                         'reason': 'other_run' if event_run not in (None, run_id) else 'unowned_event'})
                continue
            frozen.append(row['seq'])
            frozen_events.append({'seq': row['seq'], 'kind': row['kind'], 'hash': _sha(row['data']),
                                  'linked': event_run is None})
        message_rows = conn.execute("SELECT id,role,source_event_seq,text,time FROM messages "
                                    "WHERE task_id=? AND role='user' ORDER BY time", (task_id,)).fetchall()
        entry_message = route['source_message_id'] if route else None
        messages, message_snapshot, excluded = [], [], []
        terminal_time = terminal['time']
        for row in message_rows:
            linked = row['source_event_seq']
            if row['time'] > terminal_time:
                included, reason = False, 'after_terminal'
            elif row['id'] == entry_message:
                if linked is None or linked in frozen:
                    included, reason = True, 'entry_message'
                else:
                    included, reason = False, 'entry_message_link_mismatch'
            elif linked is not None and linked in frozen:
                included, reason = True, 'linked_event'
            elif linked is not None:
                excluded_reason = {item['seq']: item['reason'] for item in event_exclusions}.get(linked)
                included, reason = False, ('other_run_event' if excluded_reason == 'other_run'
                                           else 'unowned_event_link')
            else:
                included, reason = False, 'unowned_message'
            if not included:
                excluded.append({'id': row['id'], 'reason': reason})
                continue
            messages.append(row['id'])
            message_snapshot.append({'id': row['id'], 'role': row['role'],
                                     'text_hash': _sha(row['text'] or ''), 'source_event_seq': linked})
        inherited = []
        message_refs = self.history.setting('reflection_message_refs_enabled', False) is True
        for ref in inherit_refs:
            prefix, value = _ref_kind(ref)
            if prefix == 'message':
                # 受控最小子集：仅当前任务、当前代、已绑定为该任务原始用户输入的
                # 持久 user 消息；引用只作来源，不授予任何执行权限。
                if not message_refs:
                    raise Rejected('inherit_requires_completed_event')
                row = conn.execute('SELECT id,task_id,role FROM messages WHERE id=?',
                                   (str(value),)).fetchone()
                if row is None or row['task_id'] != task_id or row['role'] != 'user':
                    raise Rejected('inherit_message_unbound')
                route = conn.execute('SELECT generation,source_message_id FROM task_routes '
                                     'WHERE task_id=?', (task_id,)).fetchone()
                if route is None or str(route['generation']) != str(generation or
                                                                    self.history.conversation_id):
                    raise Rejected('inherit_message_cross_generation')
                if route['source_message_id'] != str(value):
                    raise Rejected('inherit_message_unbound')
                if str(value) not in {m['id'] for m in message_snapshot}:
                    raise Rejected('inherit_message_not_in_snapshot')
                inherited.append(ref)
                continue
            if prefix != 'event':
                raise Rejected('inherit_requires_completed_event')
            row = conn.execute('SELECT e.task_id,t.state FROM events e JOIN tasks t ON t.id=e.task_id '
                               'WHERE e.seq=?', (int(value),)).fetchone()
            if row is None or row['state'] not in TERMINAL:
                raise Rejected('inherit_source_incomplete')
            inherited.append(ref)
        step = None
        plan = conn.execute("SELECT data FROM events WHERE task_id=? AND seq<? AND kind='plan_updated' "
                            'ORDER BY seq DESC LIMIT 1', (task_id, terminal_seq)).fetchone()
        if plan:
            steps = (json.loads(plan['data']).get('value') or {}).get('steps') or []
            if steps:
                step = steps[-1].get('id')
        snapshot_hash = _snapshot_hash(generation, task_id, run_id, terminal_seq, step,
                                       frozen_events, message_snapshot, inherited)
        existing = conn.execute('SELECT * FROM reflection_outbox WHERE scope=? AND generation=? AND task_id=? '
                                'AND run_id=? AND terminal_seq=? AND kind=?',
                                (self.scope, generation, task_id, run_id, terminal_seq, kind)).fetchone()
        if existing is not None:
            return self._outbox_dict(existing, duplicate=True)
        identifier = 'outbox-' + uuid.uuid4().hex[:16]
        conn.execute('INSERT INTO reflection_outbox(id,scope,generation,task_id,run_id,terminal_seq,'
                     'terminal_step_id,input_event_seqs,input_message_ids,input_supplement_ids,inherit_refs,'
                     'snapshot_hash,kind,state,job_id,created,message_snapshot,event_snapshot,'
                     'message_exclusions,event_exclusions) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (identifier, self.scope, generation, task_id, run_id, terminal_seq, step,
                      json.dumps(frozen), json.dumps(messages), json.dumps([]), json.dumps(sorted(inherited)),
                      snapshot_hash, kind, 'frozen', None, now(), json.dumps(message_snapshot),
                      json.dumps(frozen_events), json.dumps(excluded), json.dumps(event_exclusions)))
        return {'id': identifier, 'duplicate': False, 'generation': generation, 'task_id': task_id,
                'run_id': run_id, 'terminal_seq': terminal_seq, 'terminal_step_id': step,
                'input_event_seqs': frozen, 'input_message_ids': messages, 'input_supplement_ids': [],
                'message_snapshot': message_snapshot, 'event_snapshot': frozen_events,
                'message_exclusions': excluded, 'event_exclusions': event_exclusions,
                'inherit_refs': sorted(inherited), 'snapshot_hash': snapshot_hash,
                'state': 'frozen', 'scope': self.scope}

    def _outbox_dict(self, row, duplicate=False):
        item = dict(row)
        for name in ('input_event_seqs', 'input_message_ids', 'input_supplement_ids', 'inherit_refs',
                     'message_snapshot', 'event_snapshot', 'message_exclusions', 'event_exclusions'):
            item[name] = json.loads(item.get(name) or '[]')
        item['duplicate'] = duplicate
        return item

    def outbox(self, identifier):
        self._ensure()
        with self.history.db() as db:
            row = db.execute('SELECT * FROM reflection_outbox WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise KeyError(identifier)
        return self._outbox_dict(row)

    def pending(self, limit=8):
        self._ensure()
        with self.history.db() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM reflection_outbox WHERE scope=? AND state='frozen' "
                'ORDER BY created LIMIT ?', (self.scope, limit))]

    def materialize(self, identifier):
        """Create the job from the frozen snapshot, never from current state."""
        self._ensure()
        outbox = self.outbox(identifier)
        if outbox['scope'] != self.scope:
            return {'materialized': False, 'duplicate': False, 'state': 'scope_mismatch'}
        if outbox['state'] == 'materialized' and outbox['job_id']:
            return {'materialized': False, 'duplicate': True, 'job_id': outbox['job_id']}
        if outbox['generation'] != self.history.conversation_id:
            return self._mark(outbox, 'stale_generation')
        terminal = self._terminal(outbox)
        if terminal is None or terminal['task_id'] != outbox['task_id']:
            return self._mark(outbox, 'snapshot_incomplete')
        missing = []
        with self.history.db() as db:
            for seq in outbox['input_event_seqs']:
                row = db.execute('SELECT task_id,data FROM events WHERE seq=?', (seq,)).fetchone()
                if row is None or row['task_id'] != outbox['task_id']:
                    missing.append(seq)
                    continue
                run = json.loads(row['data']).get('run_id')
                if run not in (outbox['run_id'], None):
                    missing.append(seq)
            for message in outbox['message_snapshot']:
                row = db.execute('SELECT role,text FROM messages WHERE id=? AND task_id=?',
                                 (message['id'], outbox['task_id'])).fetchone()
                if row is None or row['role'] != message['role'] or _sha(row['text'] or '') != message['text_hash']:
                    missing.append(message['id'])
        for ref in outbox['inherit_refs']:
            prefix, value = _ref_kind(ref)
            if prefix != 'message':
                continue
            with self.history.db() as db:
                route = db.execute('SELECT generation,source_message_id FROM task_routes '
                                   'WHERE task_id=?', (outbox['task_id'],)).fetchone()
                row = db.execute('SELECT role,text FROM messages WHERE id=? AND task_id=?',
                                 (str(value), outbox['task_id'])).fetchone()
            frozen = next((m for m in outbox['message_snapshot'] if m['id'] == str(value)), None)
            if (route is None or str(route['generation']) != str(outbox['generation'])
                    or route['source_message_id'] != str(value) or frozen is None
                    or row is None or row['role'] != 'user'
                    or _sha(row['text'] or '') != frozen['text_hash']):
                missing.append(str(value))
        if missing:
            return self._mark(outbox, 'snapshot_incomplete', {'missing': missing[:10]})
        if self._recomputed_hash(outbox) != outbox['snapshot_hash']:
            return self._mark(outbox, 'snapshot_changed')
        queued = self.jobs.enqueue_frozen(outbox['task_id'], run_id=outbox['run_id'],
                                          generation=outbox['generation'],
                                          terminal_seq=outbox['terminal_seq'],
                                          terminal_step_id=outbox['terminal_step_id'],
                                          snapshot_hash=outbox['snapshot_hash'],
                                          input_events=outbox['input_event_seqs'],
                                          input_messages=outbox['input_message_ids'],
                                          input_supplements=outbox['input_supplement_ids'],
                                          message_snapshot=outbox['message_snapshot'],
                                          event_snapshot=outbox['event_snapshot'],
                                          kind=outbox['kind'], outbox_id=outbox['id'])
        job_id = queued['job']['id']
        self._mark(outbox, 'materialized', {'job_id': job_id})
        return {'materialized': True, 'duplicate': queued['duplicate'], 'job_id': job_id}

    def _recomputed_hash(self, outbox):
        with self.history.db() as db:
            events = []
            for entry in outbox['event_snapshot']:
                row = db.execute('SELECT seq,kind,data FROM events WHERE seq=?', (entry['seq'],)).fetchone()
                if row is None:
                    return None
                events.append({'seq': row['seq'], 'kind': row['kind'], 'hash': _sha(row['data']),
                               'linked': entry.get('linked', False)})
        return _snapshot_hash(outbox['generation'], outbox['task_id'], outbox['run_id'],
                              outbox['terminal_seq'], outbox['terminal_step_id'],
                              events, outbox['message_snapshot'], outbox['inherit_refs'])

    def _terminal(self, outbox):
        with self.history.db() as db:
            return db.execute('SELECT * FROM events WHERE seq=?', (outbox['terminal_seq'],)).fetchone()

    def _mark(self, outbox, state, detail=None):
        with self.history.db() as db:
            db.execute('UPDATE reflection_outbox SET state=?,job_id=coalesce(?,job_id) WHERE id=?',
                       (state, (detail or {}).get('job_id'), outbox['id']))
        return {'materialized': False, 'duplicate': False, 'state': state, 'detail': detail or {}}


class SemanticWriter:
    """Deterministic writer: semantic only, receipt-atomic, fenced."""

    def __init__(self, history, jobs, semantic, *, admin=None, owner=None, profile=None):
        self.history = history
        self.jobs = jobs
        self.semantic = semantic
        self.admin = admin
        parsed = json.loads(semantic.scope)
        if owner is not None or profile is not None:
            expected = [owner or parsed[0], profile or parsed[1]]
            if expected != parsed:
                raise ValueError('显式作用域与语义库不一致')
        if jobs.scope != semantic.scope:
            raise ValueError('作业队列与语义库作用域不一致')
        if admin is not None and admin.scope != semantic.scope:
            raise ValueError('管理库与语义库作用域不一致')
        self.scope = semantic.scope
        self._ready = False

    def _ensure(self):
        if self._ready:
            return
        with self.semantic.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS reflection_receipts(
                scope TEXT NOT NULL, key TEXT NOT NULL, content_hash TEXT NOT NULL, assertion_id TEXT,
                state TEXT NOT NULL, job_id TEXT, fencing_token TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
                PRIMARY KEY(scope,key))''')
        self._ready = True

    def _message_snapshot(self, job):
        snapshot = job.get('message_snapshot') or []
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        return {item['id']: item for item in snapshot}

    def _event_snapshot(self, job):
        snapshot = job.get('event_snapshot') or []
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        return {int(item['seq']): item for item in snapshot}

    def _check_refs(self, job, refs, evidence_type):
        events = {int(seq) for seq in job['input_snapshot']}
        event_snapshot = self._event_snapshot(job)
        messages = self._message_snapshot(job)
        parsed = []
        for ref in refs:
            prefix, value = _ref_kind(ref)
            if prefix == 'event' and int(value) not in events:
                raise Rejected('source_outside_snapshot')
            if prefix == 'event':
                entry = event_snapshot.get(int(value))
                if entry is None:
                    raise Rejected('event_snapshot_missing')
                with self.history.db() as db:
                    row = db.execute('SELECT task_id,kind,data FROM events WHERE seq=?', (int(value),)).fetchone()
                if row is None:
                    raise Rejected('event_missing')
                if row['task_id'] != job['task_id']:
                    raise Rejected('event_task_mismatch')
                if row['kind'] != entry['kind'] or _sha(row['data']) != entry['hash']:
                    raise Rejected('event_content_changed')
                run = json.loads(row['data']).get('run_id')
                if run is None:
                    if not entry.get('linked'):
                        raise Rejected('event_run_unknown')
                elif run != job['run_id']:
                    raise Rejected('event_run_mismatch')
            if prefix == 'message' and value not in messages:
                raise Rejected('message_outside_snapshot')
            if prefix == 'user_supplement' and value not in (job.get('input_supplements') or []):
                raise Rejected('supplement_outside_snapshot')
            parsed.append((prefix, value))
        if evidence_type == 'explicit' and not any(prefix in {'message', 'user_supplement'}
                                                   for prefix, _ in parsed):
            raise Rejected('explicit_requires_user_source')
        for prefix, value in parsed:
            if prefix == 'message':
                entry = messages[value]
                with self.history.db() as db:
                    row = db.execute('SELECT role,text FROM messages WHERE id=?', (value,)).fetchone()
                if row is None:
                    raise Rejected('message_missing')
                if row['role'] != entry['role'] or _sha(row['text'] or '') != entry['text_hash']:
                    raise Rejected('message_content_changed')
        if evidence_type == 'observation':
            for prefix, value in parsed:
                if prefix != 'event':
                    raise Rejected('observation_requires_event')
                with self.history.db() as db:
                    row = db.execute('SELECT data FROM events WHERE seq=?', (int(value),)).fetchone()
                if row is None:
                    raise Rejected('source_missing')
                event = json.loads(row['data'])
                if event.get('kind') != 'native_tool_result':
                    raise Rejected('observation_requires_tool_result')
                if not receipt_ok(event.get('result') or {}, event.get('tool')):
                    raise Rejected('observation_not_confirmed')
        return sorted(set(refs))

    def _key(self, job, candidate):
        return _sha(_canonical({
            'scope': self.scope, 'generation': job['generation'], 'task': job['task_id'],
            'run': job['run_id'], 'subject': candidate['subject'], 'predicate': candidate['predicate'],
            'value': candidate['value'], 'evidence_type': candidate['evidence_type'],
            'source_refs': sorted(candidate['source_refs'])}))

    @staticmethod
    def _hash(candidate):
        content = {key: candidate.get(key) for key in
                   ('subject', 'predicate', 'value', 'evidence_type', 'change_kind', 'object_kind',
                    'observed_at', 'valid_from', 'target_assertion_id', 'reason', 'evidence_field',
                    'evidence_quote', 'write_permission')}
        content['source_refs'] = sorted(candidate.get('source_refs') or [])
        return _sha(_canonical(content))

    def _validate(self, job, candidate):
        if not isinstance(candidate, dict):
            raise Rejected('candidate_not_object')
        if candidate.get('layer', 'semantic') != 'semantic':
            raise Rejected('unsupported_layer')
        for name in ('subject', 'predicate', 'value', 'evidence_type'):
            if not isinstance(candidate.get(name), str) or not candidate[name]:
                raise Rejected('missing_field:' + name)
        if candidate['evidence_type'] not in {'explicit', 'observation', 'third_party', 'inference'}:
            raise Rejected('unknown_evidence_type')
        if candidate.get('change_kind', 'new') not in {'new', 'confirm', 'change', 'correct'}:
            raise Rejected('unknown_change_kind')
        refs = candidate.get('source_refs')
        if not isinstance(refs, list) or not 1 <= len(refs) <= 20:
            raise Rejected('invalid_source_refs')
        try:
            self.semantic.entity(candidate['subject'])
        except KeyError:
            raise Rejected('unknown_entity')
        return self._check_refs(job, refs, candidate['evidence_type'])

    def apply(self, job_id, token, candidate, *, failpoint=None, post_commit_failpoint=None,
              on_before_write=None):
        """Apply one candidate with a receipt in the same semantic transaction."""
        self._ensure()
        job = self.jobs.job(job_id)
        if not job['run_id'] or not job['generation'] or not job['task_id']:
            raise Rejected('job_not_frozen')
        if job['generation'] != self.history.conversation_id:
            raise Rejected('stale_generation')
        refs = self._validate(job, candidate)
        candidate = {**candidate, 'source_refs': refs, 'change_kind': candidate.get('change_kind', 'new')}
        key = self._key(job, candidate)
        content_hash = self._hash(candidate)
        if self.admin is not None:
            suppression = 'semantic:%s|%s|%s' % (candidate['subject'], candidate['predicate'], candidate['value'])
            if self.admin.is_suppressed(suppression):
                self._event(job_id, 'suppressed', {'key': key})
                raise Suppressed(suppression)
        with self.jobs.db() as jar:
            jar.execute('BEGIN IMMEDIATE')
            self.jobs._fence_row(jar, job_id, token)
            jar.execute('INSERT OR IGNORE INTO job_writes(scope,job,wkey,result,created,state,content_hash,fencing_token) '
                        'VALUES(?,?,?,?,?,?,?,?)',
                        (self.jobs.scope, job_id, key, json.dumps({'pending': True}, ensure_ascii=False),
                         now(), 'pending', content_hash, token))
        conflict = False
        state, assertion_id = 'error', None
        with self.jobs.db() as jar:
            jar.execute('BEGIN IMMEDIATE')
            self.jobs._fence_row(jar, job_id, token)
            with self.semantic.transaction() as sdb:
                receipt = sdb.execute('SELECT * FROM reflection_receipts WHERE scope=? AND key=?',
                                      (self.semantic.scope, key)).fetchone()
                conflict = receipt is not None and receipt['content_hash'] != content_hash
                if not conflict:
                    # The lease may have expired while waiting for the semantic lock.
                    self.jobs._fence_row(jar, job_id, token)
                    if on_before_write is not None:
                        on_before_write()
                    self.jobs._fence_row(jar, job_id, token)
                    if receipt is not None:
                        state, assertion_id = 'applied_noop', receipt['assertion_id']
                    else:
                        assertion_id, state = self._write_candidate(sdb, job, candidate)
                        sdb.execute('INSERT INTO reflection_receipts VALUES(?,?,?,?,?,?,?,?,?)',
                                    (self.semantic.scope, key, content_hash, assertion_id, state, job_id,
                                     token, now(), now()))
                if failpoint is not None:
                    failpoint('after_semantic_before_job_commit')
            if post_commit_failpoint is not None:
                post_commit_failpoint('after_semantic_commit')
            if conflict:
                # The writer owns the conflict terminal state; the scheduler must not
                # try to finish the same job again (fencing would reject it).
                jar.execute("UPDATE jobs SET state='conflict',last_error=?,updated=? WHERE id=?",
                            ('hash_conflict', now(), job_id))
                jar.execute("UPDATE job_writes SET state='error' WHERE scope=? AND job=? AND wkey=?",
                            (self.jobs.scope, job_id, key))
                jar.execute('INSERT INTO job_events VALUES(?,?,?,?,?,?)',
                            ('jev-' + uuid.uuid4().hex[:12], self.jobs.scope, job_id, 'hash_conflict',
                             json.dumps({'key': key}), now()))
            else:
                jar.execute("UPDATE job_writes SET state='applied',content_hash=?,fencing_token=? "
                            'WHERE scope=? AND job=? AND wkey=?',
                            (content_hash, token, self.jobs.scope, job_id, key))
                jar.execute("UPDATE jobs SET state='applying',updated=? WHERE id=?", (now(), job_id))
                jar.execute('INSERT INTO job_events VALUES(?,?,?,?,?,?)',
                            ('jev-' + uuid.uuid4().hex[:12], self.jobs.scope, job_id, state,
                             json.dumps({'key': key, 'assertion_id': assertion_id}, ensure_ascii=False), now()))
        if conflict:
            raise HashConflict(key)
        return {'key': key, 'state': state, 'assertion_id': assertion_id, 'content_hash': content_hash}

    def _write_candidate(self, db, job, candidate):
        change = candidate['change_kind']
        target = candidate.get('target_assertion_id')
        refs = candidate['source_refs']
        permission = candidate.get('write_permission') or {}
        max_state = permission.get('max_state')
        if max_state not in (None, 'pending', 'valid'):
            raise Rejected('invalid_write_permission')
        if max_state == 'pending' and change != 'new':
            raise Rejected('pending_decision_cannot_' + change)
        source_types = sorted({_ref_kind(ref)[0] for ref in refs})
        row = None
        if change in {'confirm', 'change', 'correct'}:
            if not target:
                raise Rejected('missing_target_assertion')
            row = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?',
                             (self.semantic.scope, target)).fetchone()
            if row is None:
                raise Rejected('unknown_target_assertion')
            if row['subject'] != candidate['subject'] or row['predicate'] != candidate['predicate']:
                raise Rejected('target_identity_mismatch')
        if change == 'confirm':
            if row['object_value'] != candidate['value']:
                raise Rejected('target_value_mismatch')
            status = self.semantic._confirm_in_tx(db, target, refs, source_types,
                                                  require_user_source=True)
            return target, status
        if change == 'correct':
            if candidate['evidence_type'] != 'explicit':
                raise Rejected('correction_requires_explicit_user_source')
            identifier = self.semantic._correct_in_tx(
                db, candidate['subject'], candidate['predicate'], candidate['value'], refs, source_types,
                target_id=target, reason=candidate.get('reason') or 'reflection_correction',
                require_user_source=True, object_kind=candidate.get('object_kind', 'literal'))
            return identifier, 'applied'
        if change == 'change':
            if candidate['evidence_type'] != 'observation':
                raise Rejected('change_requires_observation')
            observed_at = candidate.get('observed_at') or candidate.get('valid_from')
            if not observed_at:
                raise Rejected('change_requires_observed_at')
            identifier = self.semantic._change_in_tx(
                db, candidate['subject'], candidate['predicate'], candidate['value'], refs, source_types,
                target_id=target, reason=candidate.get('reason') or 'reflection_change',
                observed_at=observed_at, object_kind=candidate.get('object_kind', 'literal'))
            return identifier, 'applied'
        if max_state == 'pending':
            same = db.execute(
                'SELECT id,status FROM assertions WHERE scope=? AND subject=? AND predicate=? '
                "AND object_value=? AND status IN ('valid','pending','conflict') LIMIT 1",
                (self.semantic.scope, candidate['subject'], candidate['predicate'],
                 candidate['value'])).fetchone()
            if same is not None:
                # A pending candidate never rewrites an existing fact, conflict group,
                # provenance or validity window. It is a reviewed no-op.
                return same['id'], 'noop_pending'
            identifier = self.semantic._write_assertion(
                db, candidate['subject'], candidate['predicate'], candidate['value'],
                evidence_type=candidate['evidence_type'], source_refs=refs, source_types=source_types,
                started=candidate.get('valid_from') or now(),
                object_kind=candidate.get('object_kind', 'literal'), status='pending')
            return identifier, 'applied'
        status = 'valid' if candidate['evidence_type'] in AUTO_VALID else 'pending'
        identifier = self.semantic._write_assertion(
            db, candidate['subject'], candidate['predicate'], candidate['value'],
            evidence_type=candidate['evidence_type'], source_refs=refs, source_types=source_types,
            started=candidate.get('valid_from') or now(),
            object_kind=candidate.get('object_kind', 'literal'), status=status)
        return identifier, 'applied'

    def _event(self, job_id, kind, detail):
        with self.jobs.db() as db:
            db.execute('INSERT INTO job_events VALUES(?,?,?,?,?,?)',
                       ('jev-' + uuid.uuid4().hex[:12], self.jobs.scope, job_id, kind,
                        json.dumps(detail, ensure_ascii=False), now()))

    def finish(self, job_id, token, state='applied', result=None):
        with self.jobs.db() as db:
            db.execute('BEGIN IMMEDIATE')
            # Finishing a cancelled job still requires the owner/lease, but the
            # cancel flag itself must not block the terminal state.
            self.jobs._fence_row(db, job_id, token, allow_cancel=(state == 'cancelled'))
            if state not in {'applied', 'shadowed', 'yielded', 'conflict', 'fenced', 'rejected',
                             'suppressed', 'cancelled', 'error', 'unknown'}:
                raise ValueError('非法终态')
            db.execute('UPDATE jobs SET state=?,result=?,claim_token=NULL,lease_until=NULL,updated=? WHERE id=?',
                       (state, json.dumps(result or {}, ensure_ascii=False), now(), job_id))
            db.execute('INSERT INTO job_events VALUES(?,?,?,?,?,?)',
                       ('jev-' + uuid.uuid4().hex[:12], self.jobs.scope, job_id, state,
                        json.dumps(result or {}, ensure_ascii=False), now()))
        return self.jobs.job(job_id)

    def reconcile(self, job_id):
        """Read-only: receipt is the final judge of whether a write happened."""
        self._ensure()
        job = self.jobs.job(job_id)
        receipts = []
        with self.semantic.db() as db:
            for write in self.jobs.receipts(job_id):
                row = db.execute('SELECT * FROM reflection_receipts WHERE scope=? AND key=?',
                                 (self.semantic.scope, write['wkey'])).fetchone()
                if row is None:
                    receipts.append({'key': write['wkey'], 'state': 'receipt_missing'})
                elif write['content_hash'] and row['content_hash'] != write['content_hash']:
                    receipts.append({'key': write['wkey'], 'state': 'unknown',
                                     'reason': 'receipt_hash_differs'})
                else:
                    receipts.append({'key': write['wkey'], 'state': 'applied',
                                     'assertion_id': row['assertion_id']})
        return {'job': job_id, 'job_state': job['state'], 'receipts': receipts}
