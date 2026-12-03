"""SAMG-2a：目标变化事件（持久化 + 去重 + 版本 + 可靠投递）。

设计边界：
- 只承载调度所需的元数据（goal_id / state / version / kind / source），不含目标内容；
- 投递成功与目标执行完成是两件独立的事：这里只记录“模型是否已经知晓变化”；
- 同一 (goal_id, kind, version) 只落一条，避免调度循环反复注入；
- 模型未确认前不标记已投递，服务崩溃后可继续投递。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS goal_notices(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  goal_id TEXT NOT NULL,
  goal_state TEXT,
  goal_version INTEGER NOT NULL DEFAULT 0,
  source TEXT,
  priority INTEGER,
  created TEXT NOT NULL,
  delivered_at TEXT,
  delivery_run TEXT,
  filtered_at TEXT,
  filtered_reason TEXT,
  UNIQUE(goal_id, kind, goal_version));
CREATE INDEX IF NOT EXISTS goal_notices_pending ON goal_notices(seq) WHERE delivered_at IS NULL;
CREATE TABLE IF NOT EXISTS goal_notice_cursor(
  thread_id TEXT PRIMARY KEY, max_seq INTEGER NOT NULL DEFAULT 0, updated TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat()


def notice_message_id(seqs):
    """按实际注入的 seq 列表生成稳定消息 ID。

    同一批事件重投时得到相同 ID（add_messages 会替换而不是追加），
    不同批次得到不同 ID；不使用 max_seq 之类的单值，避免不同批同 ID。
    """
    canonical = ','.join(str(int(seq)) for seq in seqs)
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:20]
    return 'goal-updates-' + digest

class GoalNotices:
    """目标变化通知队列。"""

    def __init__(self, history):
        self.history = history
        with history.db() as db:
            db.executescript(SCHEMA)
            columns = {row[1] for row in db.execute('PRAGMA table_info(goal_notices)')}
            if 'filtered_at' not in columns:
                db.execute('ALTER TABLE goal_notices ADD COLUMN filtered_at TEXT')
            if 'filtered_reason' not in columns:
                db.execute('ALTER TABLE goal_notices ADD COLUMN filtered_reason TEXT')

    # ---- 写入 ----
    def emit(self, kind, goal_id, state=None, version=0, source=None, priority=None, db=None):
        """记录一条变化。

        db 由调用方给出时复用其事务：调用方负责 BEGIN/COMMIT/ROLLBACK，
        目标状态与通知因此同生共死；不传 db 时自行管理事务。
        """
        if not goal_id:
            raise ValueError('goal_id required')
        if db is not None:
            return self._write(db, kind, goal_id, state, version, source, priority)
        with self.history.db() as own:
            return self._write(own, kind, goal_id, state, version, source, priority)

    def _write(self, db, kind, goal_id, state, version, source, priority):
            changed = db.execute(
                'INSERT OR IGNORE INTO goal_notices(kind,goal_id,goal_state,goal_version,source,priority,created) '
                'VALUES(?,?,?,?,?,?,?)',
                (kind, goal_id, state, int(version or 0), source, priority, now())).rowcount
            row = db.execute(
                "SELECT seq, printf('evt-%d', seq) FROM goal_notices "
                "WHERE goal_id=? AND kind=? AND goal_version=?",
                (goal_id, kind, int(version or 0))).fetchone()
            return {'created': bool(changed), 'seq': row[0] if row else None,
                    'event_id': row[1] if row else None}

    def emit_many(self, items):
        return [self.emit(**item) for item in items]

    # ---- 读取 ----
    def pending(self, limit=20):
        with self.history.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT seq,kind,goal_id,goal_state,goal_version,source,priority,created '
                'FROM goal_notices WHERE delivered_at IS NULL AND filtered_at IS NULL '
                'ORDER BY seq LIMIT ?', (limit,))]

    def summary(self):
        """给决策上下文的轻量摘要：只有数量与最小元数据，不含目标内容。"""
        pending = self.pending(limit=20)
        with self.history.db() as db:
            undelivered = db.execute(
                'SELECT COUNT(*) FROM goal_notices WHERE delivered_at IS NULL '
                'AND filtered_at IS NULL').fetchone()[0]
            delivered = db.execute(
                'SELECT COUNT(*) FROM goal_notices WHERE delivered_at IS NOT NULL').fetchone()[0]
        return {'undelivered': undelivered, 'delivered': delivered,
                'changes': [{'event_id': 'evt-%d' % row['seq'], 'kind': row['kind'],
                             'goal_id': row['goal_id'], 'state': row['goal_state'],
                             'version': row['goal_version']} for row in pending]}


    # ---- 线程水位 ----
    def cursor(self, thread_id):
        with self.history.db() as db:
            row = db.execute('SELECT max_seq FROM goal_notice_cursor WHERE thread_id=?',
                             (thread_id,)).fetchone()
        return int(row[0]) if row else 0

    def advance_cursor(self, thread_id, seq):
        if not thread_id or not seq:
            return
        with self.history.db() as db:
            db.execute('INSERT INTO goal_notice_cursor(thread_id,max_seq,updated) VALUES(?,?,?) '
                       'ON CONFLICT(thread_id) DO UPDATE SET max_seq=max(max_seq,excluded.max_seq),'
                       'updated=excluded.updated', (thread_id, int(seq), now()))

    TERMINAL = {'answered', 'cancelled', 'error', 'verified', 'needs_review'}

    def known_goal_ids(self, limit=200):
        """模型此前已经知道的目标：投递过通知的都算，用于保留它们的取消/重大变更。"""
        with self.history.db() as db:
            return {row[0] for row in db.execute(
                'SELECT DISTINCT goal_id FROM goal_notices WHERE delivered_at IS NOT NULL '
                'ORDER BY seq DESC LIMIT ?', (limit,))}

    def batch(self, limit=16, thread_id=None, known_goal_ids=None):
        """有界批量：只取该线程水位之后、尚未投递且未被过滤的通知。

        降噪规则（不删除 Outbox 原始记录）：
        - 只把"当前仍有效"的目标与"模型已经知道的目标"的变化交给模型；
        - 历史终态目标的旧变化单独记账为 filtered，绝不标记成已投递。
        """
        limit = max(1, min(int(limit or 16), 50))
        watermark = self.cursor(thread_id) if thread_id else 0
        known = set(known_goal_ids or ())
        with self.history.db() as db:
            rows = [dict(row) for row in db.execute(
                'SELECT n.seq,n.kind,n.goal_id,n.goal_state,n.goal_version,n.priority,'
                '       t.state AS task_state,t.deadline,t.declared_priority,t.suggested_priority '
                'FROM goal_notices n LEFT JOIN tasks t ON t.id=n.goal_id '
                'WHERE n.delivered_at IS NULL AND n.filtered_at IS NULL AND n.seq>? '
                'ORDER BY n.seq LIMIT 200', (watermark,))]
        events, filtered = [], []
        for row in rows:
            state = row['task_state'] or row['goal_state']
            relevant = (state not in self.TERMINAL) or (row['goal_id'] in known)
            if not relevant:
                filtered.append({'seq': row['seq'], 'goal_id': row['goal_id'], 'reason': 'stale_terminal_goal'})
                continue
            if len(events) >= limit:
                continue
            event = {'seq': row['seq'], 'kind': row['kind'], 'goal_id': row['goal_id'],
                     'goal_version': row['goal_version']}
            if row['goal_state']:
                event['goal_state'] = row['goal_state']
            priority = row['declared_priority'] or row['priority'] or row['suggested_priority']
            if priority:
                event['declared_priority' if row['declared_priority'] else 'priority'] = priority
            if row['deadline']:
                event['deadline'] = row['deadline']
            events.append(event)
        # pending_total 只统计真正会交给模型的条目：被过滤的不算"待处理"。
        relevant_total = len(events) + max(0, len([row for row in rows
                                                   if (row['task_state'] or row['goal_state'])
                                                   not in self.TERMINAL
                                                   or row['goal_id'] in known]) - len(events))
        return {'pending_total': relevant_total, 'included_count': len(events),
                'has_more': relevant_total > len(events), 'events': events,
                'filtered': filtered, 'filtered_count': len(filtered)}

    def mark_filtered(self, seqs, reason='stale_terminal_goal'):
        """被过滤的通知单独记账：它们没有交给模型，不能算已投递。"""
        if not seqs:
            return 0
        marks = ','.join('?' for _ in seqs)
        with self.history.db() as db:
            return db.execute(
                f'UPDATE goal_notices SET filtered_at=?,filtered_reason=? '
                f'WHERE delivered_at IS NULL AND filtered_at IS NULL AND seq IN ({marks})',
                (now(), reason, *[int(seq) for seq in seqs])).rowcount

    # ---- 投递确认 ----
    def mark_delivered(self, event_ids, run_id=None):
        """只有确实把摘要交给模型之后才调用。返回实际标记的数量。"""
        if not event_ids:
            return 0
        seqs = [int(str(item).replace('evt-', '')) for item in event_ids]
        marks = ','.join('?' for _ in seqs)
        with self.history.db() as db:
            return db.execute(
                f'UPDATE goal_notices SET delivered_at=?,delivery_run=? '
                f'WHERE delivered_at IS NULL AND seq IN ({marks})', (now(), run_id, *seqs)).rowcount

    def supersede(self, goal_id, keep_version=None):
        """目标进入终态或版本推进后，旧版本的未投递通知不再有效。"""
        with self.history.db() as db:
            if keep_version is None:
                return db.execute('DELETE FROM goal_notices WHERE goal_id=? AND delivered_at IS NULL',
                                  (goal_id,)).rowcount
            return db.execute('DELETE FROM goal_notices WHERE goal_id=? AND delivered_at IS NULL '
                              'AND goal_version<?', (goal_id, int(keep_version))).rowcount

    def recent(self, limit=20):
        """通知投递历史（原名 history 与 self.history 存储属性同名，永远取不到）。"""
        with self.history.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT seq,kind,goal_id,goal_state,goal_version,delivered_at,delivery_run '
                'FROM goal_notices ORDER BY seq DESC LIMIT ?', (limit,))]
