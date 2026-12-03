"""Console-authenticated admin facade and reflection settings routes.

The read-only views intentionally never create, migrate or checkpoint a memory
database. They are separate from the writer objects so an ``off`` console can
still inspect existing memory without enabling reflection or background writes.
"""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException

from .memory_admin import LAYERS, ref_matches
from .memory_admin_api import create_memory_admin_router
from .memory_pipeline import JOB_SUMMARY_STATES, summarize_usage_rows

RECEIPT_FIELDS = ('wkey', 'state', 'content_hash', 'fencing_token', 'created')


def _ro(path):
    uri = 'file:%s?mode=ro' % quote(Path(path).resolve().as_posix(), safe='/:')
    conn = sqlite3.connect(uri, uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _readonly(path):
    """Open a normal read-only SQLite connection.

    Immutability is never used: a writer can commit between opening the reader
    and its first query. ``mode=ro`` preserves SQLite's read-lock semantics and
    sees committed WAL frames. SQLite may create its normal sidecars on a clean
    WAL database; that is recorded as normal SQLite behavior, never worked
    around by deleting sidecars.
    """
    conn = _ro(path)
    try:
        yield conn
    finally:
        conn.close()


def _columns(db, table):
    try:
        return {row[1] for row in db.execute('PRAGMA table_info("%s")' % table)}
    except sqlite3.DatabaseError:
        return set()


def _refs(value):
    try:
        value = json.loads(value or '[]')
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _error(prefix, error):
    return '%s: %s' % (prefix, type(error).__name__ + ': ' + str(error)[:120])


class _SemanticRead:
    def __init__(self, runtime):
        self.runtime = runtime
        self.path = runtime.history.directory / 'semantic.sqlite3'
        self.scope = json.dumps([runtime.owner, runtime.profile], ensure_ascii=False)

    @contextmanager
    def db(self):
        if self.path.is_file():
            conn = _ro(self.path)
            try:
                yield conn
            finally:
                conn.close()
        else:
            conn = sqlite3.connect(':memory:')
            conn.row_factory = sqlite3.Row
            conn.executescript('''CREATE TABLE assertions(id TEXT,scope TEXT,subject TEXT,predicate TEXT,
                object_kind TEXT,object_value TEXT,evidence_type TEXT,status TEXT,recorded_at TEXT,
                valid_from TEXT,valid_to TEXT,source_refs TEXT,content_hash TEXT,supersedes TEXT,
                reason TEXT,updated_at TEXT,source_types TEXT,sources_verified INTEGER);
                CREATE TABLE entities(id TEXT,scope TEXT,type TEXT,name TEXT,status TEXT,created TEXT,merged_into TEXT);''')
            try:
                yield conn
            finally:
                conn.close()

    def assertion(self, identifier):
        if not self.path.is_file():
            raise KeyError(identifier)
        with self.db() as db:
            row = db.execute('SELECT * FROM assertions WHERE scope=? AND id=?',
                             (self.scope, identifier)).fetchone()
        if row is None:
            raise KeyError(identifier)
        value = dict(row)
        value['source_refs'] = _refs(value['source_refs'])
        value['source_types'] = _refs(value['source_types'])
        return value

    def entity(self, identifier):
        with self.db() as db:
            row = db.execute('SELECT * FROM entities WHERE scope=? AND id=?',
                             (self.scope, identifier)).fetchone()
        if row is None:
            raise KeyError(identifier)
        return dict(row)

    def search(self, query, states=('valid',), limit=3):
        with self.db() as db:
            rows = db.execute('SELECT * FROM assertions WHERE scope=? AND object_value LIKE ? LIMIT ?',
                              (self.scope, '%' + query + '%', limit)).fetchall()
        return [dict(row) for row in rows]

    def __getattr__(self, name):
        return getattr(self.runtime.resources()['semantic'], name)


class _AdminRead:
    def __init__(self, runtime):
        self.runtime = runtime

    @property
    def scope(self):
        return json.dumps([self.runtime.owner, self.runtime.profile], ensure_ascii=False)

    def _path(self):
        return self.runtime.history.directory / 'memory-admin.sqlite3'

    def hidden(self, layer=None):
        if layer is not None and layer not in LAYERS:
            raise ValueError('未知层')
        if not self._path().is_file():
            return []
        clauses = ['scope=?']
        arguments = [self.scope]
        if layer is not None:
            clauses.append('layer=?')
            arguments.append(layer)
        with _readonly(self._path()) as db:
            if 'hidden' not in {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}:
                return []
            rows = db.execute('SELECT * FROM hidden WHERE ' + ' AND '.join(clauses) +
                              ' ORDER BY created', arguments).fetchall()
        return [dict(row) for row in rows]

    def is_hidden(self, identifier, layer):
        return any(item['memory_id'] == identifier and item['layer'] == layer
                   for item in self.hidden(layer))

    def audit(self, identifier=None, limit=50):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('limit 必须是 1–200 的整数')
        if not self._path().is_file():
            return []
        clauses = ['scope=?']
        arguments = [self.scope]
        if identifier is not None:
            clauses.append('memory_id=?')
            arguments.append(identifier)
        with _readonly(self._path()) as db:
            if 'audit' not in {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}:
                return []
            rows = db.execute('SELECT * FROM audit WHERE ' + ' AND '.join(clauses) +
                              ' ORDER BY at DESC LIMIT ?', (*arguments, limit)).fetchall()
        return [dict(row) for row in rows]

    def dependencies(self, identifier):
        """Read-only dependency trace; unavailable layers are named explicitly."""
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError('memory_id 必填')
        identifier = identifier.strip()
        found = []
        unavailable = []

        admin_path = self._path()
        if admin_path.is_file():
            try:
                with _readonly(admin_path) as db:
                    if 'audit' in {row[0] for row in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'")}:
                        rows = db.execute('SELECT * FROM audit WHERE scope=? AND memory_id=? '
                                          'ORDER BY at', (self.scope, identifier)).fetchall()
                        found.extend({'layer': 'admin', 'ref': row['memory_id'], 'kind': 'audit',
                                      'detail': row['mode']} for row in rows)
                    else:
                        unavailable.append({'layer': 'admin',
                                            'reason': 'audit_table_missing'})
            except sqlite3.Error as error:
                unavailable.append({'layer': 'admin', 'reason': _error('admin_read_failed', error)})

        semantic_path = self.runtime.history.directory / 'semantic.sqlite3'
        if semantic_path.is_file():
            try:
                with _readonly(semantic_path) as db:
                    tables = {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    if {'assertions', 'aliases'} <= tables:
                        relations = {row[0] for row in db.execute(
                            'SELECT entity_id FROM aliases WHERE scope=? AND text IN '
                            '(SELECT text FROM aliases WHERE scope=? AND entity_id=?)',
                            (self.scope, self.scope, identifier))}
                        rows = db.execute(
                            'SELECT id,subject,object_kind,object_value,source_refs,supersedes,status '
                            'FROM assertions WHERE scope=?', (self.scope,)).fetchall()
                        for row in rows:
                            related = (ref_matches(_refs(row['source_refs']), identifier)
                                       or row['supersedes'] == identifier
                                       or row['subject'] == identifier
                                       or (row['object_kind'] == 'entity'
                                           and row['object_value'] == identifier)
                                       or row['object_value'] in relations)
                            if related:
                                found.append({'layer': 'semantic', 'ref': row['id'],
                                              'kind': 'assertion', 'status': row['status']})
                    else:
                        unavailable.append({'layer': 'semantic',
                                            'reason': 'semantic_schema_missing'})
            except sqlite3.Error as error:
                unavailable.append({'layer': 'semantic',
                                    'reason': _error('semantic_read_failed', error)})

        # This read-only facade is not bound to WorldState/GoalMemory. Saying
        # "unavailable" is honest; returning an empty list would fake a clean
        # dependency check and must never gate a delete decision.
        unavailable.extend([
            {'layer': 'world', 'reason': 'world_state_not_bound'},
            {'layer': 'goal', 'reason': 'goal_memory_not_bound'},
        ])
        return {'memory_id': identifier, 'dependents': found, 'count': len(found),
                'readonly': True, 'complete': not unavailable, 'unavailable': unavailable}

    def _history(self):
        knowledge = getattr(self.runtime.history, '_knowledge', None)
        try:
            if knowledge is not None:
                path = Path(knowledge.path)
                enabled = bool(knowledge.enabled)
            else:
                from .knowledge import memory_config
                config = memory_config(self.runtime.history)
                path = Path(config.get('database') or
                            (self.runtime.history.directory / 'knowledge.sqlite3'))
                enabled = bool(config.get('enabled'))
        except Exception as error:  # noqa: BLE001 - report, never fail the panel
            return {'status': 'unavailable', 'available': False,
                    'reason': _error('knowledge_config_failed', error)}
        if not path.is_file():
            return {'status': 'disabled', 'available': False}
        try:
            with _readonly(path) as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                sources = (db.execute('SELECT count(*) FROM sources WHERE scope=?',
                                      (self.scope,)).fetchone()[0]
                           if 'sources' in tables else 0)
                chunks = (db.execute('SELECT count(*) FROM chunks WHERE scope=?',
                                     (self.scope,)).fetchone()[0]
                          if 'chunks' in tables else 0)
            return {'status': 'ready' if enabled else 'disabled', 'available': True,
                    'sources': sources, 'chunks': chunks}
        except sqlite3.Error as error:
            return {'status': 'unavailable', 'available': False,
                    'reason': _error('knowledge_read_failed', error)}

    def _semantic(self):
        path = self.runtime.history.directory / 'semantic.sqlite3'
        if not path.is_file():
            return {'status': 'disabled', 'available': False, 'entities': 0,
                    'assertions': 0, 'by_status': {}}
        try:
            with _readonly(path) as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                entities = (db.execute('SELECT count(*) FROM entities WHERE scope=?',
                                       (self.scope,)).fetchone()[0]
                            if 'entities' in tables else 0)
                assertions = (db.execute('SELECT count(*) FROM assertions WHERE scope=?',
                                         (self.scope,)).fetchone()[0]
                              if 'assertions' in tables else 0)
                by_status = ({row[0]: row[1] for row in db.execute(
                    'SELECT status,count(*) FROM assertions WHERE scope=? GROUP BY status',
                    (self.scope,))} if 'assertions' in tables else {})
            return {'status': 'ready', 'available': True, 'entities': entities,
                    'assertions': assertions, 'by_status': by_status}
        except sqlite3.Error as error:
            return {'status': 'unavailable', 'available': False,
                    'reason': _error('semantic_read_failed', error)}

    def inventory(self):
        hidden = self.hidden()
        layers = {'history': self._history(), 'semantic': self._semantic(),
                  'world': {'status': 'unavailable', 'available': False,
                            'reason': 'world_state_not_bound'},
                  'goal': {'status': 'unavailable', 'available': False,
                           'reason': 'goal_memory_not_bound'},
                  'hidden': hidden}
        return {'scope': [self.runtime.owner, self.runtime.profile], 'layers': layers,
                'hidden': hidden, 'readonly': True}

    def __getattr__(self, name):
        return getattr(self.runtime.resources()['admin'], name)


class _JobsRead:
    def __init__(self, runtime):
        self.runtime = runtime
        self.scope = json.dumps([runtime.owner, runtime.profile], ensure_ascii=False)
        self.path = runtime.history.directory / 'memory-jobs.sqlite3'

    @contextmanager
    def db(self):
        if self.path.is_file():
            conn = _ro(self.path)
            try:
                yield conn
            finally:
                conn.close()
        else:
            conn = sqlite3.connect(':memory:')
            conn.row_factory = sqlite3.Row
            conn.executescript('''CREATE TABLE jobs(id TEXT,scope TEXT,state TEXT); CREATE TABLE job_events(id TEXT);
                CREATE TABLE job_writes(scope TEXT,job TEXT); CREATE TABLE reflection_usage(scope TEXT,usage_known INTEGER,
                model_calls INTEGER,input_tokens INTEGER,output_tokens INTEGER,cache_hit_tokens INTEGER,seconds REAL);
                CREATE TABLE reflection_inflight(id TEXT,scope TEXT,job TEXT,state TEXT,model TEXT,started TEXT,deadline TEXT);''')
            try:
                yield conn
            finally:
                conn.close()

    def jobs(self, state=None, limit=50):
        if not self.path.is_file():
            return []
        with self.db() as db:
            if state:
                rows = db.execute('SELECT * FROM jobs WHERE scope=? AND state=? LIMIT ?',
                                  (self.scope, state, limit)).fetchall()
            else:
                rows = db.execute('SELECT * FROM jobs WHERE scope=? LIMIT ?',
                                  (self.scope, limit)).fetchall()
        return [dict(row) for row in rows]

    def counts(self):
        """Full per-state counts for the status panel, without a row cap.

        A missing database or table means "nothing persisted", not a migrated
        or newly created store; this view never calls ``_ensure``.
        """
        if not self.path.is_file():
            return {}
        with self.db() as db:
            if not _columns(db, 'jobs'):
                return {}
            rows = db.execute('SELECT state,count(*) FROM jobs WHERE scope=? GROUP BY state',
                              (self.scope,)).fetchall()
        value = {state: 0 for state in JOB_SUMMARY_STATES}
        for state, count in rows:
            if state in value:
                value[state] = count
        return value

    def inflight(self):
        """All persisted in-flight requests, in the producer's ordering.

        ``ReflectionRuntime.status`` previously exposed only live registry rows;
        after a restart the registry is not initialized, so this read-only view
        supplies the same rows from the jobs database. It returns every state
        (the ``/unknown`` route filters running/unknown) and never creates the
        table or database.
        """
        if not self.path.is_file():
            return []
        with self.db() as db:
            if not _columns(db, 'reflection_inflight'):
                return []
            rows = db.execute('SELECT * FROM reflection_inflight WHERE scope=? ORDER BY started',
                              (self.scope,)).fetchall()
        return [dict(row) for row in rows]

    def job(self, identifier):
        if not self.path.is_file():
            raise KeyError(identifier)
        with self.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE scope=? AND id=?',
                             (self.scope, identifier)).fetchone()
        if row is None:
            raise KeyError(identifier)
        return dict(row)

    def receipts(self, identifier):
        """Per-write receipts only, matching ReflectionWorker.receipts()."""
        if not self.path.is_file():
            return []
        with self.db() as db:
            columns = _columns(db, 'job_writes')
            if 'wkey' not in columns:
                return []
            selected = [name for name in RECEIPT_FIELDS if name in columns]
            order = 'created' if 'created' in columns else 'rowid'
            rows = db.execute('SELECT ' + ','.join(selected) +
                              ' FROM job_writes WHERE scope=? AND job=? ORDER BY ' + order,
                              (self.scope, identifier)).fetchall()
        items = []
        for row in rows:
            value = dict(row)
            items.append({name: value.get(name) for name in RECEIPT_FIELDS})
        return items

    def events(self, identifier):
        """Job lifecycle events; events never substitute for write receipts."""
        if not self.path.is_file():
            return []
        with self.db() as db:
            columns = _columns(db, 'job_events')
            if not columns:
                return []
            order = 'at' if 'at' in columns else 'rowid'
            rows = db.execute('SELECT * FROM job_events WHERE scope=? AND job=? ORDER BY ' + order,
                              (self.scope, identifier)).fetchall()
        return [dict(row) for row in rows]

    def __getattr__(self, name):
        return getattr(self.runtime.resources()['jobs'], name)


class _MeterRead:
    def __init__(self, runtime):
        self.jobs = _JobsRead(runtime)

    def summary(self):
        if not self.jobs.path.is_file():
            return summarize_usage_rows([])
        with self.jobs.db() as db:
            columns = _columns(db, 'reflection_usage')
            if 'usage_known' not in columns:
                return summarize_usage_rows([])

            def field(name):
                return name if name in columns else 'NULL'

            rows = db.execute(
                'SELECT usage_known,count(*),coalesce(sum(%s),0),coalesce(sum(%s),0),'
                'coalesce(sum(%s),0),coalesce(sum(%s),0),coalesce(sum(%s),0) '
                'FROM reflection_usage WHERE scope=? GROUP BY usage_known' % (
                    field('model_calls'), field('input_tokens'), field('output_tokens'),
                    field('cache_hit_tokens'), field('seconds')),
                (self.jobs.scope,)).fetchall()
        return summarize_usage_rows(rows)


class _SettingsProxy:
    def __init__(self, console):
        self.console = console

    @property
    def enabled(self):
        return self.console.reflection.settings.enabled

    @property
    def mode(self):
        return self.console.reflection.settings.mode

    @property
    def value(self):
        return self.console.reflection.settings.value


def create_memory_admin_console_router(console):
    runtime = console.reflection
    router = create_memory_admin_router(history=console.history, semantic=_SemanticRead(runtime),
                                        jobs=_JobsRead(runtime), admin=_AdminRead(runtime),
                                        meter=_MeterRead(runtime), settings=_SettingsProxy(console))
    _attach_goal_confirmation(console, router)
    return router


def _attach_goal_confirmation(console, router):
    """默认关闭的“确认长期目标”入口。

    安全边界：
    - 开关 `memory_goal_confirm_enabled` 默认 false；关闭时不建库、不读写目标存储；
    - 只接受当前代、`task_routes.source_message_id` 精确绑定的 **role=user** 持久消息；
    - scope 只来自服务端 memory_config（owner/profile），不接受请求体声明；
    - 幂等键为 request_id：同键同内容 → 复用；同键异内容 → 409；并发由唯一索引兜底；
    - 绝不创建 task/run/wake，也不改变任何执行授权。
    """
    from .goals import GoalMemory
    from .knowledge import memory_config

    def _bounded(value, name, limit):
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise HTTPException(422, '%s 非法' % name)
        return value.strip()

    @router.post('/memory/goals/confirm')
    def confirm_goal(body: dict):
        if body.get('confirm') is not True:
            raise HTTPException(422, '需要显式 confirm=true')
        message_id = _bounded(body.get('source_message_id'), 'source_message_id', 80)
        request_id = _bounded(body.get('request_id'), 'request_id', 80)
        title = _bounded(body.get('title'), 'title', 200)
        history = console.history
        # 整段（重读设置/代际 → 来源证据 → scope 门 → 目标写入/幂等判定）都在
        # Console 锁内串行；这只是同一 Console 的锁串行，不声称跨库 SQLite 原子。
        with console.lock:
            try:
                enabled = console.history.setting('memory_goal_confirm_enabled', False)
            except Exception:
                enabled = False
            if enabled is not True:
                raise HTTPException(403, '长期目标确认未启用')
            generation = str(history.conversation_id)
            with history.db() as db:      # 只读证据；退出 with 即结束该 SQLite 事务
                message = db.execute('SELECT id,task_id,role FROM messages WHERE id=?',
                                     (message_id,)).fetchone()
                if message is None or message['role'] != 'user':
                    raise HTTPException(409, '来源必须是本机持久用户消息')
                task_id = message['task_id']
                route = db.execute('SELECT generation,source_message_id,state,channel,event_id,'
                                   'interaction_id FROM task_routes WHERE task_id=?',
                                   (task_id,)).fetchone()
                if route is None:
                    raise HTTPException(409, '来源任务没有路由记录')
                if str(route['generation']) != generation:
                    raise HTTPException(409, '来源消息不属于当前代')
                if route['source_message_id'] != message_id:
                    raise HTTPException(409, '来源消息不是该任务的原始用户输入')
                if str(route['channel']) != 'web_gui':
                    raise HTTPException(409, '来源入口不是本机网页控制台')
                bound = db.execute('SELECT generation,type,task_id,source,payload '
                                   'FROM event_inbox WHERE id=?', (route['event_id'],)).fetchone()
                interaction = None
                if bound is not None:
                    try:
                        interaction = json.loads(bound['payload'] or '{}').get('interaction_id')
                    except (TypeError, ValueError):
                        interaction = None
                if (bound is None or bound['type'] != 'web.message'
                        or bound['source'] != 'web_gui'
                        or str(bound['generation']) != generation
                        or str(bound['task_id']) != str(task_id)
                        or not interaction
                        or str(interaction) != str(route['interaction_id'])):
                    raise HTTPException(409, '来源事件与该任务/代/交互不匹配')
                if db.execute('SELECT 1 FROM tasks WHERE id=?', (task_id,)).fetchone() is None:
                    raise HTTPException(409, '来源任务不存在')
            config = memory_config(history) or {}
            owner = config.get('owner_id', 'local-owner')
            profile = config.get('profile_id', 'default')
            # 任务/消息没有持久化 profile 绑定：无法证明归属时只接受默认 scope。
            if (owner, profile) != ('local-owner', 'default'):
                raise HTTPException(409, '当前记忆 scope 无法证明来源归属，拒绝确认')
            goals = GoalMemory(history, owner=owner, profile=profile)
            payload_title = title
            source_refs = ['message:' + message_id]
            try:
                saved = goals.create(payload_title, source='user', source_refs=source_refs,
                                     dedupe_key=request_id)
            except sqlite3.IntegrityError:
                saved = goals.create(payload_title, source='user', source_refs=source_refs,
                                     dedupe_key=request_id)
            goal = saved.get('goal') or {}
            if not saved.get('inserted', True):
                if (goal.get('title') != payload_title
                        or list(goal.get('source_refs') or []) != source_refs):
                    raise HTTPException(409, '同一请求已确认过不同的目标内容')
        return {'goal_id': goal.get('id'), 'created': bool(saved.get('inserted')),
                'scope': {'owner': owner, 'profile': profile},
                'source_refs': source_refs, 'launchable': bool(goal.get('launchable')),
                'note': '确认只记录长期目标；不创建任务、不唤醒、不授予执行权限'}


def create_memory_console_router(console):
    router = APIRouter(prefix='/api/memory/reflection')

    @router.get('')
    def status():
        return console.reflection.status()

    @router.post('')
    def configure(body: dict):
        current = dict(console.reflection.settings.value)
        for key in ('mode', 'reasoning_effort', 'timeout_seconds', 'inflight_limit',
                    'max_candidates'):
            if key in body:
                current[key] = body[key]
        current['enabled'] = current.get('mode') in {'shadow', 'apply'}
        try:
            settings = console.reflection.configure(current)
        except (ValueError, TypeError) as error:
            raise HTTPException(422, str(error))
        return {'enabled': settings.enabled, 'mode': settings.mode, 'settings': settings.value}

    @router.get('/unknown')
    def unknown():
        rows = console.reflection.status()['inflight']
        return {'items': [row for row in rows if row['state'] in {'running', 'unknown'}],
                'automatic_reconcile': False}

    @router.post('/unknown/{identifier}/reconcile')
    def reconcile(identifier: str, body: dict):
        try:
            return console.reflection.reconcile_unknown(identifier, body.get('reason'))
        except KeyError:
            raise HTTPException(404, '请求不存在')
        except ValueError as error:
            raise HTTPException(422, str(error))

    @router.get('/jobs')
    def jobs():
        return {'items': _JobsRead(console.reflection).jobs(limit=100), 'readonly': True}

    return router
