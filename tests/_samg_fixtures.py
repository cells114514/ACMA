"""SAMG 测试共用夹具：真实但隔离的 Checkpoint 证据。

切换协议现在核对"恢复点是否真的属于来源目标线程"，测试因此不能再随手编一个
checkpoint id：这里在临时目录的 checkpoints.sqlite3 里写入与生产同构的最小行
（不含 checkpoint blob，协议只校验归属与存在）。
"""
import sqlite3
from pathlib import Path

CHECKPOINT_DDL = (
    'CREATE TABLE IF NOT EXISTS checkpoints(thread_id TEXT NOT NULL, '
    'checkpoint_ns TEXT NOT NULL DEFAULT "", checkpoint_id TEXT NOT NULL, '
    'parent_checkpoint_id TEXT, type TEXT, checkpoint BLOB, metadata BLOB, '
    'PRIMARY KEY(thread_id, checkpoint_ns, checkpoint_id))'
)


def thread_for(history, goal_id):
    return '%s:%s' % (history.conversation_id, goal_id)


def seed_checkpoint(history, goal_id, checkpoint_id='ckpt-1', checkpoint_ns=''):
    """写入一条属于该目标线程的恢复点，返回它的坐标。"""
    path = Path(history.directory) / 'checkpoints.sqlite3'
    thread = thread_for(history, goal_id)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(CHECKPOINT_DDL)
        conn.execute('INSERT OR REPLACE INTO checkpoints(thread_id,checkpoint_ns,checkpoint_id) '
                     'VALUES(?,?,?)', (thread, checkpoint_ns, checkpoint_id))
        conn.commit()
    finally:
        conn.close()
    return {'path': path, 'thread': thread, 'checkpoint_id': checkpoint_id}


def checkpoint_rows(history):
    path = Path(history.directory) / 'checkpoints.sqlite3'
    if not path.exists():
        return []
    conn = sqlite3.connect(str(path))
    try:
        return [tuple(row) for row in conn.execute(
            'SELECT thread_id,checkpoint_id FROM checkpoints ORDER BY rowid')]
    finally:
        conn.close()


def seed_task(history, goal_id, goal='夹具目标', state='running'):
    """建一条真实任务行（task_runs/event_inbox 都有指向它的外键）。"""
    with history.db() as db:
        db.execute('INSERT OR IGNORE INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                   (goal_id, goal, state, '2026-11-24T00:00:00+00:00'))
    return goal_id


def seed_checkpoint_receipt(history, goal_id, step_id, checkpoint_id, run_id, thread=None):
    """模拟执行侧的 Checkpoint 写入回执：`events` 里一条 kind='checkpoint_write' 的行。

    4a 的首次绑定现在必须有这条回执（`bind_checkpoint(proof=...)`）；没有回执时
    调度侧不会自行把"同线程存在的 Checkpoint"挂到某个 run 上。
    """
    import json as _json

    thread = thread or thread_for(history, goal_id)
    payload = {'goal_id': goal_id, 'step_id': step_id, 'checkpoint_id': checkpoint_id,
               'run_id': run_id, 'thread_id': thread}
    with history.db() as db:
        sequence = db.execute(
            'INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
            (goal_id, '2026-11-24T00:00:00+00:00', 'checkpoint_write',
             _json.dumps(payload, ensure_ascii=False))).lastrowid
    return {**payload, 'event_seq': sequence}


def seed_evidence_event(history, goal_id, step_id=None, kind='native_tool_result',
                        run_id=None, tool='run_command', result=None, data=None):
    """写一条可以当"完成证据"的账本事件（默认是成功的工具执行结果）。

    投影现在只认"受信执行结果 + 同目标/步骤/获准 run"，所以夹具必须写出
    与生产同构的 `native_tool_result`（task_id/run_id/step_id/tool/result 齐全）。
    """
    import json as _json

    if data is None:
        if run_id is None:
            with history.db() as db:
                row = db.execute('SELECT id FROM task_runs WHERE task_id=? '
                                 'ORDER BY rowid DESC LIMIT 1', (goal_id,)).fetchone()
                run_id = row[0] if row else None
        payload = {'kind': kind, 'task_id': goal_id, 'run_id': run_id, 'tool': tool,
                   'call_id': 'call-fixture-%d' % (abs(hash((goal_id, step_id, kind))) % 100000),
                   'step_id': step_id,
                   'result': result if result is not None else
                   {'state': 'succeeded', 'effect': 'confirmed',
                    'dispatched': True, 'verification': {'status': 'confirmed'}}}
    else:
        payload = data
    with history.db() as db:
        return db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                          (goal_id, '2026-11-24T00:00:00+00:00', kind,
                           _json.dumps(payload, ensure_ascii=False))).lastrowid


def seed_run(history, goal_id, run_id='run-1', state='running', route_state='running'):
    """造一条真实 run 记录 + 它的入口事件，并把路由指向这次 run。

    切换协议现在要求结算目标（run/入口事件）确实属于来源目标且是**当次** run，
    所以夹具必须是账本里的真行，不能只在参数里写个字符串。
    """
    from acma.event_runtime import EventRuntime

    EventRuntime(history)          # 建 event_inbox/task_routes/task_runs（生产同一入口）
    seed_task(history, goal_id, state=route_state)
    event_id = 'event-%s' % run_id
    with history.db() as db:
        generation = db.execute("SELECT value FROM settings WHERE key='conversation_id'"
                                ).fetchone()[0]
        db.execute(
            'INSERT OR IGNORE INTO event_inbox(id,generation,type,task_id,source,source_id,'
            'received,priority,payload,state,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (event_id, generation, 'web.message', goal_id, 'web_gui', 'fixture:' + event_id,
             '2026-11-24T00:00:00+00:00', 20, '{"text":"夹具目标"}', 'claimed', 1))
        db.execute(
            'INSERT OR REPLACE INTO task_runs(id,task_id,event_id,state,started,finished,'
            'budget_seconds,snapshot) VALUES(?,?,?,?,?,?,?,?)',
            (run_id, goal_id, event_id, state, '2026-11-24T00:00:00+00:00', None, 300, None))
        db.execute('UPDATE task_routes SET state=?,active_run=? WHERE task_id=?',
                   (route_state, run_id, goal_id))
        db.execute('UPDATE tasks SET state=? WHERE id=?', (route_state, goal_id))
    return {'run_id': run_id, 'event_id': event_id, 'state': state}


def finish_run(history, goal_id, run_id, state='cancelled'):
    with history.db() as db:
        db.execute("UPDATE task_runs SET state=?,finished=? WHERE id=?",
                   (state, '2026-11-24T01:00:00+00:00', run_id))
        db.execute('UPDATE task_routes SET active_run=NULL WHERE task_id=? AND active_run=?',
                   (goal_id, run_id))


def seed_legacy_database(path, *, tasks=2):
    """造一个"旧生产库"：只有 SAMG 之前的表、真实历史行、没有 scheduler_*。

    用来替代"复制固定路径真实账本"的迁移测试。
    """
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript('''
            CREATE TABLE tasks(id TEXT PRIMARY KEY, goal TEXT, state TEXT, created TEXT,
                               finished TEXT, result TEXT, legacy_session TEXT UNIQUE);
            CREATE TABLE task_routes(task_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                               active_run TEXT, version INTEGER NOT NULL DEFAULT 0,
                               generation TEXT);
            CREATE TABLE task_runs(id TEXT PRIMARY KEY, task_id TEXT, event_id TEXT,
                               state TEXT, started TEXT, finished TEXT,
                               budget_seconds INTEGER, snapshot TEXT);
            CREATE TABLE messages(id TEXT PRIMARY KEY, task_id TEXT, role TEXT, text TEXT, time TEXT);
            CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, time TEXT,
                               kind TEXT, data TEXT);
            CREATE TABLE goal_notices(seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                               goal_id TEXT NOT NULL, goal_state TEXT,
                               goal_version INTEGER NOT NULL DEFAULT 0, source TEXT,
                               priority INTEGER, created TEXT NOT NULL, delivered_at TEXT,
                               delivery_run TEXT);
            CREATE TABLE event_inbox(id TEXT PRIMARY KEY, generation TEXT, type TEXT,
                               task_id TEXT, source TEXT, source_id TEXT, payload TEXT,
                               state TEXT, owner TEXT, lease_until REAL, attempts INTEGER DEFAULT 0,
                               priority INTEGER DEFAULT 20, received TEXT, expires REAL, error TEXT);
            CREATE TABLE model_loop_lease(id INTEGER PRIMARY KEY CHECK(id=1), instance_id TEXT,
                               owner_id TEXT, fencing_token INTEGER NOT NULL DEFAULT 0,
                               process_id INTEGER, acquired_at TEXT, heartbeat_at TEXT,
                               expires_at REAL, active_goal_id TEXT,
                               state TEXT NOT NULL DEFAULT 'free', note TEXT);
            INSERT INTO model_loop_lease(id,fencing_token,state) VALUES(1,0,'free');
        ''')
        for index in range(tasks):
            task_id = 'task-legacy-%d' % index
            conn.execute('INSERT INTO tasks(id,goal,state,created) VALUES(?,?,?,?)',
                         (task_id, '历史目标 %d' % index, 'answered', '2026-11-01T00:00:00+00:00'))
            conn.execute('INSERT INTO task_routes(task_id,state,version) VALUES(?,?,?)',
                         (task_id, 'answered', 1))
            conn.execute('INSERT INTO messages(id,task_id,role,text,time) VALUES(?,?,?,?,?)',
                         ('m-%d' % index, task_id, 'user', '历史消息 %d' % index,
                          '2026-11-01T00:00:00+00:00'))
            conn.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                         (task_id, '2026-11-01T00:00:00+00:00', 'legacy_event', '{}'))
        conn.commit()
    finally:
        conn.close()
    return path
