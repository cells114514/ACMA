"""M6 memory administration: inventory, dependency trace, hide/forget/delete.

Deletion is intentionally narrow: ``hide`` keeps everything, ``forget_index``
adds a tombstone or retires a derived row, and ``delete`` requires an explicit
confirmation plus a dependency check. A production deletion is never the
default rollback path; callers must pass ``confirm=True`` and a reason.
"""
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

MODES = ('hide', 'forget_index', 'delete')
LAYERS = ('history', 'semantic', 'world', 'goal')


def now():
    return datetime.now(timezone.utc).isoformat()


def _ref_parts(ref):
    if not isinstance(ref, str) or ':' not in ref:
        return None, ref
    prefix, _, value = ref.partition(':')
    return prefix, value


def ref_matches(refs, target):
    """Exact reference match shared by the admin writer and the read-only view."""
    for ref in refs:
        if ref == target:
            return True
        prefix, value = _ref_parts(ref)
        if prefix in {'task', 'message', 'event', 'artifact', 'tool', 'source'} and value == target:
            return True
    return False


class MemoryAdmin:
    def __init__(self, history, *, path=None, semantic=None, world=None, goals=None, owner=None,
                 profile=None, knowledge=None):
        self.history = history
        self._knowledge = knowledge
        self.path = path or (history.directory / 'memory-admin.sqlite3')
        self.scope = json.dumps([owner or 'local-owner', profile or 'default'], ensure_ascii=False)
        self._semantic = semantic
        self._world = world
        self._goals = goals
        self.lock = threading.RLock()
        self._ready = False

    def _ensure(self):
        if self._ready:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS hidden(scope TEXT NOT NULL, memory_id TEXT NOT NULL, layer TEXT NOT NULL,
                    reason TEXT NOT NULL, created TEXT NOT NULL, PRIMARY KEY(scope,memory_id,layer));
                CREATE TABLE IF NOT EXISTS audit(id TEXT PRIMARY KEY, scope TEXT NOT NULL, memory_id TEXT NOT NULL,
                    layer TEXT NOT NULL, mode TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS suppressed(scope TEXT NOT NULL, layer TEXT NOT NULL, skey TEXT NOT NULL,
                    reason TEXT NOT NULL, created TEXT NOT NULL, PRIMARY KEY(scope,layer,skey));''')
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

    # ---- layer access ---------------------------------------------------
    def _semantic_api(self):
        if self._semantic is not None:
            return self._semantic
        if not hasattr(self, '_semantic_lazy'):
            from .semantic import SemanticMemory
            knowledge = self.history.knowledge()
            self._semantic_lazy = SemanticMemory(self.history, owner=knowledge.config.get('owner_id', 'local-owner'),
                                                 profile=knowledge.config.get('profile_id', 'default'))
        return self._semantic_lazy

    def _semantic_available(self):
        return self._semantic is not None or (self.history.directory / 'semantic.sqlite3').exists()

    def hidden(self, layer=None):
        clauses = ['scope=?']; arguments = [self.scope]
        if layer is not None:
            if layer not in LAYERS:
                raise ValueError('未知层')
            clauses.append('layer=?'); arguments.append(layer)
        with self.db() as db:
            rows = db.execute('SELECT * FROM hidden WHERE ' + ' AND '.join(clauses) + ' ORDER BY created', arguments).fetchall()
        return [dict(row) for row in rows]

    def is_hidden(self, memory_id, layer):
        with self.db() as db:
            return db.execute('SELECT 1 FROM hidden WHERE scope=? AND memory_id=? AND layer=?',
                              (self.scope, memory_id, layer)).fetchone() is not None

    def inventory(self):
        data = {'history': {}, 'semantic': {}, 'world': {}, 'goal': {}, 'hidden': self.hidden()}
        knowledge = self._knowledge
        try:
            if knowledge is None:
                knowledge = self.history.knowledge()
        except Exception as error:  # noqa: BLE001 - unavailable index must not crash the panel
            knowledge = None
            data['history'] = {'status': 'unavailable',
                               'reason': type(error).__name__ + ': ' + str(error)[:120]}
        if knowledge is not None and knowledge.enabled:
            status = knowledge.status()
            data['history'] = {'sources': status.get('sources'), 'chunks': status.get('chunks'),
                               'index_complete': status.get('index_complete'), 'status': status.get('status')}
        elif knowledge is not None:
            data['history'] = {'status': 'disabled'}
        if self._semantic_available():
            semantic = self._semantic_api()
            with semantic.db() as db:
                counts = {row[0]: row[1] for row in db.execute('SELECT status,count(*) FROM assertions WHERE scope=? GROUP BY status', (semantic.scope,))}
            data['semantic'] = {'assertions': counts, 'available': True}
        else:
            data['semantic'] = {'available': False}
        if self._world is not None:
            with self._world.db() as db:
                data['world'] = {'observations': db.execute('SELECT count(*) FROM observations WHERE scope=?', (self._world.scope,)).fetchone()[0],
                                 'invalidations': db.execute('SELECT count(*) FROM invalidations WHERE scope=?', (self._world.scope,)).fetchone()[0]}
        else:
            data['world'] = {'available': False}
        if self._goals is not None:
            listing = self._goals.goals(include_hidden=True, limit=200)['goals']
            data['goal'] = {'total': len(listing), 'by_status': {status: sum(1 for goal in listing if goal['status'] == status)
                                                                  for status in {goal['status'] for goal in listing}}}
        else:
            data['goal'] = {'available': False}
        return {'scope': json.loads(self.scope), 'layers': data, 'readonly': True}

    # ---- dependency trace ----------------------------------------------
    def dependencies(self, memory_id):
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError('memory_id 必填')
        identifier = memory_id.strip()
        found = []
        with self.db() as db:
            rows = db.execute('SELECT * FROM audit WHERE scope=? AND memory_id=? ORDER BY at', (self.scope, identifier)).fetchall()
        found.extend({'layer': 'admin', 'ref': row['memory_id'], 'kind': 'audit', 'detail': row['mode']} for row in rows)
        semantic = self._semantic_api() if self._semantic_available() else None
        if semantic is not None:
            with semantic.db() as db:
                relations = {row[0] for row in db.execute('SELECT entity_id FROM aliases WHERE scope=? AND text IN (SELECT text FROM aliases WHERE scope=? AND entity_id=?)',
                                                          (semantic.scope, semantic.scope, identifier))}
                for row in db.execute('SELECT id,subject,object_kind,object_value,source_refs,supersedes,status FROM assertions WHERE scope=?', (semantic.scope,)):
                    refs = json.loads(row['source_refs'])
                    related = (self._ref_matches(refs, identifier) or row['supersedes'] == identifier
                               or row['subject'] == identifier
                               or (row['object_kind'] == 'entity' and row['object_value'] == identifier)
                               or row['object_value'] in relations)
                    if related:
                        found.append({'layer': 'semantic', 'ref': row['id'], 'kind': 'assertion', 'status': row['status']})
        if self._world is not None:
            with self._world.db() as db:
                for row in db.execute('SELECT id,source_refs FROM observations WHERE scope=?', (self._world.scope,)):
                    if self._ref_matches(json.loads(row['source_refs']), identifier):
                        found.append({'layer': 'world', 'ref': row['id'], 'kind': 'observation'})
        if self._goals is not None:
            with self._goals.db() as db:
                for row in db.execute('SELECT id,parent,depends_on,source_refs FROM goals WHERE scope=?', (self._goals.scope,)):
                    if (self._ref_matches(json.loads(row['source_refs']), identifier)
                            or row['parent'] == identifier
                            or identifier in json.loads(row['depends_on'])):
                        found.append({'layer': 'goal', 'ref': row['id'], 'kind': 'goal'})
        unavailable = []
        if self._world is None:
            unavailable.append({'layer': 'world', 'reason': 'world_state_not_bound'})
        if self._goals is None:
            unavailable.append({'layer': 'goal', 'reason': 'goal_memory_not_bound'})
        return {'memory_id': identifier, 'dependents': found, 'count': len(found),
                'readonly': True, 'complete': not unavailable, 'unavailable': unavailable}

    # ---- hide / forget / delete ----------------------------------------
    @staticmethod
    def _ref_parts(ref):
        return _ref_parts(ref)

    @staticmethod
    def _ref_matches(refs, target):
        return ref_matches(refs, target)

    def hide(self, memory_id, layer, *, reason):
        if layer not in LAYERS:
            raise ValueError('未知层')
        if not isinstance(reason, str) or len(reason.strip()) < 5:
            raise ValueError('隐藏需说明原因')
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO hidden VALUES(?,?,?,?,?)', (self.scope, memory_id, layer, reason.strip(), now()))
            db.execute('INSERT INTO audit VALUES(?,?,?,?,?,?,?,?)',
                       ('aud-' + uuid.uuid4().hex[:12], self.scope, memory_id, layer, 'hide', 'applied',
                        json.dumps({'reason': reason.strip()}, ensure_ascii=False), now()))
        return {'hidden': True, 'memory_id': memory_id, 'layer': layer}

    def restore(self, memory_id, layer):
        with self.db() as db:
            cursor = db.execute('DELETE FROM hidden WHERE scope=? AND memory_id=? AND layer=?', (self.scope, memory_id, layer))
            db.execute('INSERT INTO audit VALUES(?,?,?,?,?,?,?,?)',
                       ('aud-' + uuid.uuid4().hex[:12], self.scope, memory_id, layer, 'restore', 'applied',
                        json.dumps({'removed': cursor.rowcount}), now()))
        return {'restored': bool(cursor.rowcount)}

    def forget_index(self, memory_id, layer, *, reason):
        if layer not in ('history', 'semantic'):
            raise ValueError('forget_index 只支持 history/semantic')
        if not isinstance(reason, str) or len(reason.strip()) < 5:
            raise ValueError('遗忘索引需说明原因')
        applied = False
        detail = {}
        if layer == 'history':
            knowledge = self.history.knowledge()
            if knowledge.enabled:
                detail = knowledge.forget([memory_id])
                applied = True
            else:
                detail = {'status': 'disabled'}
        else:
            semantic = self._semantic_api()
            row = semantic.assertion(memory_id)
            suppression = 'semantic:%s|%s|%s' % (row['subject'], row['predicate'], row['object_value'])
            detail = semantic.invalidate(memory_id, reason=reason.strip())
            applied = detail.get('status') == 'invalidated'
            if applied:
                with self.db() as db:
                    db.execute('INSERT OR REPLACE INTO suppressed VALUES(?,?,?,?,?)',
                               (self.scope, 'semantic', suppression, reason.strip(), now()))
                detail['suppression_key'] = suppression
        with self.db() as db:
            db.execute('INSERT INTO audit VALUES(?,?,?,?,?,?,?,?)',
                       ('aud-' + uuid.uuid4().hex[:12], self.scope, memory_id, layer, 'forget_index',
                        'applied' if applied else 'skipped', json.dumps(detail, ensure_ascii=False), now()))
        return {'forgotten': applied, 'layer': layer, 'detail': detail,
                'actions_reverted': False, 'rebuild_resurrects': False,
                'extraction_suppressed': bool(detail.get('suppression_key'))}

    def suppressed(self, layer=None):
        clauses = ['scope=?']; arguments = [self.scope]
        if layer is not None:
            clauses.append('layer=?'); arguments.append(layer)
        with self.db() as db:
            rows = db.execute('SELECT * FROM suppressed WHERE ' + ' AND '.join(clauses) + ' ORDER BY created',
                              arguments).fetchall()
        return [dict(row) for row in rows]

    def suppression_checker(self, layer='semantic'):
        """Callable for SemanticMemory/reflection writers to refuse forgotten content."""
        def check(key):
            return self.is_suppressed(key, layer)
        return check

    def is_suppressed(self, key, layer='semantic'):
        with self.db() as db:
            return db.execute('SELECT 1 FROM suppressed WHERE scope=? AND layer=? AND skey=?',
                              (self.scope, layer, key)).fetchone() is not None

    def delete(self, memory_id, layer, *, reason, confirm=False):
        if confirm is not True:
            raise ValueError('完整删除需要明确确认（confirm=True）')
        if not isinstance(reason, str) or len(reason.strip()) < 5:
            raise ValueError('删除需说明原因')
        report = self.dependencies(memory_id)
        blocking = [item for item in report['dependents'] if item['layer'] != 'admin']
        if blocking:
            raise ValueError('存在派生依赖，先处理依赖再删除：' + json.dumps(blocking[:5], ensure_ascii=False))
        if layer == 'history':
            raise ValueError('history 不能完整删除：原始账本是唯一事实来源，只能遗忘索引（forget_index）并说明账本仍保留')
        removed = 0
        if layer == 'semantic' and self._semantic_available():
            semantic = self._semantic_api()
            row = semantic.assertion(memory_id)
            suppression = 'semantic:%s|%s|%s' % (row['subject'], row['predicate'], row['object_value'])
            with semantic.db() as db:
                removed = db.execute('DELETE FROM assertions WHERE scope=? AND id=?', (semantic.scope, memory_id)).rowcount
            if removed:
                with self.db() as db:
                    db.execute('INSERT OR REPLACE INTO suppressed VALUES(?,?,?,?,?)',
                               (self.scope, 'semantic', suppression, reason.strip(), now()))
        with self.db() as db:
            db.execute('DELETE FROM hidden WHERE scope=? AND memory_id=? AND layer=?', (self.scope, memory_id, layer))
            db.execute('INSERT INTO audit VALUES(?,?,?,?,?,?,?,?)',
                       ('aud-' + uuid.uuid4().hex[:12], self.scope, memory_id, layer, 'delete', 'applied',
                        json.dumps({'removed': removed, 'reason': reason.strip()}, ensure_ascii=False), now()))
        return {'deleted': removed > 0, 'removed': removed, 'layer': layer,
                'rebuild_resurrects': False, 'note': 'history 使用墓碑，重建不会复活；语义行已移除。'}

    def audit(self, memory_id=None, limit=50):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('limit 必须是 1–200 的整数')
        clauses = ['scope=?']; arguments = [self.scope]
        if memory_id is not None:
            clauses.append('memory_id=?'); arguments.append(memory_id)
        with self.db() as db:
            rows = db.execute('SELECT * FROM audit WHERE ' + ' AND '.join(clauses) +
                              ' ORDER BY at DESC LIMIT ?', (*arguments, limit)).fetchall()
        return [dict(row) for row in rows]
