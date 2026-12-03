"""QQ 外部信号的持久化入口：Toast / UIA 双通道 OR 合并。

职责边界：
- 事件身份只由 (source, source_id) 决定；generation 只表示处理版本，不参与身份。
- 信号行以 state='signal' 落库，主调度器看不见它们（不产生任务、不派发动作）。
- pending 由 qq_pending 单行投影持有，ACK 按 generation 推进，旧代次确认不能清除新事件。
"""
from __future__ import annotations

import json
import sqlite3

from .control import now

SOURCE = 'qq'
SIGNAL_TYPE = 'qq.signal'
CHANNELS = {'toast', 'uia'}
MAX_ID = 200
MAX_PAYLOAD = 20000


class QqSignalError(ValueError):
    pass


SCHEMA = '''
CREATE TABLE IF NOT EXISTS qq_pending(
  id TEXT PRIMARY KEY,pending INTEGER NOT NULL,generation INTEGER NOT NULL,
  signals TEXT NOT NULL,last_event TEXT,last_source_id TEXT,updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS qq_received(
  source TEXT NOT NULL,source_id TEXT NOT NULL,event_id TEXT NOT NULL,channel TEXT NOT NULL,
  received TEXT NOT NULL,PRIMARY KEY(source,source_id));
'''

# event_inbox 的身份唯一约束必须是 (source, source_id)。旧表把 generation 掺进唯一键，
# 一次错误的代次分配就能放行同一事件的重复入库。
_OLD_UNIQUE = ('UNIQUE', 'generation', 'source', 'source_id')


def _normalise(sql: str) -> str:
    return ' '.join((sql or '').lower().replace('"', '').replace('[', '').replace(']', '').split())


def identity_enforced(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='event_inbox'").fetchone()
    if not row:
        return False
    sql = _normalise(row[0]).replace(' ', '')
    return 'unique(source,source_id)' in sql


def duplicate_identities(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        'SELECT source,source_id,COUNT(*) AS n FROM event_inbox GROUP BY source,source_id HAVING n>1 '
        'ORDER BY n DESC').fetchall()
    return [{'source': r[0], 'source_id': r[1], 'count': r[2]} for r in rows]


def migrate_identity(path) -> dict:
    """把 event_inbox 的唯一约束从 (generation,source,source_id) 迁到 (source,source_id)。

    在任何写入之前先检查冲突；有冲突就整体放弃，不改动任何行，也不删除历史事件。
    迁移在独立连接里完成，先关外键再重建，避免 task_runs 的外键阻塞表替换。
    """
    report = {'changed': False, 'duplicates': [], 'rows': 0}
    conn = sqlite3.connect(str(path), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=OFF')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_inbox'").fetchone():
            return report
        if identity_enforced(conn):
            report['rows'] = conn.execute('SELECT COUNT(*) FROM event_inbox').fetchone()[0]
            return report
        report['duplicates'] = duplicate_identities(conn)
        if report['duplicates']:
            raise QqSignalError(
                '事件身份存在重复，拒绝迁移：' + json.dumps(report['duplicates'][:20], ensure_ascii=False))
        report['rows'] = conn.execute('SELECT COUNT(*) FROM event_inbox').fetchone()[0]
        columns = [r[1] for r in conn.execute('PRAGMA table_info(event_inbox)')]
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''CREATE TABLE event_inbox_identity(
          id TEXT PRIMARY KEY,generation TEXT NOT NULL,type TEXT NOT NULL,task_id TEXT,
          source TEXT NOT NULL,source_id TEXT NOT NULL,causation_id TEXT,received TEXT NOT NULL,
          priority INTEGER NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,lease_until REAL,
          owner TEXT,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,expires REAL,
          schema_version INTEGER NOT NULL DEFAULT 1,occurred_at TEXT,interaction_id TEXT,correlation_id TEXT,
          UNIQUE(source,source_id),FOREIGN KEY(task_id) REFERENCES tasks(id))''')
        keep = [c for c in columns if c in {
            'id', 'generation', 'type', 'task_id', 'source', 'source_id', 'causation_id', 'received',
            'priority', 'payload', 'state', 'lease_until', 'owner', 'attempts', 'error', 'expires',
            'schema_version', 'occurred_at', 'interaction_id', 'correlation_id'}]
        listed = ','.join(keep)
        conn.execute(f'INSERT INTO event_inbox_identity({listed}) SELECT {listed} FROM event_inbox')
        conn.execute('DROP TABLE event_inbox')
        conn.execute('ALTER TABLE event_inbox_identity RENAME TO event_inbox')
        conn.execute('CREATE INDEX IF NOT EXISTS inbox_ready ON event_inbox(generation,state,priority,received)')
        conn.execute('COMMIT')
        report['changed'] = True
        return report
    except Exception:
        try:
            conn.execute('ROLLBACK')
        except sqlite3.Error:
            pass
        raise
    finally:
        try:
            conn.execute('PRAGMA foreign_keys=ON')
        except sqlite3.Error:
            pass
        conn.close()


class QqSignals:
    """Toast / UIA 信号的幂等入口；不创建任务、不派发动作。"""

    def __init__(self, runtime):
        self.runtime = runtime
        self.history = runtime.history
        with self.history.db() as db:
            db.executescript(SCHEMA)

    # ---- 投影 ----
    def state(self) -> dict:
        with self.history.db() as db:
            row = db.execute("SELECT * FROM qq_pending WHERE id=?", (SOURCE,)).fetchone()
            signals = db.execute(
                "SELECT COUNT(*) FROM event_inbox WHERE type=? AND state='signal'", (SIGNAL_TYPE,)).fetchone()[0]
        if not row:
            return {'source': SOURCE, 'pending': False, 'generation': 0, 'signals': [], 'open': 0}
        return {'source': SOURCE, 'pending': bool(row['pending']), 'generation': int(row['generation']),
                'signals': json.loads(row['signals'] or '[]'), 'open': signals,
                'last_event': row['last_event'], 'last_source_id': row['last_source_id'],
                'updated': row['updated']}

    def _touch(self, db, channel, event_id, source_id) -> int:
        row = db.execute("SELECT * FROM qq_pending WHERE id=?", (SOURCE,)).fetchone()
        generation = int(row['generation']) + 1 if row else 1
        signals = sorted(set(json.loads(row['signals']) if row else []) | {channel})
        db.execute('INSERT OR REPLACE INTO qq_pending VALUES(?,?,?,?,?,?,?)',
                   (SOURCE, 1, generation, json.dumps(signals), event_id, source_id, now()))
        return generation

    # ---- 写入 ----
    def ingest(self, events: list[dict]) -> dict:
        if not isinstance(events, list) or not events:
            raise QqSignalError('事件批次必须是非空数组')
        if len(events) > MAX_ID:
            raise QqSignalError('单批事件过多')
        results, accepted, duplicated = [], 0, 0
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            generation = self.history.conversation_id
            for item in events:
                if not isinstance(item, dict):
                    raise QqSignalError('事件必须是对象')
                channel = str(item.get('channel') or item.get('kind') or '').strip().lower()
                source_id = str(item.get('source_id') or '').strip()
                if channel not in CHANNELS:
                    raise QqSignalError('未知信号通道：' + channel[:32])
                if not source_id or len(source_id) > 200:
                    raise QqSignalError('source_id 缺失或过长')
                payload = item.get('payload') or {}
                if not isinstance(payload, dict):
                    raise QqSignalError('payload 必须是对象')
                blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                if len(blob) > MAX_PAYLOAD:
                    raise QqSignalError('payload 过大')
                seen = db.execute('SELECT payload FROM event_inbox WHERE source=? AND source_id=?',
                                  (SOURCE, source_id)).fetchone()
                if seen:
                    if json.loads(seen['payload']).get('body') != payload:
                        raise QqSignalError('同一 source_id 不能改内容：' + source_id)
                    duplicated += 1
                    results.append({'source_id': source_id, 'state': 'duplicate'})
                    continue
                identifier = 'event-' + __import__('uuid').uuid4().hex
                seq = self._touch(db, channel, identifier, source_id)
                payload = {'body': payload, 'channel': channel, 'seq': seq,
                           'observed_at': str(item.get('observed_at') or now())}
                db.execute(
                    'INSERT INTO event_inbox(id,generation,type,task_id,source,source_id,causation_id,received,'
                    'priority,payload,state,expires,schema_version,occurred_at,interaction_id,correlation_id) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (identifier, generation, SIGNAL_TYPE, None, SOURCE, source_id, None, now(), 30,
                     json.dumps(payload, ensure_ascii=False), 'signal', None, 1, now(), None, identifier))
                db.execute('INSERT OR REPLACE INTO qq_received VALUES(?,?,?,?,?)',
                           (SOURCE, source_id, identifier, channel, now()))
                accepted += 1
                results.append({'source_id': source_id, 'state': 'accepted',
                                'event_id': identifier, 'generation': seq})
            # 没有新事件时不写事件审计，避免重复批次污染日志。
            final = db.execute("SELECT generation,pending,signals FROM qq_pending WHERE id=?", (SOURCE,)).fetchone()
        return {'accepted': accepted, 'duplicate': duplicated, 'results': results,
                'pending': bool(final['pending']) if final else False,
                'generation': int(final['generation']) if final else 0,
                'channels': json.loads(final['signals']) if final else []}

    # ---- 确认 ----
    def ack(self, generation: int) -> dict:
        if not isinstance(generation, int) or generation < 0:
            raise QqSignalError('generation 必须是非负整数')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM qq_pending WHERE id=?", (SOURCE,)).fetchone()
            if not row:
                return {'state': 'noop', 'generation': 0, 'pending': False}
            current = int(row['generation'])
            if generation < current:
                return {'state': 'kept', 'generation': current, 'handled': generation,
                        'pending': True, 'reason': '处理期间出现新信号，保留 pending'}
            db.execute("UPDATE event_inbox SET state='handled',lease_until=NULL,error=? "
                       "WHERE type=? AND state='signal'", (f'ack:{generation}', SIGNAL_TYPE))
            db.execute("UPDATE qq_pending SET pending=0,signals='[]',updated=? WHERE id=?", (now(), SOURCE))
        return {'state': 'cleared', 'generation': generation, 'pending': False}
