"""共享数据库 Schema 迁移的单一权威入口。

背景：`GoalQuery` 和 `Orchestration` 都曾各自对 `tasks` 表执行 ALTER TABLE，
一旦两边列定义漂移，就会出现"字段存在但语义不同"的隐性缺陷。这里统一收口。

约束：
- 幂等：重复调用不会重复加列；
- 保留原值：只为缺失列补默认，绝不覆盖已有工作空间归属；
- 多进程安全：整个迁移在一个 BEGIN IMMEDIATE 事务内完成；
- 不改语义：不把历史任务统一写成某个工作空间。
"""
from __future__ import annotations

import json

TASK_COLUMNS = (
    ('workspace', 'TEXT'),
    ('isolated', 'INTEGER NOT NULL DEFAULT 0'),
    ('declared_priority', 'INTEGER'),
    ('suggested_priority', 'INTEGER'),
)


def _columns(db, table):
    return {row[1] for row in db.execute('PRAGMA table_info(%s)' % table)}


def ensure_schema(history):
    """把共享表结构补齐到当前版本；返回本次新增的列。"""
    added = []
    with history.db() as db:
        # executescript 会隐式提交，因此建表必须在显式事务之前完成。
        db.executescript("""
            CREATE TABLE IF NOT EXISTS orchestration_state(
              id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL DEFAULT 0,
              payload TEXT NOT NULL);
        """)
        try:
            db.execute('BEGIN IMMEDIATE')  # 多进程并发时串行化列迁移
        except Exception:
            pass
        existing = _columns(db, 'tasks')
        for name, definition in TASK_COLUMNS:
            if name in existing:
                continue
            try:
                db.execute('ALTER TABLE tasks ADD COLUMN %s %s' % (name, definition))
                added.append(name)
            except Exception as error:
                message = str(error).lower()
                if 'duplicate column' not in message and 'already exists' not in message:
                    raise
        # SAMG-3 收尾：目标优先级/期限要能带进通知；被过滤的通知单独记账，
        # 绝不能标成"已投递"。
        notice_columns = {row[1] for row in db.execute('PRAGMA table_info(goal_notices)')}
        if notice_columns:
            if 'filtered_at' not in notice_columns:
                db.execute('ALTER TABLE goal_notices ADD COLUMN filtered_at TEXT')
            if 'filtered_reason' not in notice_columns:
                db.execute('ALTER TABLE goal_notices ADD COLUMN filtered_reason TEXT')
        task_columns = {row[1] for row in db.execute('PRAGMA table_info(tasks)')}
        if task_columns and 'deadline' not in task_columns:
            db.execute('ALTER TABLE tasks ADD COLUMN deadline TEXT')

        # 旧库的 action_barriers 只有三列；切换协议需要 switch_id。
        # 迁移只加列，不清空、不改写已有屏障（旧记录 switch_id 为 NULL，按保守方式对待）。
        barrier_columns = {row[1] for row in db.execute('PRAGMA table_info(action_barriers)')}
        if barrier_columns and 'switch_id' not in barrier_columns:
            db.execute('ALTER TABLE action_barriers ADD COLUMN switch_id TEXT')
        if not db.execute('SELECT 1 FROM orchestration_state WHERE id=1').fetchone():
            db.execute('INSERT INTO orchestration_state(id,version,payload) VALUES(1,0,?)',
                       (json.dumps({'active_goal_id': None, 'proposed_goal_id': None,
                                    'active_since': None, 'active_reason': None,
                                    'last_decision': None, 'candidates': [],
                                    'candidates_built_at': None, 'environment_epoch': 0,
                                    'resume_pointers': {}}),))
        try:
            db.execute('COMMIT')
        except Exception:
            pass  # 未开启显式事务时无需提交
    return added

def ensure_store_schema(store):
    """控制库（control.sqlite3）的迁移入口：目前只涉及动作屏障。"""
    added = []
    with store.db() as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(action_barriers)')}
        if columns and 'switch_id' not in columns:
            db.execute('ALTER TABLE action_barriers ADD COLUMN switch_id TEXT')
            added.append('action_barriers.switch_id')
    return added
