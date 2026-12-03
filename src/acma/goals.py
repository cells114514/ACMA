"""M4 goal memory: long-lived goals, sub-goals, dependencies and task links.

A goal is a durable intention, not an execution permission. Inferred goals stay
``proposed`` and can never start a task; only an explicit user goal in ``active``
state is launchable, and even then the caller still needs the normal event and
controller path. This module writes only its own SQLite file and never
dispatches a desktop/VM action.
"""
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

SOURCES = ('user', 'inferred')
STATUSES = ('proposed', 'active', 'paused', 'completed', 'abandoned', 'expired')
TERMINAL = {'completed', 'abandoned', 'expired'}
LEDGER_PREFIXES = {'message': 'messages', 'task': 'tasks', 'event': 'events'}


def now():
    return datetime.now(timezone.utc).isoformat()


class GoalMemory:
    def __init__(self, history, *, path=None, owner=None, profile=None, clock=None):
        if clock is not None and not callable(clock):
            raise ValueError('clock 必须是可调用对象')
        self.history = history
        self.path = path or (history.directory / 'goals.sqlite3')
        self.owner = owner or 'local-owner'
        self.profile = profile or 'default'
        self.scope = json.dumps([self.owner, self.profile], ensure_ascii=False)
        self.clock = clock
        self.lock = threading.RLock()
        self._ready = False

    def _now(self):
        value = self.clock() if self.clock else datetime.now(timezone.utc)
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if value.tzinfo is None:
            raise ValueError('时钟必须带时区')
        return value.astimezone(timezone.utc).isoformat()

    def _ensure(self):
        if self._ready:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS goals(
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
                    status TEXT NOT NULL, parent TEXT, depends_on TEXT NOT NULL, completion TEXT NOT NULL,
                    completion_version INTEGER NOT NULL, priority INTEGER NOT NULL, dedupe_key TEXT,
                    source_refs TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                    version INTEGER NOT NULL, reason TEXT, hidden INTEGER NOT NULL DEFAULT 0);
                CREATE UNIQUE INDEX IF NOT EXISTS goal_dedupe ON goals(scope,dedupe_key) WHERE dedupe_key IS NOT NULL;
                CREATE TABLE IF NOT EXISTS goal_tasks(scope TEXT NOT NULL, goal TEXT NOT NULL, task TEXT NOT NULL,
                    created TEXT NOT NULL, PRIMARY KEY(scope,goal,task));
                CREATE TABLE IF NOT EXISTS goal_events(id TEXT PRIMARY KEY, scope TEXT NOT NULL, goal TEXT NOT NULL,
                    kind TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL);''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(goals)')}
            if 'hidden' not in columns:
                db.execute('ALTER TABLE goals ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0')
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

    # ---- validation -----------------------------------------------------
    def _ledger_refs(self, source_refs):
        if not isinstance(source_refs, (list, tuple)) or not 1 <= len(source_refs) <= 20:
            raise ValueError('目标必须引用 1–20 个账本来源（task:/message:/event:）')
        with self.history.db() as db:
            for raw in source_refs:
                if not isinstance(raw, str) or ':' not in raw:
                    raise ValueError('来源引用必须使用账本 ID')
                prefix, rest = raw.split(':', 1)
                if prefix not in LEDGER_PREFIXES or not rest:
                    raise ValueError('来源引用必须使用 task:/message:/event:')
                table = LEDGER_PREFIXES[prefix]
                column = 'seq' if prefix == 'event' else 'id'
                argument = int(rest) if prefix == 'event' and rest.isdigit() else rest
                if db.execute(f'SELECT 1 FROM {table} WHERE {column}=?', (argument,)).fetchone() is None:
                    raise ValueError('来源引用不存在于账本：' + raw)
        return sorted({str(item) for item in source_refs})

    def _goal(self, identifier):
        with self.db() as db:
            row = db.execute('SELECT * FROM goals WHERE scope=? AND id=?', (self.scope, identifier)).fetchone()
            if row is None:
                raise KeyError(identifier)
            tasks = [r['task'] for r in db.execute('SELECT task FROM goal_tasks WHERE scope=? AND goal=? ORDER BY created', (self.scope, identifier))]
            return self._view(row, tasks, db)

    def _view(self, row, tasks=None, db=None):
        item = dict(row)
        item['scope'] = json.loads(row['scope'])
        item['depends_on'] = json.loads(row['depends_on'])
        item['completion'] = json.loads(row['completion'])
        item['source_refs'] = json.loads(row['source_refs'])
        item['tasks'] = tasks or []
        item['launchable'] = self._launchable(db, row) if db is not None else (
            row['source'] == 'user' and row['status'] == 'active' and not row['hidden'])
        return item

    @staticmethod
    def _launchable(db, row):
        if row['source'] != 'user' or row['status'] != 'active' or row['hidden']:
            return False
        for dependency in json.loads(row['depends_on']):
            found = db.execute('SELECT status FROM goals WHERE scope=? AND id=?', (row['scope'], dependency)).fetchone()
            if found is None or found['status'] != 'completed':
                return False
        return True

    # ---- writes ---------------------------------------------------------
    def create(self, title, *, source, source_refs, completion=None, parent=None, depends_on=None,
               priority=0, dedupe_key=None, status=None):
        if source not in SOURCES:
            raise ValueError('source 只能是 user/inferred')
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
            raise ValueError('title 应为1–200字符')
        if type(priority) is not int or not -100 <= priority <= 100:
            raise ValueError('priority 应为 -100–100 的整数')
        refs = self._ledger_refs(source_refs)
        completion = completion or {'kind': 'manual', 'value': ''}
        if not isinstance(completion, dict):
            raise ValueError('completion 必须是对象')
        depends_on = depends_on or []
        if not isinstance(depends_on, list) or len(depends_on) > 20:
            raise ValueError('depends_on 必须是不超过20项的列表')
        with self.db() as db:
            for dependency in depends_on:
                if db.execute('SELECT 1 FROM goals WHERE scope=? AND id=?', (self.scope, dependency)).fetchone() is None:
                    raise ValueError('依赖的目标不存在：' + str(dependency))
            if parent is not None and db.execute('SELECT 1 FROM goals WHERE scope=? AND id=?', (self.scope, parent)).fetchone() is None:
                raise ValueError('父目标不存在：' + str(parent))
            if dedupe_key is not None:
                if not isinstance(dedupe_key, str) or len(dedupe_key) > 200:
                    raise ValueError('dedupe_key 应为1–200字符')
                existing = db.execute('SELECT * FROM goals WHERE scope=? AND dedupe_key=?', (self.scope, dedupe_key)).fetchone()
                if existing is not None:
                    return {'inserted': False, 'goal': self._goal(existing['id'])}
            state = status or ('active' if source == 'user' else 'proposed')
            if state not in STATUSES:
                raise ValueError('未知目标状态')
            if source == 'inferred' and state != 'proposed':
                raise ValueError('推断目标只能是 proposed；要变成可启动目标必须先由用户确认')
            identifier = 'goal-' + uuid.uuid4().hex[:20]
            stamp = self._now()
            db.execute('INSERT INTO goals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (identifier, self.scope, title.strip(), source, state, parent,
                        json.dumps(depends_on), json.dumps(completion), 1, priority, dedupe_key,
                        json.dumps(refs), stamp, stamp, 1, None, 0))
            db.execute('INSERT INTO goal_events VALUES(?,?,?,?,?,?)',
                       ('gev-' + uuid.uuid4().hex[:12], self.scope, identifier, 'created',
                        json.dumps({'source': source, 'status': state}), stamp))
        return {'inserted': True, 'goal': self._goal(identifier)}

    def update(self, identifier, *, expected_version, title=None, priority=None, completion=None,
               status=None, reason=None, source_refs=None):
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError('expected_version 必须为正整数')
        if status is not None and status not in STATUSES:
            raise ValueError('未知目标状态')
        with self.db() as db:
            row = db.execute('SELECT * FROM goals WHERE scope=? AND id=?', (self.scope, identifier)).fetchone()
            if row is None:
                raise KeyError(identifier)
            if row['version'] != expected_version:
                raise ValueError('目标版本已变化，请刷新后重试')
            changes = {}
            if title is not None:
                if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
                    raise ValueError('title 应为1–200字符')
                changes['title'] = title.strip()
            if priority is not None:
                if type(priority) is not int or not -100 <= priority <= 100:
                    raise ValueError('priority 应为 -100–100 的整数')
                changes['priority'] = priority
            if completion is not None:
                if not isinstance(completion, dict):
                    raise ValueError('completion 必须是对象')
                changes['completion'] = json.dumps(completion)
                changes['completion_version'] = row['completion_version'] + 1
            if source_refs is not None:
                changes['source_refs'] = json.dumps(self._ledger_refs(source_refs))
            if status is not None:
                changes['status'] = status
            changes['version'] = expected_version + 1
            changes['updated'] = self._now()
            changes['reason'] = reason
            assignments = ','.join(name + '=?' for name in changes)
            db.execute(f'UPDATE goals SET {assignments} WHERE scope=? AND id=?', (*changes.values(), self.scope, identifier))
            db.execute('INSERT INTO goal_events VALUES(?,?,?,?,?,?)',
                       ('gev-' + uuid.uuid4().hex[:12], self.scope, identifier, 'updated',
                        json.dumps({k: v for k, v in changes.items() if k != 'updated'}, ensure_ascii=False), changes['updated']))
        return self._goal(identifier)

    def link_task(self, identifier, task_id):
        if not isinstance(task_id, str) or not task_id:
            raise ValueError('task_id 必填')
        with self.history.db() as db:
            if db.execute('SELECT 1 FROM tasks WHERE id=?', (task_id,)).fetchone() is None:
                raise ValueError('任务不存在：' + task_id)
        with self.db() as db:
            if db.execute('SELECT 1 FROM goals WHERE scope=? AND id=?', (self.scope, identifier)).fetchone() is None:
                raise KeyError(identifier)
            cursor = db.execute('INSERT OR IGNORE INTO goal_tasks VALUES(?,?,?,?)',
                                (self.scope, identifier, task_id, self._now()))
        return {'linked': bool(cursor.rowcount), 'goal': self._goal(identifier)}

    def unlink_task(self, identifier, task_id):
        with self.db() as db:
            cursor = db.execute('DELETE FROM goal_tasks WHERE scope=? AND goal=? AND task=?', (self.scope, identifier, task_id))
        return {'unlinked': bool(cursor.rowcount), 'goal': self._goal(identifier)}

    # ---- read paths -----------------------------------------------------
    def goals(self, *, status=None, source=None, include_hidden=False, limit=100):
        if status is not None and status not in STATUSES:
            raise ValueError('未知目标状态')
        if source is not None and source not in SOURCES:
            raise ValueError('source 只能是 user/inferred')
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('limit 必须是 1–200 的整数')
        clauses = ['scope=?']
        arguments = [self.scope]
        if status is not None:
            clauses.append('status=?'); arguments.append(status)
        if source is not None:
            clauses.append('source=?'); arguments.append(source)
        if not include_hidden:
            clauses.append('hidden=0')
        with self.db() as db:
            rows = db.execute('SELECT * FROM goals WHERE ' + ' AND '.join(clauses) +
                              ' ORDER BY priority DESC,updated DESC LIMIT ?', (*arguments, limit + 1)).fetchall()
            truncated = len(rows) > limit
            rows = rows[:limit]
            views = []
            for row in rows:
                tasks = [r['task'] for r in db.execute('SELECT task FROM goal_tasks WHERE scope=? AND goal=?', (self.scope, row['id']))]
                views.append(self._view(row, tasks, db))
        return {'status': 'ready' if rows else 'empty', 'goals': views,
                'truncated_by_limit': truncated, 'limit': limit, 'readonly': True, 'memory_only': True,
                'execution_authority': False}

    def tree(self):
        listing = self.goals(limit=200)['goals']
        by_parent = {}
        for goal in listing:
            by_parent.setdefault(goal['parent'], []).append(goal)
        def node(goal):
            return {**goal, 'children': [node(child) for child in by_parent.get(goal['id'], [])]}
        return {'roots': [node(goal) for goal in by_parent.get(None, [])], 'readonly': True,
                'execution_authority': False}

    def may_start_task(self, identifier):
        """Inferred/proposed/terminal goals never start work; no task is created here."""
        goal = self._goal(identifier)
        if goal['hidden']:
            return {'allowed': False, 'reason': 'hidden_goal'}
        if goal['source'] != 'user':
            return {'allowed': False, 'reason': 'inferred_goal_requires_user_confirmation',
                    'instruction': '推断出的目标不是用户授权；确认后才可能成为用户目标。'}
        if goal['status'] != 'active':
            return {'allowed': False, 'reason': 'goal_not_active'}
        for dependency in goal['depends_on']:
            try:
                parent = self._goal(dependency)
            except KeyError:
                return {'allowed': False, 'reason': 'dependency_missing'}
            if parent['status'] != 'completed':
                return {'allowed': False, 'reason': 'dependency_incomplete', 'dependency': dependency,
                        'launchable': goal['launchable']}
        return {'allowed': True, 'reason': 'user_active_goal',
                'instruction': '目标允许启动仍是意图层面；实际执行还要经过既有事件入口与控制器规则。'}

    def progress(self, identifier, task_states=None):
        goal = self._goal(identifier)
        states = task_states or {}
        linked = [{'task': task, 'state': states.get(task, 'unknown')} for task in goal['tasks']]
        done = sum(1 for item in linked if item['state'] in {'verified', 'answered'})
        return {'goal': identifier, 'tasks': linked, 'completed_tasks': done,
                'total_tasks': len(linked), 'completion': goal['completion'],
                'completion_version': goal['completion_version'], 'status': goal['status'],
                'readonly': True}
