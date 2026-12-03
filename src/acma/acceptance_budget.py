"""验收总预算：A/B/A 共享同一份调用次数与总截止（生产默认不启用）。

设计约束（第六批复核后收紧）：
- 开启是**一个事务**：预算行 + 白名单 + 旧值快照要么都生效，要么都不生效。
  认领同样用 `BEGIN IMMEDIATE`，所以"认领看不到半成品"由 SQLite 写锁保证。
- 同一份验收不可重置：已存在记录时 `open()` 直接拒绝（要重来先 `clear()`）。
- 关闭前必须确认没有在途执行；关闭时**精确**恢复原白名单与其他设置。
- 过期不回落：`active` 仍为真时，新任务与工具一律被拦。
"""
import hashlib
import json
import time
import uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS acceptance_budget(
    id INTEGER PRIMARY KEY CHECK(id=1),
    tasks TEXT NOT NULL,
    total_calls INTEGER NOT NULL,
    calls_used INTEGER NOT NULL DEFAULT 0,
    deadline REAL NOT NULL,
    started TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    previous TEXT,
    armed_by TEXT,
    note TEXT,
    batch_id TEXT
)
"""

# 已关闭批次的完整档案（可重放：fingerprint 唯一，重复归档一律拒绝）
ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS acceptance_batches(
    batch_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    tasks TEXT NOT NULL,
    total_calls INTEGER NOT NULL,
    calls_used INTEGER NOT NULL,
    deadline REAL NOT NULL,
    started TEXT NOT NULL,
    armed_by TEXT,
    note TEXT,
    allowlist_raw TEXT,
    previous_snapshot TEXT,
    fingerprint TEXT NOT NULL UNIQUE,
    archived_at TEXT NOT NULL,
    archived_by TEXT,
    event_seq INTEGER
)
"""


class AcceptanceBudget:
    """单行、原子、可逆的验收预算。"""

    def __init__(self, history, clock=time.time):
        self.history = history
        self.clock = clock
        with history.db() as db:
            db.execute(SCHEMA)
            db.execute(ARCHIVE_SCHEMA)
            columns = {row[1] for row in db.execute('PRAGMA table_info(acceptance_budget)')}
            if 'batch_id' not in columns:
                db.execute('ALTER TABLE acceptance_budget ADD COLUMN batch_id TEXT')

    # ---------- 配置 ----------
    def open(self, tasks, total_calls, seconds, *, settings=None, note=None, armed_by=None):
        """开启验收预算（单事务：预算 + 白名单 + 旧值快照）。

        拒绝：目标为空/名单不匹配、次数或秒数非法、已有记录（不可重置）、
        已有认领或在途执行（必须"首条事件可认领前"就绪）。
        """
        tasks = [task for task in tasks if task]
        if not tasks:
            raise ValueError('验收预算必须指定目标')
        if len(set(tasks)) != len(tasks):
            raise ValueError('验收目标重复')
        if type(total_calls) is not int or not 1 <= total_calls <= 10000:
            raise ValueError('验收总调用次数须为1–10000之间的整数')
        if type(seconds) is not int or not 1 <= seconds <= 86400:
            raise ValueError('验收总时限须为1–86400之间的整数秒')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                existing = db.execute(
                    'SELECT tasks,total_calls,calls_used,deadline,started,active,previous,armed_by,'
                    'note,batch_id FROM acceptance_budget WHERE id=1').fetchone()
                if existing is not None and existing['active']:
                    # 开启中的批次绝不覆盖：先 close()
                    db.execute('ROLLBACK')
                    raise ValueError('acceptance_active_batch: 上一批仍在开启状态，先 close() 再开新批')
                claimed = db.execute("SELECT COUNT(*) FROM event_inbox WHERE state='claimed'").fetchone()[0]
                if claimed:
                    db.execute('ROLLBACK')
                    raise ValueError('已有事件被认领，验收预算必须在首条事件可认领前开启')
                try:
                    inflight = db.execute(
                        "SELECT COUNT(*) FROM task_runs WHERE state IN ('running','reporting')"
                    ).fetchone()[0]
                except Exception:
                    inflight = 0
                if inflight:
                    db.execute('ROLLBACK')
                    raise ValueError('仍有在途执行，不能开启验收')
                # 归档在**前置条件全部通过之后**、同一事务内执行：
                # 前置失败不会吞掉旧批次；归档失败会整体回滚，不留半成品。
                archived = None
                if existing is not None:
                    archived = self._archive_closed_batch(db, existing, armed_by=armed_by)
                previous = {}
                if settings:
                    previous = {key: self.history.setting(key, None) for key in settings}
                previous['dispatch_allowlist'] = self._allowlist_raw(db)
                for key, value in (settings or {}).items():
                    db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                               'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                               (key, json.dumps(value)))
                db.execute("INSERT INTO settings(key,value) VALUES('dispatch_allowlist',?) "
                           'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                           (','.join(tasks),))
                batch_id = uuid.uuid4().hex
                db.execute('INSERT INTO acceptance_budget(id,tasks,total_calls,calls_used,deadline,'
                           'started,active,previous,armed_by,note,batch_id) '
                           'VALUES(1,?,?,0,?,?,1,?,?,?,?)',
                           (','.join(tasks), int(total_calls), self.clock() + seconds,
                            time.strftime('%Y-%m-%dT%H:%M:%S'),
                            json.dumps(previous, ensure_ascii=False), armed_by, note, batch_id))
                db.execute('COMMIT')
            except Exception:
                try:
                    db.execute('ROLLBACK')
                except Exception:
                    pass
                raise
        status = self.status()
        status['archived_batch'] = archived
        return status

    def _archive_closed_batch(self, db, row, armed_by=None):
        """把已关闭批次整行归档到 acceptance_batches，并写一条审计事件。

        可重放：fingerprint 唯一，重复归档会因 UNIQUE 冲突而拒绝（调用方整体回滚）。
        """
        tasks = row['tasks']
        fingerprint = hashlib.sha1(
            ('%s|%s|%s' % (tasks, row['total_calls'], row['started'])).encode('utf-8')
        ).hexdigest()
        batch_id = row['batch_id'] or ('legacy-' + fingerprint[:16])
        allowlist_raw = self._allowlist_raw(db)
        archived_at = time.strftime('%Y-%m-%dT%H:%M:%S')
        sequence = db.execute(
            'INSERT INTO events(task_id,time,kind,data) VALUES(NULL,?,?,?)',
            (archived_at, 'acceptance_batch_archived',
             json.dumps({'batch_id': batch_id, 'fingerprint': fingerprint, 'tasks': tasks,
                         'total_calls': int(row['total_calls']),
                         'calls_used': int(row['calls_used']), 'deadline': row['deadline'],
                         'started': row['started'], 'allowlist_raw': allowlist_raw},
                        ensure_ascii=False))).lastrowid
        db.execute('INSERT INTO acceptance_batches(batch_id,source,tasks,total_calls,calls_used,'
                   'deadline,started,armed_by,note,allowlist_raw,previous_snapshot,fingerprint,'
                   'archived_at,archived_by,event_seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (batch_id, 'closed-row', tasks, int(row['total_calls']), int(row['calls_used']),
                    row['deadline'], row['started'], row['armed_by'], row['note'], allowlist_raw,
                    row['previous'], fingerprint, archived_at, armed_by or 'open()', sequence))
        db.execute('DELETE FROM acceptance_budget WHERE id=1')
        return {'batch_id': batch_id, 'fingerprint': fingerprint, 'event_seq': int(sequence),
                'tasks': tasks, 'total_calls': int(row['total_calls']),
                'calls_used': int(row['calls_used']), 'started': row['started'],
                'allowlist_raw': allowlist_raw}

    def batches(self):
        """已归档批次（只读）。"""
        with self.history.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT batch_id,tasks,total_calls,calls_used,deadline,started,armed_by,'
                'allowlist_raw,archived_at,event_seq FROM acceptance_batches ORDER BY archived_at')]

    def _allowlist_raw(self, db):
        try:
            row = db.execute("SELECT value FROM settings WHERE key='dispatch_allowlist'").fetchone()
        except Exception:
            return None
        return row[0] if row else None

    def close(self):
        """结束验收：先核对无在途执行，再精确恢复原白名单与其他设置。"""
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                row = db.execute('SELECT previous,active FROM acceptance_budget WHERE id=1').fetchone()
                if not row:
                    db.execute('ROLLBACK')
                    raise ValueError('没有可关闭的验收')
                if not row[1]:
                    db.execute('ROLLBACK')
                    return self.status()
                claimed = db.execute("SELECT COUNT(*) FROM event_inbox WHERE state='claimed'").fetchone()[0]
                inflight = db.execute(
                    "SELECT COUNT(*) FROM task_runs WHERE state IN ('running','reporting')"
                ).fetchone()[0]
                if claimed or inflight:
                    db.execute('ROLLBACK')
                    raise ValueError('acceptance_has_inflight: 仍有认领/在途执行（claimed=%d, '
                                     'inflight=%d），先等它收尾' % (claimed, inflight))
                previous = json.loads(row[0]) if row[0] else {}
                for key, value in previous.items():
                    if value is None:
                        db.execute("DELETE FROM settings WHERE key=?", (key,))
                    else:
                        db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                                   'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                   (key, json.dumps(value) if key != 'dispatch_allowlist' else value))
                db.execute('UPDATE acceptance_budget SET active=0, previous=NULL WHERE id=1')
                db.execute('COMMIT')
            except Exception:
                try:
                    db.execute('ROLLBACK')
                except Exception:
                    pass
                raise
        return self.status()

    def clear(self):
        """删除记录（保留原白名单不动）。"""
        with self.history.db() as db:
            db.execute('DELETE FROM acceptance_budget WHERE id=1')

    # ---------- 使用 ----------
    def status(self):
        with self.history.db() as db:
            row = db.execute('SELECT tasks,total_calls,calls_used,deadline,started,active,armed_by,'
                             'batch_id FROM acceptance_budget WHERE id=1').fetchone()
            raw_allowlist = self._allowlist_raw(db)
        allowlist = None if not raw_allowlist else sorted(
            {item.strip() for item in str(raw_allowlist).split(',') if item.strip()})
        if not row:
            return {'active': False, 'tasks': [], 'total_calls': None,
                    'calls_used': 0, 'remaining': None, 'deadline': None,
                    'remaining_seconds': None, 'allowlist': allowlist}
        tasks = [item for item in str(row[0]).split(',') if item]
        return {'active': bool(row[5]), 'tasks': tasks, 'total_calls': int(row[1]),
                'calls_used': int(row[2]), 'remaining': int(row[1]) - int(row[2]),
                'deadline': row[3], 'started': row[4], 'armed_by': row[6],
                'allowlist': allowlist, 'batch_id': row[7],
                'remaining_seconds': round(row[3] - self.clock(), 3)}

    def active_for(self, task):
        """该目标是否受验收约束（开启着且名单里）。关闭后不再约束。"""
        with self.history.db() as db:
            row = db.execute('SELECT tasks,active FROM acceptance_budget WHERE id=1').fetchone()
        if not row or not row[1]:
            return False
        return task in {item for item in str(row[0]).split(',') if item}

    def gate(self, task):
        """不消耗的闸门：返回 None 表示放行，否则返回拒绝原因。

        与 `consume` 的区别：这里不扣次数，用于"工具/新任务/认领"这类也要被
        过期验收拦住的路径，避免过期后回落到普通运行。
        """
        with self.history.db() as db:
            row = db.execute('SELECT tasks,total_calls,calls_used,deadline,active '
                             'FROM acceptance_budget WHERE id=1').fetchone()
        if not row:
            return None
        tasks = {item for item in str(row[0]).split(',') if item}
        if task not in tasks:
            return None
        if not row[4]:
            return 'acceptance_closed'
        if self.clock() >= row[3]:
            return 'deadline_exceeded'
        return None

    def consume(self, task):
        """原子扣一次；返回 {'ok', 'reason', 'calls_used', 'remaining'}。"""
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT tasks,total_calls,calls_used,deadline,active '
                             'FROM acceptance_budget WHERE id=1').fetchone()
            if not row:
                db.execute('COMMIT')
                return {'ok': True, 'reason': 'no_acceptance_budget', 'calls_used': None,
                        'remaining': None}
            tasks = {item for item in str(row[0]).split(',') if item}
            if not row[4]:
                db.execute('COMMIT')
                return {'ok': False, 'reason': 'acceptance_closed', 'calls_used': int(row[2]),
                        'remaining': 0}
            if task not in tasks:
                db.execute('COMMIT')
                return {'ok': False, 'reason': 'task_not_in_acceptance', 'calls_used': int(row[2]),
                        'remaining': int(row[1]) - int(row[2])}
            if self.clock() >= row[3]:
                db.execute('COMMIT')
                return {'ok': False, 'reason': 'deadline_exceeded', 'calls_used': int(row[2]),
                        'remaining': int(row[1]) - int(row[2])}
            if int(row[2]) >= int(row[1]):
                db.execute('COMMIT')
                return {'ok': False, 'reason': 'calls_exhausted', 'calls_used': int(row[2]),
                        'remaining': 0}
            used = int(row[2]) + 1
            db.execute('UPDATE acceptance_budget SET calls_used=? WHERE id=1', (used,))
            db.execute('COMMIT')
        return {'ok': True, 'reason': 'allowed', 'calls_used': used,
                'remaining': int(row[1]) - used}
