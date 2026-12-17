"""SAMG-4b 异步候选规划 Worker v2（默认关闭，未挂正式调度）。

相对 v1 修正的四类正确性问题：

1. **终止路径加栅栏**：`_finish()` / `_commit_candidate()` 的 UPDATE 都带
   `job_id + claim_epoch + state='running' + worker_id + lease_until>now`，
   与发布候选在同一事务内完成。被取消、被新 owner 接管、租约过期的 worker
   **既不能写终态也不能发布候选**；重复发布幂等（无新行）。
2. **冻结在入队**：`enqueue_*()` 在同一事务里冻结有界上下文（目标原文截断、
   计划代次、dirty_seq、run、路由 state/generation、步骤摘要）。调用 planner **前**
   先比对权威状态，不一致 ⇒ 零次 planner 调用；planner 返回后**发布事务内**再比对一次，
   不一致 ⇒ 不落候选。
3. **过期 running 有明确结局**：租约过期的 attempt 标记 `abandoned/outcome_unknown`，
   **不自动重放**（后端可能已收到调用）；需要人/上层决定。
4. **两类作业分离**：`scan_new_goals()` 只处理**新建/编辑过的目标**（即使还没有
   StepStore 投影也能规划）；`scan_rerank()` 只处理 `dirty_seq` 前进（重排信号）。
   默认 `scan()` 只做前者 ⇒ 每次 checkpoint/步骤推进不会触发新规划。

仍未做：4c 排序/派发、异步 Checkpoint 回执、正式调度接入。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_jobs(
  job_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  goal_id TEXT NOT NULL,
  job_key TEXT NOT NULL,
  state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  claim_epoch INTEGER NOT NULL DEFAULT 0,
  worker_id TEXT,
  lease_until REAL,
  ctx TEXT,
  outcome TEXT,
  reason TEXT,
  created TEXT NOT NULL,
  updated TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS candidate_jobs_key ON candidate_jobs(job_key);
CREATE INDEX IF NOT EXISTS candidate_jobs_state ON candidate_jobs(state, lease_until);
CREATE TABLE IF NOT EXISTS candidate_plans(
  goal_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  claim_epoch INTEGER NOT NULL,
  plan_revision INTEGER NOT NULL,
  dirty_seq INTEGER NOT NULL,
  version INTEGER NOT NULL,
  payload TEXT NOT NULL,
  verdict TEXT NOT NULL,
  created TEXT NOT NULL,
  PRIMARY KEY(goal_id, job_id, version));
CREATE UNIQUE INDEX IF NOT EXISTS candidate_plans_job ON candidate_plans(job_id);
CREATE TABLE IF NOT EXISTS candidate_planner_meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candidate_watermark(
  goal_id TEXT PRIMARY KEY,
  goal_fingerprint TEXT,
  dirty_seq_seen INTEGER NOT NULL DEFAULT -1,
  updated TEXT NOT NULL);
"""

MAX_STEPS = 12
MAX_TITLE = 200
MAX_ESTIMATED_COST = 1e6
MAX_GOAL_TEXT = 2000

TERMINAL = {'done', 'failed', 'cancelled', 'superseded', 'abandoned'}
# 只有这些路由状态才值得规划；终态（verified/answered/needs_review/error/cancelled…）
# 与历史目标一律不进规划队列。
PLANNABLE_ROUTE_STATES = ('queued', 'running', 'waiting_event', 'waiting_continue',
                          'paused_by_user')
SCAN_BATCH = 20          # 单次扫描最多入队/推进多少个目标
BASELINE_KEY = 'baseline_at'


def _now():
    return datetime.now(timezone.utc).isoformat()


def _epoch():
    return time.time()


def content_of(db, generation, goal_id, base_text, supplement_budget=800,
               supplement_chars=300):
    """同连接纯读：权威内容 = 原目标 + 已接纳补充（与 enqueue 完全同一口径）。

    不建连接、不建表、不做迁移；调用方只需已有 db 与当前代际。
    """
    import hashlib as _hashlib
    supplements = CandidatePlanner._accepted_supplements(db, goal_id, generation)
    kept, used = [], 0
    for item in reversed(supplements):
        text = item['text'][:int(supplement_chars)]
        if used + len(text) > int(supplement_budget):
            remainder = int(supplement_budget) - used
            if remainder <= 0:
                break
            text = text[:remainder]
        kept.append(text)
        used += len(text)
    kept.reverse()
    digest = _hashlib.sha1(((base_text or '') + '\n--\n' + '\n--\n'.join(kept))
                           .encode('utf-8')).hexdigest()[:16]
    identity = '%s:s%d:%s' % (digest, len(kept),
                              _hashlib.sha1('|'.join(kept).encode('utf-8')).hexdigest()[:8]
                              if kept else '')
    text = (base_text or '') + (('\n[补充]\n' + '\n'.join(kept)) if kept else '')
    return {'text': text, 'identity': identity, 'supplements': kept}


def fingerprint(text, content_revision=None):
    """目标身份 = 正文指纹 + **用户内容修订**。

    只用 `task_routes.version` 会把 queue→running、pause/resume、yield 这类普通流转
    当成"编辑"从而触发重新规划，与"新/编辑目标"的分离设计相反。因此这里改用权威的
    **用户内容修订**（该目标用户消息的最大 rowid，见 `content_revision`）：
    - 用户重新编辑目标 ⇒ 新消息 ⇒ 修订前进 ⇒ 重新规划（A→B→A 回到同正文也成立）；
    - 纯路由跳转 ⇒ 用户消息不变 ⇒ 身份不变 ⇒ **不入队**。
    没有用户消息历史时退回"正文指纹"（仍能反映正文编辑）。
    """
    digest = hashlib.sha1((text or '').encode('utf-8')).hexdigest()[:16]
    if content_revision:
        return '%s:u%s' % (digest, content_revision)
    return '%s:-' % digest


class PlanningError(ValueError):
    """planner 输出不合规（schema/依赖/估时/长度）。"""


def validate_candidate(plan, known_steps=None):
    """严格校验 planner 输出：结构、id 唯一、依赖存在且无环、估时有界、长度受限。"""
    from .p3_state import STEP_ID_PATTERN

    if not isinstance(plan, dict):
        raise PlanningError('candidate_not_object')
    steps = plan.get('steps')
    if not isinstance(steps, list) or not steps:
        raise PlanningError('candidate_steps_missing')
    if len(steps) > MAX_STEPS:
        raise PlanningError('candidate_too_many_steps')
    ids = []
    for step in steps:
        if not isinstance(step, dict):
            raise PlanningError('candidate_step_not_object')
        step_id = step.get('id')
        if not isinstance(step_id, str) or not re.fullmatch(STEP_ID_PATTERN, step_id):
            raise PlanningError('candidate_step_id_invalid')
        title = step.get('title') or ''
        if not isinstance(title, str) or len(title) > MAX_TITLE:
            raise PlanningError('candidate_step_title_invalid')
        cost = step.get('estimated_cost')
        if cost is not None and (not isinstance(cost, (int, float)) or cost < 0
                                 or cost > MAX_ESTIMATED_COST):
            raise PlanningError('candidate_step_cost_invalid')
        depends = step.get('depends_on') or step.get('dependencies') or []
        if not isinstance(depends, list) or any(not isinstance(d, str) for d in depends):
            raise PlanningError('candidate_step_dependencies_invalid')
        ids.append(step_id)
    if len(set(ids)) != len(ids):
        raise PlanningError('candidate_duplicate_step_id')
    known = set(known_steps or []) | set(ids)
    for step in steps:
        for dep in (step.get('depends_on') or step.get('dependencies') or []):
            if dep not in known:
                raise PlanningError('candidate_unknown_dependency:%s' % dep)
    graph = {step['id']: list(step.get('depends_on') or step.get('dependencies') or [])
             for step in steps}
    state = {}

    def visit(node):
        if state.get(node) == 'done':
            return
        if state.get(node) == 'visiting':
            raise PlanningError('candidate_dependency_cycle')
        state[node] = 'visiting'
        for dep in graph.get(node, []):
            visit(dep)
        state[node] = 'done'

    for node in graph:
        visit(node)
    return {'steps': [{'id': step['id'], 'title': (step.get('title') or '')[:MAX_TITLE],
                       'estimated_cost': step.get('estimated_cost'),
                       'depends_on': list(step.get('depends_on') or step.get('dependencies') or [])}
                      for step in steps]}


class CandidatePlanner:
    """后台候选规划 worker：注入 planner，默认不启动任何线程。"""

    def __init__(self, history, planner, worker_id=None, lease_seconds=30.0,
                 context_limit=200, goal_text_limit=MAX_GOAL_TEXT, batch_limit=SCAN_BATCH,
                 supplement_budget=800, supplement_chars=300):
        self.history = history
        self.planner = planner
        self.worker_id = worker_id or 'planner-%s' % uuid.uuid4().hex[:8]
        self.lease_seconds = float(lease_seconds)
        self.context_limit = int(context_limit)
        self.goal_text_limit = int(goal_text_limit)
        self.batch_limit = int(batch_limit)
        self.supplement_budget = int(supplement_budget)   # 补充总预算（字符）
        self.supplement_chars = int(supplement_chars)     # 单条补充上限
        self.active = True          # False ⇒ 不再领取新作业（停止/关闭时使用）
        with history.db() as db:
            db.executescript(SCHEMA)
            for column, decl in (('active_step_id', 'TEXT'),
                                 ('dirty_seq', 'INTEGER NOT NULL DEFAULT 0')):
                try:
                    db.execute('ALTER TABLE scheduler_goals ADD COLUMN %s %s' % (column, decl))
                except Exception:
                    pass

    # ---------- 权威状态（一次连接、一次事务内读完，避免两次 SELECT 不一致） ----------
    def _authoritative(self, db, goal_id):
        task = db.execute('SELECT id, goal, state FROM tasks WHERE id=?', (goal_id,)).fetchone()
        if task is None:
            return None
        route = db.execute('SELECT state, generation, version FROM task_routes WHERE task_id=?',
                           (goal_id,)).fetchone()
        try:
            goal = db.execute('SELECT plan_revision, coalesce(dirty_seq,0) AS dirty_seq, run_id, '
                              'active_step_id FROM scheduler_goals WHERE goal_id=?',
                              (goal_id,)).fetchone()
        except Exception:
            goal = None          # 没有调度投影（纯对话账本）：按"未投影"处理，仍可规划
        content = self._content(db, goal_id, task['goal'] or '')
        return {'goal_id': goal_id,
                'goal_text': (content['text'] or '')[:self.goal_text_limit],
                'base_goal': (task['goal'] or '')[:self.goal_text_limit],
                'supplements': content['supplements'],
                'supplement_budget': int(getattr(self, 'supplement_budget', 800)),
                'supplement_chars': int(getattr(self, 'supplement_chars', 300)),
                'goal_fingerprint': content['identity'],
                'task_state': task['state'],
                'route_state': route['state'] if route else None,
                'route_generation': route['generation'] if route else None,
                'route_version': route['version'] if route else None,
                'plan_revision': int(goal['plan_revision']) if goal else None,
                'dirty_seq': int(goal['dirty_seq']) if goal else None,
                'run_id': goal['run_id'] if goal else None,
                'active_step_id': goal['active_step_id'] if goal else None}

    @staticmethod
    def _accepted_supplements(db, goal_id, generation):
        """已接纳补充：**以 `user_supplement` 事件为权威**（覆盖转发分支）。

        生产有两条补充路径：
        - 普通补充：`amend()` 既写 `user_supplement` 事件，也写一条 `messages(link_kind='supplement')`；
        - 转发补充（`source_message_id` 分支）：**只写事件、不写 messages 行**。
        所以只读 messages 会漏掉转发补充，这里统一从事件读，并用 inbox 归属/代际/状态做接纳判定。
        任何无法证明归属的事件（无 event_id、跨任务、别的代际、未接纳状态）一律跳过。
        """
        try:
            rows = [dict(r) for r in db.execute(
                "SELECT seq, data FROM events WHERE task_id=? AND kind='user_supplement' "
                'ORDER BY seq DESC LIMIT 8', (goal_id,))]
        except Exception:
            return []
        accepted = []
        for row in rows:
            try:
                payload = json.loads(row['data'] or '{}')
            except ValueError:
                continue
            text = payload.get('text')
            event_id = payload.get('event_id') or payload.get('id')
            if not isinstance(text, str) or not text.strip() or not event_id:
                continue
            if payload.get('task_id') not in (None, goal_id):
                continue
            try:
                inbox = db.execute('SELECT generation, task_id, state FROM event_inbox WHERE id=?',
                                   (event_id,)).fetchone()
            except Exception:
                inbox = None
            if not inbox or inbox['task_id'] != goal_id:
                continue
            if generation and inbox['generation'] != generation:
                continue
            if inbox['state'] not in {'handled', 'received'}:
                continue
            accepted.append({'revision': int(row['seq']), 'text': text})
        accepted.reverse()                    # 时间正序
        return accepted

    def _content(self, db, goal_id, base_text):
        return content_of(db, str(self.history.conversation_id), goal_id, base_text,
                          getattr(self, 'supplement_budget', 800),
                          getattr(self, 'supplement_chars', 300))

    @staticmethod
    def identity_of(text, supplements):
        digest = hashlib.sha1((text or '').encode('utf-8')).hexdigest()[:16]
        return '%s:s%d:%s' % (digest, len(supplements or []),
                              hashlib.sha1('|'.join(supplements or []).encode('utf-8')).hexdigest()[:8])

    def _steps(self, db, goal_id):
        try:
            return [dict(row) for row in db.execute(
            'SELECT step_id,status,version,plan_revision FROM scheduler_steps '
            'WHERE goal_id=? ORDER BY step_id LIMIT ?', (goal_id, self.context_limit))]
        except Exception:
            return []

    # ---------- 入队（原子 + 去重 + 冻结上下文） ----------
    def _enqueue(self, goal_id, kind, extra_key='', compare=('goal_fingerprint',)):
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                state = self._authoritative(db, goal_id)
                if state is None:
                    db.execute('ROLLBACK')
                    return None
                if kind == 'plan':
                    key = 'plan:%s:%s' % (goal_id, state['goal_fingerprint'])
                else:
                    key = 'rerank:%s:%s:%s' % (goal_id, state['plan_revision'],
                                               state['dirty_seq'])
                db.execute('INSERT OR IGNORE INTO candidate_jobs(job_id,kind,goal_id,job_key,state,'
                           'attempts,claim_epoch,worker_id,lease_until,ctx,outcome,reason,'
                           'created,updated) VALUES(?,?,?,?,?,0,0,NULL,NULL,?,NULL,NULL,?,?)',
                           ('job-%s' % uuid.uuid4().hex, kind, goal_id, key, 'queued',
                            json.dumps({'frozen': state, 'steps': self._steps(db, goal_id),
                                        'compare': list(compare)}, ensure_ascii=False),
                            _now(), _now()))
                row = db.execute('SELECT * FROM candidate_jobs WHERE job_key=?', (key,)).fetchone()
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return dict(row) if row else None

    def enqueue_plan_job(self, goal_id):
        """新建/编辑目标（不要求已有 StepStore 投影）。"""
        return self._enqueue(goal_id, 'plan', compare=('goal_fingerprint',))

    def enqueue_rerank_job(self, goal_id):
        """重排信号：plan_revision + dirty_seq。"""
        return self._enqueue(goal_id, 'rerank', compare=('plan_revision', 'dirty_seq'))

    # ---------- 两类扫描 ----------
    # ---------- baseline（首次 opt-in 不一扫全部历史） ----------
    def baseline(self):
        with self.history.db() as db:
            row = db.execute('SELECT value FROM candidate_planner_meta WHERE key=?',
                             (BASELINE_KEY,)).fetchone()
            if row:
                return row['value']
            stamp = _now()
            db.execute('INSERT OR IGNORE INTO candidate_planner_meta(key,value) VALUES(?,?)',
                       (BASELINE_KEY, stamp))
            row = db.execute('SELECT value FROM candidate_planner_meta WHERE key=?',
                             (BASELINE_KEY,)).fetchone()
            return row['value']

    # ---------- 扫描（单事务：入队 + 原子推进 watermark） ----------
    # ---------- 游标（可前进，避免固定前缀饥饿） ----------
    def _cursor(self, db, key, default=''):
        row = db.execute('SELECT value FROM candidate_planner_meta WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default

    def _set_cursor(self, db, key, value):
        db.execute('INSERT INTO candidate_planner_meta(key,value) VALUES(?,?) '
                   'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))

    def _consider(self, db, row, cutoff, jobs):
        """单行处理：登记历史 / 入队新编辑；返回是否已消费本 tick 的配额。"""
        current = row['identity']
        if row['seen'] == current:
            return False
        if not row['tracked'] and str(row['created']) < str(cutoff):
            # 首次启用：历史目标只登记，不规划、不外发
            db.execute('INSERT OR IGNORE INTO candidate_watermark(goal_id,goal_fingerprint,'
                       'dirty_seq_seen,updated) VALUES(?,?,-1,?)',
                       (row['goal_id'], current, _now()))
            return False
        job = self._insert_job(db, row['goal_id'], 'plan',
                               'plan:%s:%s' % (row['goal_id'], current),
                               ('goal_fingerprint',))
        db.execute('INSERT INTO candidate_watermark(goal_id,goal_fingerprint,dirty_seq_seen,updated) '
                   'VALUES(?,?,coalesce((SELECT dirty_seq_seen FROM candidate_watermark '
                   'WHERE goal_id=?),-1),?) ON CONFLICT(goal_id) DO UPDATE SET '
                   'goal_fingerprint=excluded.goal_fingerprint,updated=excluded.updated',
                   (row['goal_id'], current, row['goal_id'], _now()))
        if job:
            jobs.append(job)
        return True

    def scan_new_goals(self, created_after=None):
        """一次短事务内：**创建游标**推进 + 有界**编辑巡检**，二者都单调前进。

        - 创建游标 `(created,id)`：已见历史再长也不会饿死后续新目标（每 tick 前进）；
        - 编辑巡检 `id` 游标：历史目标被编辑（正文/路由版本变化）最终可达；
        - 每 tick 的工作量上限 = `batch_limit`（入队数）与 `batch_limit*10`（取数）；
        - 首次启用仍只登记历史，不外发。
        """
        cutoff = created_after or self.baseline()
        generation = str(self.history.conversation_id)
        placeholders = ','.join('?' for _ in PLANNABLE_ROUTE_STATES)
        select = ('SELECT t.id AS goal_id, t.goal AS goal_text, r.state AS route_state, '
                  '       coalesce(w.goal_fingerprint, \'\') AS seen, '
                  '       CASE WHEN w.goal_id IS NULL THEN 0 ELSE 1 END AS tracked, '
                  '       coalesce(t.created, \'\') AS created, r.version AS route_version '
                  'FROM tasks t JOIN task_routes r ON r.task_id=t.id '
                  'LEFT JOIN candidate_watermark w ON w.goal_id=t.id '
                  "WHERE coalesce(r.generation,'')=? ")
        params = [generation]
        state_filter = ' AND r.state IN (' + placeholders + ') '
        state_params = list(PLANNABLE_ROUTE_STATES)
        jobs = []
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                page = self.batch_limit * 10
                # 1) 创建游标：只看游标之后的新行
                cursor = self._cursor(db, 'scan_cursor_created')
                rows = [dict(r) for r in db.execute(
                    select + state_filter + 'AND (coalesce(t.created,\'\') || \'#\' || t.id) > ? '
                             'ORDER BY t.created, t.id LIMIT ?',
                    params + state_params + [cursor, page])]
                for row in rows:
                    row['identity'] = self._content(db, row['goal_id'], row['goal_text'] or '')['identity']
                    cursor = '%s#%s' % (row['created'], row['goal_id'])
                    if len(jobs) < self.batch_limit:
                        self._consider(db, row, cutoff, jobs)
                self._set_cursor(db, 'scan_cursor_created', cursor)
                # 2) 编辑巡检：按 id 游标扫全量（有界），结束后回绕
                # 编辑巡检**不限可规划状态**：yielded/paused 的目标也可能被用户编辑；
                # 只排除真正的终态路由状态（避免向历史/已完成目标发请求）。
                sweep = self._cursor(db, 'scan_sweep_id')
                rows = [dict(r) for r in db.execute(
                    select + "AND t.id > ? AND r.state NOT IN "
                             "('cancelled','verified','answered','error','needs_review') "
                             'ORDER BY t.id LIMIT ?', params + [sweep, page])]
                for row in rows:
                    row['identity'] = self._content(db, row['goal_id'], row['goal_text'] or '')['identity']
                    sweep = row['goal_id']
                    if len(jobs) < self.batch_limit:
                        self._consider(db, row, cutoff, jobs)
                self._set_cursor(db, 'scan_sweep_id', '' if len(rows) < page else sweep)
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return jobs

    def scan_rerank(self):
        """`dirty_seq` 前进 ⇒ 重排作业；watermark 单调（只升不降），同一事务内推进。

        没有调度投影表（例如纯对话账本）时直接返回空，不报错。
        """
        import sqlite3 as _sqlite3
        with self.history.db() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='scheduler_goals'").fetchone()
        if not exists:
            return []
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                rows = [dict(r) for r in db.execute(
                    'SELECT g.goal_id, coalesce(g.dirty_seq,0) AS dirty_seq, '
                    '       coalesce(w.dirty_seq_seen,-1) AS seen '
                    'FROM scheduler_goals g LEFT JOIN candidate_watermark w '
                    '  ON w.goal_id=g.goal_id '
                    'WHERE coalesce(g.dirty_seq,0) > coalesce(w.dirty_seq_seen,-1) '
                    'ORDER BY g.goal_id LIMIT ?', (self.batch_limit,))]
                jobs = []
                for row in rows:
                    job = self._insert_job(db, row['goal_id'], 'rerank',
                                           'rerank:%s:%s:%s' % (row['goal_id'],
                                                                self._plan_revision(db, row['goal_id']),
                                                                row['dirty_seq']),
                                           ('plan_revision', 'dirty_seq'))
                    db.execute('INSERT INTO candidate_watermark(goal_id,goal_fingerprint,'
                               'dirty_seq_seen,updated) VALUES(?,coalesce((SELECT goal_fingerprint '
                               'FROM candidate_watermark WHERE goal_id=?),NULL),?,?) '
                               'ON CONFLICT(goal_id) DO UPDATE SET '
                               'dirty_seq_seen=MAX(coalesce(candidate_watermark.dirty_seq_seen,-1),'
                               'excluded.dirty_seq_seen),updated=excluded.updated',
                               (row['goal_id'], row['goal_id'], row['dirty_seq'], _now()))
                    if job:
                        jobs.append(job)
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return jobs

    def scan(self):
        """默认只做“新/编辑目标”规划；重排需显式 `scan_rerank()`。"""
        return self.scan_new_goals()

    @staticmethod
    def _plan_revision(db, goal_id):
        row = db.execute('SELECT plan_revision FROM scheduler_goals WHERE goal_id=?',
                         (goal_id,)).fetchone()
        return int(row['plan_revision']) if row else None

    def _insert_job(self, db, goal_id, kind, job_key, compare):
        """在同一事务内冻结上下文并入队；同 key 已存在则返回 None（精确去重）。"""
        state = self._authoritative(db, goal_id)
        if state is None:
            return None
        db.execute('INSERT OR IGNORE INTO candidate_jobs(job_id,kind,goal_id,job_key,state,'
                   'attempts,claim_epoch,worker_id,lease_until,ctx,outcome,reason,'
                   'created,updated) VALUES(?,?,?,?,?,0,0,NULL,NULL,?,NULL,NULL,?,?)',
                   ('job-%s' % uuid.uuid4().hex, kind, goal_id, job_key, 'queued',
                    json.dumps({'frozen': state, 'steps': self._steps(db, goal_id),
                                'compare': list(compare)}, ensure_ascii=False),
                    _now(), _now()))
        row = db.execute('SELECT * FROM candidate_jobs WHERE job_key=?', (job_key,)).fetchone()
        return dict(row) if row and row['state'] == 'queued' else None

    # ---------- claim / lease ----------
    def claim(self, *, job_id=None):
        if not self.active:
            return None
        now = _epoch()
        scope = ' AND job_id=?' if job_id is not None else ''
        extra = (job_id,) if job_id is not None else ()
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                row = db.execute("SELECT * FROM candidate_jobs WHERE state='running' "
                                 'AND coalesce(lease_until,0) < ?' + scope,
                                 (now,) + extra).fetchone()
                if row:
                    # 过期 attempt：后端可能已收到调用 ⇒ 不自动重放
                    db.execute("UPDATE candidate_jobs SET state='abandoned', "
                               "outcome='outcome_unknown', reason='lease_expired_no_replay', "
                               'lease_until=NULL, updated=? WHERE job_id=? AND claim_epoch=?',
                               (_now(), row['job_id'], row['claim_epoch']))
                row = db.execute("SELECT * FROM candidate_jobs WHERE state='queued' "
                                 + ('' if job_id is None else 'AND job_id=? ')
                                 + 'ORDER BY created LIMIT 1',
                                 extra).fetchone()
                if not row:
                    db.execute('COMMIT')
                    return None
                job = dict(row)
                epoch = int(job['claim_epoch']) + 1
                updated = db.execute(
                    "UPDATE candidate_jobs SET state='running', attempts=attempts+1, "
                    'claim_epoch=?, worker_id=?, lease_until=?, updated=? '
                    "WHERE job_id=? AND state='queued'",
                    (epoch, self.worker_id, now + self.lease_seconds, _now(), job['job_id']))
                if updated.rowcount != 1:
                    db.execute('ROLLBACK')
                    return None
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        job.update(state='running', claim_epoch=epoch, worker_id=self.worker_id,
                   lease_until=now + self.lease_seconds)
        return job

    # ---------- 冻结上下文比对 ----------
    def _compare(self, frozen, current, fields):
        problems = []
        for field in fields:
            if frozen.get(field) != current.get(field):
                problems.append(field)
        return problems

    def _current(self, goal_id):
        with self.history.db() as db:
            state = self._authoritative(db, goal_id)
            if state is None:
                return None
            state['steps'] = self._steps(db, goal_id)
        return state

    # ---------- 执行一步 ----------
    def run_once(self, timeout_seconds=None, *, job_id=None):
        job = self.claim(job_id=job_id) if job_id is not None else self.claim()
        if job is None:
            return {'status': 'idle'}
        frozen_blob = json.loads(job.get('ctx') or '{}')
        frozen = frozen_blob.get('frozen') or {}
        fields = frozen_blob.get('compare') or ['goal_fingerprint']
        current = self._current(job['goal_id'])
        if current is None:
            return self._finish(job, 'failed', 'goal_missing')
        problems = self._compare(frozen, current, fields)
        if problems:
            return self._finish(job, 'superseded', 'stale_before_invoke:' + ','.join(problems))
        context = {**frozen, 'steps': frozen_blob.get('steps') or [],
                   'job_id': job['job_id'], 'kind': job['kind']}
        started = _epoch()
        try:
            candidate = validate_candidate(self.planner(context),
                                           [s['step_id'] for s in context['steps']])
        except PlanningError as error:
            return self._finish(job, 'failed', str(error))
        except Exception as error:
            return self._finish(job, 'failed', 'planner_error:%s' % type(error).__name__)
        if timeout_seconds is not None and _epoch() - started > timeout_seconds:
            return self._finish(job, 'failed', 'planner_timeout')
        return self._publish(job, frozen, fields, candidate)

    def _guard_sql(self):
        return ("job_id=? AND claim_epoch=? AND state='running' AND worker_id=? "
                'AND lease_until > ?')

    def _finish(self, job, state, reason, outcome=None):
        with self.history.db() as db:
            changed = db.execute(
                'UPDATE candidate_jobs SET state=?, outcome=coalesce(?, outcome), reason=?, '
                'lease_until=NULL, updated=? WHERE ' + self._guard_sql(),
                (state, outcome, reason, _now(), job['job_id'], int(job['claim_epoch']),
                 self.worker_id, _epoch())).rowcount
        return {'status': state if changed else 'fenced', 'reason': reason,
                'job_id': job['job_id'], 'applied': bool(changed)}

    def _publish(self, job, frozen, fields, candidate):
        """发布事务：栅栏 + 版本比对 + 幂等插入，全在同一事务内。"""
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                owned = db.execute('SELECT 1 FROM candidate_jobs WHERE ' + self._guard_sql(),
                                   (job['job_id'], int(job['claim_epoch']), self.worker_id,
                                    _epoch())).fetchone()
                if not owned:
                    db.execute('ROLLBACK')
                    return {'status': 'fenced', 'reason': 'claim_lost', 'job_id': job['job_id'],
                            'applied': False}
                current = self._authoritative(db, job['goal_id'])
                if current is None:
                    db.execute('ROLLBACK')
                    return self._finish(job, 'failed', 'goal_missing')
                problems = self._compare(frozen, current, fields)
                if problems:
                    db.execute('ROLLBACK')
                    return self._finish(job, 'superseded',
                                        'stale_candidate:' + ','.join(problems))
                existing = db.execute('SELECT version FROM candidate_plans WHERE job_id=?',
                                      (job['job_id'],)).fetchone()
                if existing:
                    db.execute("UPDATE candidate_jobs SET state='done', lease_until=NULL, "
                               'updated=? WHERE ' + self._guard_sql(),
                               (_now(), job['job_id'], int(job['claim_epoch']),
                                self.worker_id, _epoch()))
                    db.execute('COMMIT')
                    return {'status': 'duplicate', 'job_id': job['job_id'],
                            'version': int(existing['version']), 'applied': False}
                version = 1
                db.execute('INSERT INTO candidate_plans(goal_id,job_id,claim_epoch,plan_revision,'
                           'dirty_seq,version,payload,verdict,created) VALUES(?,?,?,?,?,?,?,?,?)',
                           (job['goal_id'], job['job_id'], int(job['claim_epoch']),
                            int(current['plan_revision'] or 0), int(current['dirty_seq'] or 0),
                            version, json.dumps(candidate, ensure_ascii=False), 'candidate', _now()))
                db.execute("UPDATE candidate_jobs SET state='done', outcome='candidate', "
                           'lease_until=NULL, updated=? WHERE ' + self._guard_sql(),
                           (_now(), job['job_id'], int(job['claim_epoch']), self.worker_id,
                            _epoch()))
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return {'status': 'done', 'job_id': job['job_id'], 'version': version,
                'plan_revision': current['plan_revision'], 'dirty_seq': current['dirty_seq'],
                'applied': True}

    def cancel_running(self, worker_id=None):
        """把本 worker 的在途作业置为 cancelled（停止后不再发布迟到候选）。"""
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT job_id FROM candidate_jobs WHERE state='running' AND worker_id=?",
                (worker_id or self.worker_id,))]
            for row in rows:
                db.execute("UPDATE candidate_jobs SET state='cancelled', outcome='cancelled', "
                           "reason='worker_stopped', lease_until=NULL, updated=? "
                           "WHERE job_id=? AND state='running'", (_now(), row['job_id']))
        return len(rows)

    # ---------- 取消 ----------
    def cancel(self, goal_id):
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT job_id FROM candidate_jobs WHERE goal_id=? AND state IN ('queued','running')",
                (goal_id,))]
            for row in rows:
                db.execute("UPDATE candidate_jobs SET state='cancelled', outcome='cancelled', "
                           "reason='cancelled', lease_until=NULL, updated=? "
                           "WHERE job_id=? AND state IN ('queued','running')",
                           (_now(), row['job_id']))
        return len(rows)

    # ---------- 观测 ----------
    def state(self):
        with self.history.db() as db:
            jobs = {row[0]: row[1] for row in db.execute(
                'SELECT state, COUNT(*) FROM candidate_jobs GROUP BY state')}
            plans = db.execute('SELECT COUNT(*) FROM candidate_plans').fetchone()[0]
            failures = [dict(r) for r in db.execute(
                "SELECT job_id,goal_id,state,reason FROM candidate_jobs "
                "WHERE state IN ('failed','abandoned','superseded') "
                'ORDER BY updated DESC LIMIT 5')]
        return {'jobs': jobs, 'plans': plans, 'failures': failures, 'worker_id': self.worker_id}
