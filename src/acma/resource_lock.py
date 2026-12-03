"""GUI / 应用资源仲裁：同一台虚拟机的输入通道必须串行。

规则（与用户的架构约束一致）：
- 只有队首可以拿到租约：按 priority 升序（1 最高），同优先级按申请时间 FIFO；
- 已持有者不会被更高优先级任务抢占，只能在安全边界主动释放；
- 租约带 TTL，必须显式续租；进程崩溃后过期即可被接管，避免死锁；
- 释放后立即把队首提升为持有者（next 返回值），调用方可直接使用。

本模块只做仲裁，不发送任何客户机输入。
"""
from __future__ import annotations

import time
import uuid

from .control import now

SCHEMA = '''
CREATE TABLE IF NOT EXISTS resource_leases(
  resource TEXT PRIMARY KEY,owner TEXT NOT NULL,task_id TEXT NOT NULL,
  priority INTEGER NOT NULL,acquired REAL NOT NULL,expires REAL NOT NULL,renewed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS resource_queue(
  id TEXT PRIMARY KEY,resource TEXT NOT NULL,task_id TEXT NOT NULL,
  priority INTEGER NOT NULL,requested REAL NOT NULL,state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS resource_queue_order ON resource_queue(resource,state,priority,requested);
'''

DEFAULT_TTL = 90.0


class ResourceBusy(RuntimeError):
    pass


class ResourceManager:
    def __init__(self, history, ttl: float = DEFAULT_TTL):
        self.history = history
        self.ttl = ttl
        with self.history.db() as db:
            db.executescript(SCHEMA)

    # ---- 观察 ----
    def holder(self, resource: str) -> dict | None:
        with self.history.db() as db:
            row = db.execute('SELECT * FROM resource_leases WHERE resource=?', (resource,)).fetchone()
        return dict(row) if row else None

    def queue(self, resource: str) -> list[dict]:
        with self.history.db() as db:
            rows = db.execute("SELECT * FROM resource_queue WHERE resource=? AND state='waiting' "
                              "ORDER BY priority,requested", (resource,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 申请 ----
    def acquire(self, resource: str, task_id: str, owner: str, priority: int = 3) -> dict:
        """返回 {'granted': bool, 'lease':..., 'position': n, 'reason': str}。"""
        if priority < 1 or priority > 9:
            raise ValueError('优先级必须在 1..9')
        entry = uuid.uuid4().hex
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            now_ts = time.time()
            lease = db.execute('SELECT * FROM resource_leases WHERE resource=?', (resource,)).fetchone()
            if lease and lease['expires'] <= now_ts:
                db.execute('DELETE FROM resource_leases WHERE resource=?', (resource,))
                lease = None
            if lease and lease['owner'] == owner and lease['task_id'] == task_id:
                db.execute('UPDATE resource_leases SET expires=?,renewed=? WHERE resource=?',
                           (now_ts + self.ttl, now_ts, resource))
                return {'granted': True, 'lease': dict(db.execute(
                    'SELECT * FROM resource_leases WHERE resource=?', (resource,)).fetchone()), 'renewed': True}
            db.execute('INSERT OR REPLACE INTO resource_queue VALUES(?,?,?,?,?,?)',
                       (entry, resource, task_id, priority, now_ts, 'waiting'))
            head = db.execute("SELECT * FROM resource_queue WHERE resource=? AND state='waiting' "
                              "ORDER BY priority,requested LIMIT 1", (resource,)).fetchone()
            if lease is None and head and head['id'] == entry:
                db.execute('INSERT INTO resource_leases VALUES(?,?,?,?,?,?,?)',
                           (resource, owner, task_id, priority, now_ts, now_ts + self.ttl, now_ts))
                db.execute("UPDATE resource_queue SET state='granted' WHERE id=?", (entry,))
                return {'granted': True, 'lease': dict(db.execute(
                    'SELECT * FROM resource_leases WHERE resource=?', (resource,)).fetchone()), 'position': 0}
            ahead = db.execute("SELECT COUNT(*) FROM resource_queue WHERE resource=? AND state='waiting' "
                               "AND (priority<? OR (priority=? AND requested<?))",
                               (resource, priority, priority, now_ts)).fetchone()[0]
            return {'granted': False, 'position': ahead + (1 if lease else 0),
                    'reason': '由其他任务持有' if lease else '排在队首之前',
                    'holder': dict(lease) if lease else None}

    # ---- 续租 / 释放 ----
    def renew(self, resource: str, owner: str) -> bool:
        with self.history.db() as db:
            return bool(db.execute('UPDATE resource_leases SET expires=?,renewed=? WHERE resource=? AND owner=?',
                                   (time.time() + self.ttl, time.time(), resource, owner)).rowcount)

    def release(self, resource: str, owner: str, task_id: str) -> dict:
        """释放后把队首提升为持有者；caller 应把 next 交还调度器。"""
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM resource_leases WHERE resource=?', (resource,)).fetchone()
            if not row or row['owner'] != owner or row['task_id'] != task_id:
                raise ResourceBusy('不是当前持有者，拒绝释放')
            db.execute('DELETE FROM resource_leases WHERE resource=?', (resource,))
            db.execute("UPDATE resource_queue SET state='released' WHERE resource=? AND task_id=? AND state='granted'",
                       (resource, task_id))
            head = db.execute("SELECT * FROM resource_queue WHERE resource=? AND state='waiting' "
                              "ORDER BY priority,requested LIMIT 1", (resource,)).fetchone()
            if not head:
                return {'released': True, 'next': None}
            ts = time.time()
            db.execute('INSERT INTO resource_leases VALUES(?,?,?,?,?,?,?)',
                       (resource, 'pending:' + head['id'], head['task_id'], head['priority'], ts, ts + self.ttl, ts))
            db.execute("UPDATE resource_queue SET state='granted' WHERE id=?", (head['id'],))
            return {'released': True, 'next': {'task_id': head['task_id'], 'priority': head['priority'],
                                               'queue_id': head['id']}}

    def expire(self) -> list[str]:
        """清理过期租约（调用方应在调度 tick 里执行），返回被收回的资源。"""
        with self.history.db() as db:
            stale = [r[0] for r in db.execute('SELECT resource FROM resource_leases WHERE expires<=?', (time.time(),))]
            for resource in stale:
                db.execute('DELETE FROM resource_leases WHERE resource=?', (resource,))
                db.execute("UPDATE resource_queue SET state='expired' WHERE resource=? AND state='granted'", (resource,))
        return stale

    def status(self) -> dict:
        with self.history.db() as db:
            leases = [dict(r) for r in db.execute('SELECT * FROM resource_leases')]
            waiting = [dict(r) for r in db.execute("SELECT * FROM resource_queue WHERE state='waiting' ORDER BY priority,requested")]
        return {'leases': leases, 'waiting': waiting, 'time': now()}
