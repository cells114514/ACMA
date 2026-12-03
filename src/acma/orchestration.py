"""SAMG-3b：统一目标编排状态与决策准入（不执行真正的目标切换）。

本模块只做三件事：
1. 生成有界的编排快照（当前目标 + 候选摘要）；
2. 接受模型的 continue / yield / select 提议，并用受信任规则做准入；
3. 通过的提议以 CAS 写入编排状态，并落结构化审计。

"提议通过准入"不等于"目标已开始执行"——执行转移属于 3c。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

MAX_CANDIDATES = 20
MAX_RESUME_POINTERS = 20
DEFAULT_RETENTION_DAYS = 30
TITLE_LIMIT = 80
DECISION_KINDS = {'continue', 'yield', 'select'}
# 可被选为编排目标的状态（running 表示它正在被执行，仍可被再次选中）
# yielded 目标可以再次被选中（切回），实际执行权仍要经 3c 提交
SCHEDULABLE = {'queued', 'running', 'yielded'}
RESUMABLE = {'queued', 'waiting_event', 'waiting_continue', 'paused_by_user'}

SCHEMA = """
CREATE TABLE IF NOT EXISTS orchestration_state(
  id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orchestration_decisions(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  decision_id TEXT NOT NULL UNIQUE,
  time TEXT NOT NULL,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  goal_id TEXT,
  reason_code TEXT,
  reason_detail TEXT,
  outcome TEXT NOT NULL,
  reject_reason TEXT,
  expected_version INTEGER,
  state_version INTEGER,
  env_epoch INTEGER,
  run_id TEXT);
CREATE INDEX IF NOT EXISTS orchestration_decisions_goal ON orchestration_decisions(goal_id, time);
CREATE INDEX IF NOT EXISTS orchestration_decisions_run ON orchestration_decisions(run_id, time);
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


class Orchestration:
    def __init__(self, history, control, lease, workspace='default', runtime=None):
        self.history = history
        self.control = control
        self.lease = lease
        self.workspace = workspace or 'default'
        self.runtime = runtime
        with history.db() as db:
            db.executescript(SCHEMA)  # 仅建本模块自有表；共享列见 schema.ensure_schema
            row = db.execute('SELECT version FROM orchestration_state WHERE id=1').fetchone()
            if not row:
                db.execute('INSERT INTO orchestration_state(id,version,payload) VALUES(1,0,?)',
                           (json.dumps(self._empty()),))

    @staticmethod
    def _empty():
        return {'active_goal_id': None, 'proposed_goal_id': None, 'active_since': None,
                'active_reason': None,
                'last_decision': None, 'candidates': [], 'candidates_built_at': None,
                'environment_epoch': 0, 'resume_pointers': {}}

    # ---- 读取 ----
    def state(self):
        with self.history.db() as db:
            row = db.execute('SELECT version,payload FROM orchestration_state WHERE id=1').fetchone()
        payload = json.loads(row['payload']) if isinstance(row, dict) or hasattr(row, 'keys') else json.loads(row[1])
        version = row['version'] if hasattr(row, 'keys') else row[0]
        return {'version': version, **payload}

    def snapshot(self, limit=MAX_CANDIDATES, batch_member=None):
        """编排快照：当前目标 + 有界候选摘要 + 动态查询到的租约状态（不持久化镜像）。

        `batch_member` 是**调用者自身的 task id**。仅当验收批次处于活动状态且调用者确实属于
        该批次时，额外给出 `batch_targets`（同批另一个目标的 id/标题/状态），用于让模型能
        稳定识别"本批另一个目标"。它只影响**显示**，不改变 propose/lease/claim 的准入，
        也不改动 `candidates` 的既有排序与上限；非验收批次的普通任务输出保持原样。
        """
        state = self.state()
        candidates = self._candidates(limit)
        lease = self.lease.status()
        batch = self._batch_targets(batch_member)
        return {'version': state['version'],
                'batch_targets': batch['targets'],
                'batch': batch['batch'],
                'active_goal_id': state['active_goal_id'],
                'proposed_goal_id': state.get('proposed_goal_id'),
                'active_since': state['active_since'],
                'active_reason': state['active_reason'],
                'environment_epoch': state['environment_epoch'],
                'last_decision': state['last_decision'],
                'candidates': candidates,
                'lease': {'owner_id': lease.get('owner_id'),
                          'fencing_token': lease.get('fencing_token'),
                          'state': lease.get('state'), 'expired': lease.get('expired')},
                'counts': {'candidates': len(candidates),
                           'total_schedulable': self._count_schedulable()}}


    # 仅显示用的状态集合：终态不显示；yielded/paused_by_user 等只显示其真实状态，
    # 不因此变成可执行（准入仍走 propose/lease/claim）。
    DISPLAY_HIDDEN_STATES = {'cancelled', 'verified', 'error', 'answered'}

    def _batch_targets(self, batch_member):
        """验收批次内的另一个目标（只读显示），与正常候选排序完全分离。

        所有校验在**同一个只读快照**里完成：
        - 批次必须 active 且 `batch_member` 确属批次成员；
        - 调用者必须有**真实路由行**，其 workspace 必须与本编排 workspace 一致；
        - 同伴必须有**真实路由行**，且 generation 与调用者一致（同一代际）、workspace 相同。
        缺路由、旧代际、跨 workspace 一律不返回，避免历史任务或换批竞态串入。
        """
        empty = {'targets': [], 'batch': None}
        if not batch_member:
            return empty
        with self.history.db() as db:
            # 显式只读事务：`with db` 只做提交/回滚，不会为 SELECT 自动开启事务，
            # 因此这里显式 BEGIN（连接已在事务中则沿用），保证两次读取落在**同一个快照**。
            if not db.in_transaction:
                db.execute('BEGIN')
            tables = {row['name'] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('acceptance_budget','tasks','task_routes')")}
            if len(tables) < 3:
                # 明确分支：库结构里没有验收/路由表 ⇒ 该通道不存在（不是被吞掉的异常）
                return empty
            budget = db.execute(
                'SELECT tasks,active,batch_id FROM acceptance_budget WHERE id=1').fetchone()
            if budget is None or not budget['active']:
                return empty
            members = [item.strip() for item in str(budget['tasks'] or '').split(',') if item.strip()]
            if batch_member not in members:
                return empty
            peers = [item for item in members if item != batch_member]
            if not peers:
                return empty
            placeholders = ','.join('?' for _ in peers)
            rows = [dict(row) for row in db.execute(
                'SELECT t.id AS goal_id, t.goal AS title, '
                '       coalesce(t.workspace, \'default\') AS peer_workspace, '
                '       r.state AS state, r.generation AS peer_generation, '
                '       r.version AS route_version, '
                '       cr.state AS caller_state, cr.generation AS caller_generation, '
                '       coalesce(ct.workspace, \'default\') AS caller_workspace '
                'FROM tasks t '
                'JOIN task_routes r ON r.task_id = t.id '
                'JOIN task_routes cr ON cr.task_id = ? '
                'JOIN tasks ct ON ct.id = cr.task_id '
                'WHERE t.id IN (%s)' % placeholders,
                [batch_member] + peers)]
        targets = []
        for item in rows:
            # 调用者侧：必须有真实路由、真实任务，且 workspace 与本编排一致
            if item.get('caller_generation') is None or item.get('caller_workspace') != self.workspace:
                return empty
            if str(item.get('caller_generation')) != str(self.history.conversation_id):
                return empty               # 代际必须是当前权威 generation（= 会话 conversation_id）
            if item.get('peer_workspace') != self.workspace:
                continue
            if item.get('peer_generation') != item.get('caller_generation'):
                continue                       # 旧代际/换批竞态：保守不返回
            state = item.get('state')
            if state is None or state in self.DISPLAY_HIDDEN_STATES:
                continue
            title = item.get('title') or ''
            targets.append({'goal_id': item['goal_id'], 'state': state,
                            'title': title[:TITLE_LIMIT], 'truncated': len(title) > TITLE_LIMIT,
                            'display_only': True})
        if not rows:
            return empty                       # 调用者没有路由行 ⇒ 保守不返回
        return {'targets': targets,
                'batch': {'batch_id': budget['batch_id'], 'member_count': len(members)}}

    def _count_schedulable(self):
        with self.history.db() as db:
            return db.execute(
                "SELECT COUNT(*) FROM task_routes r JOIN tasks t ON t.id=r.task_id "
                "WHERE r.state='queued' AND coalesce(t.workspace,'default')=?",
                (self.workspace,)).fetchone()[0]

    def _candidates(self, limit):
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT t.id AS goal_id, r.state AS state, r.version AS task_version, t.goal AS title, "
                "       t.workspace AS workspace, t.declared_priority AS declared_priority, "
                "       t.suggested_priority AS suggested_priority "
                "FROM tasks t JOIN task_routes r ON r.task_id=t.id "
                "WHERE r.state IN ('queued','waiting_event','waiting_continue','paused_by_user','running') "
                "  AND coalesce(t.workspace,'default')=? "
                # declared_priority 是用户给的**标签**（例如 urgent），不是数字。
                # SQLite 里 TEXT 一律排在数字之后，直接 coalesce(...,999) 会把
                # 有标签的目标排到最后；这里先把"有没有标签"当成第一排序键。
                "ORDER BY (t.declared_priority IS NULL), coalesce(t.declared_priority,''), "
                "coalesce(t.suggested_priority, 999), t.created "
                "LIMIT ?", (self.workspace, int(limit)))]
        result = []
        for row in rows:
            title = row['title'] or ''
            result.append({'goal_id': row['goal_id'], 'state': row['state'],
                           'task_version': row['task_version'],
                           'title': title[:TITLE_LIMIT],
                           'truncated': len(title) > TITLE_LIMIT,
                           'declared_priority': row['declared_priority'],
                           'suggested_priority': row['suggested_priority']})
        return result

    # ---- 决策 ----
    def propose(self, kind, goal_id=None, reason_code=None, reason_detail=None,
                decision_id=None, expected_version=None, actor='model', token=None,
                run_id=None):
        """提交一次编排提议；返回 {outcome, reason, state_version, decision_id}。"""
        decision_id = decision_id or ('decision-' + uuid.uuid4().hex)
        if kind not in DECISION_KINDS:
            return self._record(decision_id, actor, kind, goal_id, reason_code, reason_detail,
                                'rejected', 'unknown_kind', expected_version,
                                self.state()['version'], None, run_id)
        existing = self._existing(decision_id)
        if existing:
            return {**existing, 'idempotent': True}

        state = self.state()
        epoch = state['environment_epoch']
        if expected_version is not None and int(expected_version) != int(state['version']):
            return self._record(decision_id, actor, kind, goal_id, reason_code, reason_detail,
                                'rejected', 'stale_version', expected_version,
                                state['version'], epoch, run_id)

        verdict = self._admit(kind, goal_id, state, token)
        if not verdict['ok']:
            return self._record(decision_id, actor, kind, goal_id, reason_code, reason_detail,
                                'rejected', verdict['reason'], expected_version,
                                state['version'], epoch, run_id)

        target = goal_id if kind == 'select' else (self._executing_goal() or goal_id)
        return self._commit(decision_id, actor, kind, target, reason_code, reason_detail,
                            state, epoch, run_id)

    def _executing_goal(self):
        """当前**实际执行**的目标：只认租约，不认提议。"""
        lease = self.lease.status()
        return lease.get('active_goal_id')

    def _admit(self, kind, goal_id, state, token):
        lease = self.lease.status()
        if token is None or not lease.get('owner_id') or int(lease.get('fencing_token') or 0) != int(token):
            return {'ok': False, 'reason': 'lease_invalid'}
        if lease.get('expired'):
            return {'ok': False, 'reason': 'lease_invalid'}
        executing = self._executing_goal()
        if kind == 'continue':
            if not executing:
                return {'ok': False, 'reason': 'no_active_goal'}
            return {'ok': True}
        if kind == 'yield':
            # 让出的必须是正在执行的目标；没有执行目标就拒绝，不回退到提议目标。
            if not executing:
                return {'ok': False, 'reason': 'no_active_goal'}
            current = executing
            if not self._goal_visible(current):
                return {'ok': False, 'reason': 'outside_workspace'}
            if self._pending_actions(current):
                return {'ok': False, 'reason': 'not_at_boundary'}
            return {'ok': True}
        # select
        if not goal_id:
            return {'ok': False, 'reason': 'missing_goal_id'}
        row = self._goal(goal_id)
        if not row:
            return {'ok': False, 'reason': 'goal_not_found'}
        if (row.get('workspace') or 'default') != self.workspace:
            return {'ok': False, 'reason': 'outside_workspace'}
        if row.get('route_state') not in SCHEDULABLE:
            return {'ok': False, 'reason': 'goal_not_schedulable'}
        current = executing
        if current and current != goal_id and self._pending_actions(current):
            return {'ok': False, 'reason': 'not_at_boundary'}
        return {'ok': True}

    def _commit(self, decision_id, actor, kind, target, reason_code, reason_detail,
                state, epoch, run_id):
        payload = {k: v for k, v in state.items() if k != 'version'}
        if kind == 'select':
            # 3b 只登记"提议"；active_goal_id 必须由 3c 在切换提交阶段修改。
            payload['proposed_goal_id'] = target
            payload['proposed_at'] = _now()
            payload['proposed_reason'] = {'decision_id': decision_id, 'reason_code': reason_code,
                                          'reason_detail': reason_detail, 'actor': actor}
        if kind == 'yield':
            pointers = payload.get('resume_pointers') or {}
            pointers[target] = {'yielded_at': _now(), 'reason_code': reason_code,
                                'env_epoch_at_yield': epoch, 'run_id': run_id,
                                'thread_id': self._thread(target),
                                'resume_condition': {'kind': 'user_continue'}}
            payload['resume_pointers'] = self._trim(pointers)
        payload['last_decision'] = {'decision_id': decision_id, 'kind': kind, 'goal_id': target,
                                    'reason_code': reason_code, 'outcome': 'accepted', 'at': _now()}
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute('UPDATE orchestration_state SET version=version+1,payload=? '
                                 'WHERE id=1 AND version=?',
                                 (json.dumps(payload), int(state['version']))).rowcount
            if not changed:
                db.execute('ROLLBACK')
                return self._record(decision_id, actor, kind, target, reason_code, reason_detail,
                                    'rejected', 'stale_version', state['version'],
                                    self.state()['version'], epoch, run_id, standalone=True)
            db.execute('INSERT INTO orchestration_decisions(decision_id,time,actor,kind,goal_id,'
                       'reason_code,reason_detail,outcome,expected_version,state_version,env_epoch,run_id) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                       (decision_id, _now(), actor, kind, target, reason_code, reason_detail,
                        'accepted', state['version'], state['version'] + 1, epoch, run_id))
            if self.runtime is not None:
                from .goal_events import GoalNotices
                GoalNotices(self.history)._write(db, 'goal.proposed', target,
                                                 self._route_state(target), state['version'] + 1,
                                                 'orchestration', None)
            db.execute('COMMIT')
        return {'outcome': 'accepted', 'reason': None, 'decision_id': decision_id,
                'state_version': state['version'] + 1,
                'proposed_goal_id': payload.get('proposed_goal_id'),
                'active_goal_id': payload.get('active_goal_id'),
                'note': '提议已通过准入；执行权转移由 3c 完成'}

    def _record(self, decision_id, actor, kind, goal_id, reason_code, reason_detail,
                outcome, reject_reason, expected_version, state_version, env_epoch, run_id,
                standalone=False):
        existing = self._existing(decision_id)
        if existing:
            return {**existing, 'idempotent': True}
        with self.history.db() as db:
            db.execute('INSERT OR IGNORE INTO orchestration_decisions(decision_id,time,actor,kind,goal_id,'
                       'reason_code,reason_detail,outcome,reject_reason,expected_version,state_version,'
                       'env_epoch,run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (decision_id, _now(), actor, kind, goal_id, reason_code, reason_detail,
                        outcome, reject_reason, expected_version, state_version, env_epoch, run_id))
        return {'outcome': outcome, 'reason': reject_reason, 'decision_id': decision_id,
                'state_version': state_version}

    def _existing(self, decision_id):
        with self.history.db() as db:
            row = db.execute('SELECT decision_id,outcome,reject_reason,state_version '
                             'FROM orchestration_decisions WHERE decision_id=?', (decision_id,)).fetchone()
        if not row:
            return None
        return {'outcome': row['outcome'], 'reason': row['reject_reason'],
                'decision_id': row['decision_id'], 'state_version': row['state_version']}

    # ---- 辅助 ----
    def _goal(self, goal_id):
        with self.history.db() as db:
            row = db.execute('SELECT t.id, t.workspace, r.state AS route_state FROM tasks t '
                             'LEFT JOIN task_routes r ON r.task_id=t.id WHERE t.id=?', (goal_id,)).fetchone()
        return dict(row) if row else None

    def _goal_visible(self, goal_id):
        row = self._goal(goal_id)
        return bool(row) and (row.get('workspace') or 'default') == self.workspace

    def _route_state(self, goal_id):
        row = self._goal(goal_id)
        return (row or {}).get('route_state')

    def _thread(self, goal_id):
        try:
            from .console_service import task_thread_id
            return task_thread_id(self.history.conversation_id, goal_id)
        except Exception:
            return None

    def _pending_actions(self, goal_id):
        try:
            with self.control.db() as db:
                return db.execute("SELECT COUNT(*) FROM actions WHERE task_id=? AND state IN "
                                  "('queued','running','unknown')", (goal_id,)).fetchone()[0]
        except Exception:
            return 0

    def _trim(self, pointers):
        if len(pointers) <= MAX_RESUME_POINTERS:
            return pointers
        ordered = sorted(pointers.items(), key=lambda item: item[1].get('yielded_at') or '')
        return dict(ordered[-MAX_RESUME_POINTERS:])

    # ---- 环境版本 ----
    def bump_epoch(self):
        state = self.state()
        payload = {k: v for k, v in state.items() if k != 'version'}
        payload['environment_epoch'] = int(payload.get('environment_epoch') or 0) + 1
        with self.history.db() as db:
            db.execute('UPDATE orchestration_state SET payload=? WHERE id=1', (json.dumps(payload),))
        return payload['environment_epoch']

    # ---- 审计 ----
    def decisions(self, goal_id=None, run_id=None, limit=50):
        sql = 'SELECT * FROM orchestration_decisions WHERE 1=1'
        params = []
        if goal_id:
            sql += ' AND goal_id=?'
            params.append(goal_id)
        if run_id:
            sql += ' AND run_id=?'
            params.append(run_id)
        sql += ' ORDER BY seq DESC LIMIT ?'
        params.append(int(limit))
        with self.history.db() as db:
            return [dict(r) for r in db.execute(sql, params)]

    def prune(self, days=DEFAULT_RETENTION_DAYS):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.history.db() as db:
            return db.execute('DELETE FROM orchestration_decisions WHERE time<? AND outcome!=?',
                              (cutoff, 'unresolved')).rowcount
