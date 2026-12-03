"""SAMG-4a：可恢复步骤索引（调度侧投影，不取代执行侧 PlanState）。

设计边界：
- 执行侧 `PlanState` 仍是计划的唯一权威（步骤定义、证据、完成判定）。
- 本模块只维护"调度需要、而计划里没有"的字段：跨目标身份、Checkpoint 引用、
  恢复要求、成本估计、乐观并发版本，以及派生的可执行集合。
- 投影带 `plan_revision`：计划版本前进才整体重建，避免三方状态漂移。
- 4a 尚未接入生产执行路径：本模块只被测试与显式调用使用。

本轮（SAMG-3e 前置修正）修掉的四个可复现反例：

1. `completed` 步骤可以没有证据、没有恢复点，而依赖它的步骤立刻进入 ready。
   现在：投影到 completed 必须同时具备**证据引用**与**恢复点**，否则整体拒绝，
   依赖方保持 blocked。
2. 新 run 复用旧 run 的 Checkpoint 也能通过 boundary。
   现在：Checkpoint 引用带 `checkpoint_run_id`，边界检查要求恢复点属于**当次 run**；
   没有 run 归属的恢复点按"来源不明"处理，不当作可安全切换。
3. 同一 plan_revision 的迟到快照覆盖了较新的状态。
   现在：同 revision 只接受**前进**（终态不可回退、已完成步骤的证据不可变少），
   否则返回 `stale_snapshot` 且不写库。
4. `bind_checkpoint` / `complete` 只做"读版本再 UPDATE"，并发下会写穿。
   现在：两者都是 `WHERE ... AND version=?` 的真实 CAS，更新行数不是 1 就报冲突。

四条不变量：
1. 步骤完成必须有证据，且必须有可恢复位置（归属当次 run）；
2. 依赖必须存在、同目标、无环；
3. 状态更新用版本号 CAS，旧版本写入被拒绝；
4. 有恢复位置不等于可安全让出，还要看未决动作、未知动作与控制库可读性。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduler_steps(
  goal_id TEXT NOT NULL,
  step_id TEXT NOT NULL,
  status TEXT NOT NULL,
  dependencies TEXT NOT NULL DEFAULT '[]',
  evidence_refs TEXT NOT NULL DEFAULT '[]',
  checkpoint_ref TEXT,
  checkpoint_run_id TEXT,
  resume_requirements TEXT NOT NULL DEFAULT '{}',
  estimated_cost REAL,
  version INTEGER NOT NULL DEFAULT 1,
  plan_revision INTEGER NOT NULL DEFAULT 1,
  reason TEXT,
  created TEXT NOT NULL,
  updated TEXT NOT NULL,
  PRIMARY KEY(goal_id, step_id));

CREATE TABLE IF NOT EXISTS scheduler_goals(
  goal_id TEXT PRIMARY KEY,
  plan_revision INTEGER NOT NULL DEFAULT 0,
  signature TEXT,
  run_id TEXT,
  run_seq INTEGER,
  snapshot_stamp TEXT,
  updated TEXT NOT NULL);

-- 恢复点与 run 的绑定：首次绑定即固化，防止用新 run 标签重新标注旧 Checkpoint
CREATE TABLE IF NOT EXISTS scheduler_checkpoints(
  goal_id TEXT NOT NULL,
  checkpoint_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  thread_id TEXT,
  receipt_seq INTEGER,
  bound_at TEXT NOT NULL,
  PRIMARY KEY(goal_id, checkpoint_id));
"""

_STEP_COLUMNS = {'checkpoint_run_id': 'TEXT'}
_GOAL_COLUMNS = {'snapshot_stamp': 'TEXT', 'run_seq': 'INTEGER', 'active_step_id': 'TEXT',
                 'dirty_seq': 'INTEGER NOT NULL DEFAULT 0'}
_CHECKPOINT_COLUMNS = {'receipt_seq': 'INTEGER'}

# 计划状态 → 调度状态的唯一映射，避免两套词表各说各话
STATUS_MAP = {
    'pending': 'pending',
    'in_progress': 'running',
    'completed': 'completed',
    'blocked': 'blocked',
    'cancelled': 'cancelled',
    'replaced': 'cancelled',
}
TERMINAL = {'completed', 'cancelled'}
RUNNABLE = {'pending', 'running'}


def now():
    return datetime.now(timezone.utc).isoformat()


class StepStore:
    def __init__(self, history, control=None):
        self.history = history
        self.control = control
        with history.db() as db:
            db.executescript(SCHEMA)
            self._migrate(db)

    @staticmethod
    def _migrate(db):
        for table, extra in (('scheduler_steps', _STEP_COLUMNS),
                             ('scheduler_goals', _GOAL_COLUMNS),
                             ('scheduler_checkpoints', _CHECKPOINT_COLUMNS)):
            columns = {row[1] for row in db.execute('PRAGMA table_info(%s)' % table)}
            for name, kind in extra.items():
                if name not in columns:
                    db.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, kind))

    # ---------- 同步 ----------
    def sync_plan(self, goal_id, plan, plan_revision=None, run_id=None):
        """把执行侧计划投影到调度索引。版本前进才重建；重复同步幂等。

        恢复点与 run 归属都从**可信来源**取：Checkpoint 必须在库里有同一线程的行，
        run 必须是账本里该目标当前的活动 run。自报字符串一律不认。
        """
        revision = int(plan_revision if plan_revision is not None
                       else plan.get('revision', 0) or 0)
        steps = plan.get('steps') or []
        signature = self._signature(steps)
        stamp = plan.get('updated_at') or plan.get('stamp')
        self._validate_dependencies(goal_id, steps)
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                run = self._trusted_run(db, goal_id, run_id) if run_id else None
                if run_id and not run['known']:
                    db.execute('ROLLBACK')
                    return {'status': 'rejected', 'reason': run['reason'], 'run_id': run_id}
                if run and not run['current']:
                    # 过期 run 还在推进计划：它的"前进"对新 run 是迟到快照。
                    db.execute('ROLLBACK')
                    return {'status': 'stale_snapshot', 'reason': 'run_not_current',
                            'run_id': run_id, 'revision': revision}
                thread = self._thread_id(db, goal_id)
                ids, store_error = self._checkpoint_ids(thread)
                row = db.execute('SELECT plan_revision,signature,run_id,snapshot_stamp,run_seq '
                                 'FROM scheduler_goals WHERE goal_id=?', (goal_id,)).fetchone()
                current = int(row[0]) if row else -1
                stored_signature = row[1] if row else None
                stored_run = row[2] if row else None
                stored_stamp = row[3] if row else None
                stored_run_seq = row[4] if row else None
                if revision < current:
                    db.execute('ROLLBACK')
                    return {'status': 'stale_revision', 'stored': current, 'given': revision}
                if self._stamp_regressed(stamp, stored_stamp):
                    db.execute('ROLLBACK')
                    return {'status': 'stale_snapshot', 'revision': revision,
                            'reason': 'snapshot_stamp_older'}
                if run and stored_run_seq is not None and run['seq'] < int(stored_run_seq):
                    db.execute('ROLLBACK')
                    return {'status': 'stale_snapshot', 'revision': revision,
                            'reason': 'older_run_snapshot'}
                existing = {r['step_id']: dict(r) for r in
                            db.execute('SELECT * FROM scheduler_steps WHERE goal_id=?', (goal_id,))}
                if revision == current:
                    if signature == stored_signature and (run_id is None or run_id == stored_run):
                        db.execute('ROLLBACK')
                        return {'status': 'unchanged', 'revision': current}
                    regression = self._regression(existing, steps)
                    if regression:
                        # 同一计划代次里"往回走"的快照一定是迟到的：不写库。
                        db.execute('ROLLBACK')
                        return {'status': 'stale_snapshot', 'revision': revision,
                                'reason': regression}
                for step in steps:
                    step_id = step.get('id')
                    status = STATUS_MAP.get(step.get('status', 'pending'))
                    if status is None:
                        raise ValueError('Unknown plan status: %r' % step.get('status'))
                    previous = existing.get(step_id) or {}
                    evidence = step.get('evidence_ids') or step.get('evidence') or []
                    declared = step.get('checkpoint_ref') or step.get('resume_point')
                    declared_run = step.get('checkpoint_run_id') or run_id
                    if status == 'completed':
                        self._require_completion(goal_id, step_id, evidence,
                                                 declared or previous.get('checkpoint_ref'))
                    if evidence:
                        # truthiness 不是证据：必须在账本里、且属于同一目标
                        self._verify_evidence(db, goal_id, step_id, evidence)
                    resolved, verified_run = self._resolve_checkpoint(
                        ids, store_error, thread, goal_id, db,
                        declared or previous.get('checkpoint_ref'),
                        declared_run or previous.get('checkpoint_run_id'),
                        required=status == 'completed', declared=bool(declared))
                    version = int(previous.get('version') or 0) + 1
                    db.execute(
                        'INSERT INTO scheduler_steps(goal_id,step_id,status,dependencies,'
                        'evidence_refs,checkpoint_ref,checkpoint_run_id,resume_requirements,'
                        'estimated_cost,version,plan_revision,reason,created,updated) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                        'ON CONFLICT(goal_id,step_id) DO UPDATE SET status=excluded.status,'
                        'dependencies=excluded.dependencies,evidence_refs=excluded.evidence_refs,'
                        'checkpoint_ref=coalesce(excluded.checkpoint_ref,scheduler_steps.checkpoint_ref),'
                        'checkpoint_run_id=coalesce(excluded.checkpoint_run_id,'
                        'scheduler_steps.checkpoint_run_id),'
                        'resume_requirements=excluded.resume_requirements,'
                        'estimated_cost=excluded.estimated_cost,version=excluded.version,'
                        'plan_revision=excluded.plan_revision,reason=excluded.reason,'
                        'updated=excluded.updated',
                        (goal_id, step_id, status,
                         json.dumps(step.get('depends_on') or step.get('dependencies') or []),
                         json.dumps(evidence),
                         resolved,
                         verified_run,
                         json.dumps(step.get('resume_requirements') or {}),
                         step.get('estimated_cost'),
                         version, revision, step.get('reason'),
                         previous.get('created') or now(), now()))
                for step_id, previous in existing.items():
                    if step_id not in {s.get('id') for s in steps}:
                        db.execute('UPDATE scheduler_steps SET status=?,version=version+1,updated=? '
                                   'WHERE goal_id=? AND step_id=? AND status!=?',
                                   ('cancelled', now(), goal_id, step_id, 'completed'))
                db.execute('INSERT INTO scheduler_goals(goal_id,plan_revision,signature,run_id,'
                           'run_seq,snapshot_stamp,updated) VALUES(?,?,?,?,?,?,?) '
                           'ON CONFLICT(goal_id) DO UPDATE SET '
                           'plan_revision=excluded.plan_revision,signature=excluded.signature,'
                           'run_id=coalesce(excluded.run_id,scheduler_goals.run_id),'
                           'run_seq=coalesce(excluded.run_seq,scheduler_goals.run_seq),'
                           'snapshot_stamp=coalesce(excluded.snapshot_stamp,'
                           'scheduler_goals.snapshot_stamp),updated=excluded.updated',
                           (goal_id, revision, signature, run_id,
                            run['seq'] if run else None, stamp, now()))
                # 自增放在 goals 行 upsert **之后**（首次投影时行还不存在），仍在同一事务内。
                self._bump_dirty(db, goal_id)
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return {'status': 'synced', 'revision': revision, 'steps': len(steps),
                'run_id': run_id}

    # ---------- 可信来源 ----------
    def _conversation_id(self, db):
        try:
            row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
            return row[0] if row else None
        except Exception:
            return None

    def _thread_id(self, db, goal_id):
        conversation = self._conversation_id(db)
        return '%s:%s' % (conversation, goal_id) if conversation else None

    def _checkpoint_store(self):
        directory = getattr(self.history, 'directory', None)
        return str(Path(directory) / 'checkpoints.sqlite3') if directory else None

    def _checkpoint_ids(self, thread):
        """该目标线程里真实存在的恢复点 id 集合（只读打开）。"""
        path = self._checkpoint_store()
        if not thread:
            return set(), 'generation_unknown'
        if not path or not os.path.exists(path):
            return set(), 'checkpoint_store_unavailable'
        conn = None
        try:
            conn = sqlite3.connect('file:%s?mode=ro' % path.replace('\\', '/'), uri=True,
                                   timeout=1.0)
            return {row[0] for row in conn.execute(
                'SELECT checkpoint_id FROM checkpoints WHERE thread_id=?', (thread,))}, None
        except Exception:
            return set(), 'checkpoint_store_unreadable'
        finally:
            if conn is not None:
                conn.close()

    def _trusted_run(self, db, goal_id, run_id):
        """run 是否真的是该目标的活动 run（账本判定，不认调用方标签）。"""
        if not run_id:
            return {'known': False, 'reason': 'run_unknown'}
        try:
            row = db.execute('SELECT rowid AS seq,task_id,state FROM task_runs WHERE id=?',
                             (run_id,)).fetchone()
        except sqlite3.Error:
            return {'known': False, 'reason': 'run_not_found'}
        if not row:
            return {'known': False, 'reason': 'run_not_found'}
        if row['task_id'] != goal_id:
            return {'known': False, 'reason': 'run_belongs_to_other_task'}
        if row['state'] not in ('running', 'reporting'):
            return {'known': False, 'reason': 'run_not_active'}
        latest = db.execute('SELECT id FROM task_runs WHERE task_id=? '
                            'ORDER BY rowid DESC LIMIT 1', (goal_id,)).fetchone()
        return {'known': True, 'seq': int(row['seq']), 'state': row['state'],
                'current': bool(latest) and latest['id'] == run_id}

    def _resolve_checkpoint(self, ids, store_error, thread, goal_id, db, checkpoint_id,
                            run_id, required=False, declared=False):
        """把一个恢复点解析成"可保存的值 + 可信的 run 归属"。

        - 存在性与归属：必须在 checkpoints 库里真的有该目标线程的行；
        - run 归属：**首次**出现时按账本判定（当前活动 run），并写进
          `scheduler_checkpoints` 固化；之后同一恢复点换 run 标签一律拒绝；
        - 继承来的恢复点（completed 步骤沿用上一轮的值）只要求原 run 仍在账本里。

        required=True（completed 步骤）时任何一步失败都抛错，绝不允许把
        completed 落成 checkpoint_ref=NULL 再让依赖方进入 ready。
        """
        if not checkpoint_id:
            if required:
                raise ValueError('completion_requires_recovery_point')
            return None, None
        if not isinstance(checkpoint_id, str):
            if required:
                raise ValueError('checkpoint_ref_invalid')
            return None, None
        problem = None
        verified_run = None
        if store_error:
            problem = store_error
        elif checkpoint_id not in ids:
            problem = 'checkpoint_not_owned_by_goal'
        if problem is None:
            if not run_id:
                problem = 'checkpoint_run_unknown'
        if problem is None:
            binding = db.execute(
                'SELECT run_id FROM scheduler_checkpoints WHERE goal_id=? AND checkpoint_id=?',
                (goal_id, checkpoint_id)).fetchone()
            if binding is None:
                # 未登记的恢复点不接受"自动首次绑定"：仅凭"同线程存在 + run 活跃"
                # 无法证明这个 Checkpoint 是当前 run/步骤写的。等执行侧给出带回执的
                # 写入记录（见 bind_checkpoint 的 proof）再入库。
                problem = 'checkpoint_binding_unproven'
            elif binding[0] != run_id:
                problem = 'checkpoint_bound_to_other_run'
            else:
                verified_run = binding[0]
        if problem and (required or declared):
            # 调用方明确声明了恢复点：不能"验证不过就悄悄丢掉"，必须报错。
            raise ValueError(problem)
        if problem:
            # 非 completed 步骤继承来的引用无法证明：不带着它往前投影
            return None, None
        return checkpoint_id, verified_run

    @staticmethod
    def _require_completion(goal_id, step_id, evidence, checkpoint):
        """完成的三件套：证据、恢复点、（两者的来源由投影侧校验）。"""
        if not evidence:
            raise ValueError('completion_requires_evidence:%s' % step_id)
        if not checkpoint:
            raise ValueError('completion_requires_recovery_point:%s' % step_id)

    #: 不是执行结果的事件/工具：不能当作步骤完成证据
    NON_EVIDENCE_TOOLS = {
        'update_plan_step', 'create_plan', 'request_planning', 'finish', 'pause_task',
        'report_skill_issue', 'propose_goal', 'list_goals', 'get_goal_summary',
        'route_event', 'wait_for_event', 'ask_human', 'inspect_pending_actions',
        'reconcile_action', 'reply_with_screenshots', 'describe_tool'}
    #: 结果/回执里代表"没有成功执行"的状态
    BAD_RESULT_STATES = {'queued', 'running', 'unknown', 'failed', 'refused', 'timed_out',
                         'cancelled', 'stopped', 'error', 'pending', 'deferred', 'skipped'}
    BAD_VERIFICATION = {'unknown', 'mismatch', 'refused', 'waiting', 'failed'}

    def _evidence_problem(self, db, goal_id, step_id, item, run_ids=None):
        """一条证据能不能用：可信执行结果 + 同目标 + 同步骤 + 获准 run。

        返回问题代码（None 表示可用）。这里刻意不接受：
        - 布尔/浮点/非数字 id（`int(True)==1`、`int(1.9)==1` 都是歧义）；
        - 同任务的普通事件（不是 native_tool_result）；
        - 别的步骤的结果；
        - 失败/未知/未派发/待核对的回执；
        - 不属于该目标的 run（含旧数据没有 run 归属）。
        """
        if isinstance(item, bool) or isinstance(item, float):
            return 'evidence_id_ambiguous'
        if isinstance(item, int):
            sequence = item
        elif isinstance(item, str) and item.isdigit():
            sequence = int(item)
        else:
            return 'evidence_id_invalid'
        if sequence <= 0:
            return 'evidence_id_invalid'
        row = db.execute('SELECT task_id,kind,data FROM events WHERE task_id=? AND seq=?',
                         (goal_id, sequence)).fetchone()
        if not row:
            return 'evidence_not_in_ledger'
        if row['kind'] != 'native_tool_result':
            return 'evidence_not_a_tool_result'
        try:
            payload = json.loads(row['data'] or '{}')
        except ValueError:
            return 'evidence_not_a_tool_result'
        if payload.get('task_id') not in (None, goal_id):
            return 'evidence_task_mismatch'
        recorded_step = payload.get('step_id')
        if not recorded_step:
            # 旧数据没有步骤归属：无法证明它属于这一步，按不足处理
            return 'evidence_step_unattributed'
        if recorded_step != step_id:
            return 'evidence_step_mismatch'
        recorded_run = payload.get('run_id')
        if not recorded_run:
            return 'evidence_run_unattributed'
        if run_ids is not None and recorded_run not in run_ids:
            return 'evidence_run_not_in_ledger'
        tool = payload.get('tool')
        if not tool or tool in self.NON_EVIDENCE_TOOLS:
            return 'evidence_tool_not_execution'
        result = payload.get('result')
        if not isinstance(result, dict):
            return 'evidence_result_missing'
        if result.get('error'):
            return 'evidence_not_successful'
        if result.get('state') in self.BAD_RESULT_STATES:
            return 'evidence_not_successful'
        if (result.get('verification') or {}).get('status') in self.BAD_VERIFICATION:
            return 'evidence_not_successful'
        if result.get('dispatched') is False:
            return 'evidence_not_dispatched'
        return None

    def _verify_evidence(self, db, goal_id, step_id, evidence):
        """完成/推进前的证据核对；任何一条不合格都抛错（fail-closed）。"""
        if not evidence:
            return
        if not isinstance(evidence, (list, tuple)):
            raise ValueError('evidence_must_be_a_list:%s' % step_id)
        if len(evidence) > 32:
            raise ValueError('evidence_too_many:%s' % step_id)
        try:
            run_ids = {row[0] for row in db.execute(
                'SELECT id FROM task_runs WHERE task_id=?', (goal_id,))}
        except sqlite3.Error:
            run_ids = set()
        for item in evidence:
            problem = self._evidence_problem(db, goal_id, step_id, item, run_ids)
            if problem:
                raise ValueError('%s:%s:%r' % (problem, step_id, item))

    @staticmethod
    def _stamp_regressed(incoming, stored):
        if not incoming or not stored:
            return False
        try:
            return str(incoming) < str(stored)
        except Exception:
            return False

    def _regression(self, existing, steps):
        """同 revision 的快照是否让任何步骤往回走。"""
        for step in steps:
            step_id = step.get('id')
            previous = existing.get(step_id)
            if not previous:
                continue
            status = STATUS_MAP.get(step.get('status', 'pending'))
            if previous['status'] in TERMINAL and status != previous['status']:
                return 'terminal_step_rewritten:%s' % step_id
            if previous['status'] == 'completed':
                prior = set(json.loads(previous['evidence_refs'] or '[]'))
                incoming = set(str(e) for e in
                               (step.get('evidence_ids') or step.get('evidence') or []))
                if not prior.issubset(incoming):
                    return 'completed_step_evidence_shrunk:%s' % step_id
            if previous['status'] == 'running' and status == 'pending':
                return 'running_step_reset:%s' % step_id
        return None

    @staticmethod
    def _signature(steps):
        payload = sorted(
            (str(step.get('id')), str(step.get('status')), json.dumps(step.get('depends_on')
             or step.get('dependencies') or [], sort_keys=True),
             json.dumps(step.get('evidence_ids') or step.get('evidence') or [], sort_keys=True))
            for step in steps)
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode('utf-8')).hexdigest()

    def _validate_dependencies(self, goal_id, steps):
        ids = [step.get('id') for step in steps]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate step id')
        known = set(ids)
        for step in steps:
            deps = step.get('depends_on') or step.get('dependencies') or []
            for dep in deps:
                if not isinstance(dep, str):
                    raise ValueError('dependency must be a string')
                if ':' in dep:
                    raise ValueError('cross-goal dependency is not allowed: %r' % dep)
                if dep not in known:
                    raise ValueError('unknown dependency: %r' % dep)
        graph = {step.get('id'): list(step.get('depends_on') or step.get('dependencies') or [])
                 for step in steps}
        visiting, done = set(), set()

        def visit(node):
            if node in visiting:
                raise ValueError('cyclic dependency')
            if node in done:
                return
            visiting.add(node)
            for dep in graph.get(node, []):
                visit(dep)
            visiting.discard(node)
            done.add(node)

        for node in graph:
            visit(node)

    # ---------- 查询 ----------
    def steps(self, goal_id):
        with self.history.db() as db:
            return [self._row(dict(row)) for row in
                    db.execute('SELECT * FROM scheduler_steps WHERE goal_id=? '
                               'ORDER BY step_id', (goal_id,))]

    def goal(self, goal_id):
        with self.history.db() as db:
            row = db.execute('SELECT * FROM scheduler_goals WHERE goal_id=?',
                             (goal_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _row(row):
        row['dependencies'] = json.loads(row['dependencies'] or '[]')
        row['evidence_refs'] = json.loads(row['evidence_refs'] or '[]')
        row['resume_requirements'] = json.loads(row['resume_requirements'] or '{}')
        return row

    def ready(self, goal_id, run_id=None):
        """依赖就绪 ≠ 可安全切换。

        返回的每一行都标注 `dependencies_ready`（依赖角度）与 `switchable`
        （安全边界角度）；两者都必须成立才能让出执行权。
        """
        steps = {step['step_id']: step for step in self.steps(goal_id)}
        boundary = self.boundary(goal_id, run_id=run_id)
        result = []
        for step in steps.values():
            if step['status'] not in RUNNABLE:
                continue
            if not all(steps.get(dep, {}).get('status') == 'completed'
                       for dep in step['dependencies']):
                continue
            blockers = list(boundary['reasons'])
            row = dict(step)
            row['dependencies_ready'] = True
            row['switchable'] = not blockers
            row['switch_blockers'] = blockers
            result.append(row)
        return result

    def blocked(self, goal_id):
        steps = {step['step_id']: step for step in self.steps(goal_id)}
        return [step for step in steps.values()
                if step['status'] in RUNNABLE
                and not all(steps.get(dep, {}).get('status') == 'completed'
                            for dep in step['dependencies'])]

    # ---------- 状态推进 ----------
    def _binding_proof_problem(self, db, proof, goal_id, step_id, checkpoint_id, run_id, thread):
        """首次绑定的回执必须是账本里的一条真实写入记录，而不是调用方自报。

        proof = {'event_seq': int, 目标/步骤/Checkpoint/run/线程 五元组}
        对应 `events` 里 kind='checkpoint_write' 且 data 与之逐字段相同的行。
        """
        if not isinstance(proof, dict):
            return 'checkpoint_binding_source_unavailable'
        try:
            sequence = int(proof.get('event_seq'))
        except (TypeError, ValueError):
            return 'checkpoint_binding_source_unavailable'
        expected = {'goal_id': goal_id, 'step_id': step_id, 'checkpoint_id': checkpoint_id,
                    'run_id': run_id, 'thread_id': thread}
        for key, value in expected.items():
            if proof.get(key) != value:
                return 'checkpoint_binding_proof_mismatch:%s' % key
        row = db.execute('SELECT task_id,kind,data FROM events WHERE seq=?',
                         (sequence,)).fetchone()
        if not row:
            return 'checkpoint_binding_receipt_missing'
        if row['task_id'] != goal_id or row['kind'] != 'checkpoint_write':
            return 'checkpoint_binding_receipt_invalid'
        try:
            payload = json.loads(row['data'] or '{}')
        except ValueError:
            return 'checkpoint_binding_receipt_invalid'
        for key, value in expected.items():
            if payload.get(key) != value:
                return 'checkpoint_binding_receipt_mismatch:%s' % key
        return None

    def set_active_step(self, goal_id, step_id, run_id=None):
        """写入/清除“本 run 的活动步骤绑定”（独立字段，不修改步骤状态）。

        只有调用方拿到**明确权威**的活动标记（PlanState 的 `current_step_id` 且该步骤确实
        是 `in_progress`）时才应传入 step_id；否则传 None 清除。run_id 必须是账本当前 run，
        否则不动（避免旧 run 的迟到快照改写绑定）。
        """
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                row = db.execute('SELECT run_id FROM scheduler_goals WHERE goal_id=?',
                                 (goal_id,)).fetchone()
                if row is None:
                    db.execute('ROLLBACK')
                    return {'status': 'rejected', 'reason': 'goal_not_projected'}
                if run_id and row['run_id'] != run_id:
                    db.execute('ROLLBACK')
                    return {'status': 'rejected', 'reason': 'run_not_current'}
                if step_id is not None:
                    known = db.execute('SELECT 1 FROM scheduler_steps WHERE goal_id=? AND step_id=?',
                                       (goal_id, step_id)).fetchone()
                    if not known:
                        db.execute('ROLLBACK')
                        return {'status': 'rejected', 'reason': 'unknown_step'}
                db.execute('UPDATE scheduler_goals SET active_step_id=? WHERE goal_id=?',
                           (step_id, goal_id))
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return {'status': 'bound' if step_id else 'cleared', 'step_id': step_id}

    def _bump_dirty(self, db, goal_id):
        """在同一事务内推进 `dirty_seq`（可重算信号）。

        只有**确实写入/改变了投影**的路径才调用；任何提前返回（unchanged/stale/rejected）
        都不会执行到这里，因此不会空转自增。失败回滚则由事务保证不自增。
        """
        try:
            db.execute('UPDATE scheduler_goals SET dirty_seq=coalesce(dirty_seq,0)+1 '
                       'WHERE goal_id=?', (goal_id,))
        except sqlite3.OperationalError as error:
            if 'no such column' not in str(error).lower():
                raise

    def resolve_active_step(self, goal_id, run_id):
        """只读解析“本 run 当前活动步骤”，供执行侧回执使用。

        权威来源全部在账本里：
        - `scheduler_goals.run_id` 必须是本 run，否则视为旧 run 或尚未投影；
        - “活动步骤”优先取**显式绑定** `scheduler_goals.active_step_id`，且该步骤状态必须
          仍是 `running`；没有绑定、或绑定指向的步骤已完成/取消，则视为无活动步骤；
        - 兼容路径：只有在没有绑定字段值、且 `scheduler_steps` 中 `status='running'` 恰好
          一条时才采用它（仍然是账本事实，不是猜测）。
        零条或多条都返回 None：不猜步骤，也就不产生回执（fail-closed）。
        """
        if not goal_id or not run_id:
            return None
        with self.history.db() as db:
            goal = db.execute('SELECT run_id,plan_revision,active_step_id FROM scheduler_goals '
                              'WHERE goal_id=?', (goal_id,)).fetchone()
            if not goal or goal['run_id'] != run_id:
                return None
            bound = goal['active_step_id'] if 'active_step_id' in goal.keys() else None
            if bound:
                rows = [dict(row) for row in db.execute(
                    "SELECT step_id,version,plan_revision,status FROM scheduler_steps "
                    "WHERE goal_id=? AND step_id=?", (goal_id, bound))]
                if not rows or rows[0].get('status') != 'running':
                    return None
            else:
                rows = [dict(row) for row in db.execute(
                    "SELECT step_id,version,plan_revision,status FROM scheduler_steps "
                    "WHERE goal_id=? AND status='running'", (goal_id,))]
                if len(rows) != 1:
                    return None
            thread = self._thread_id(db, goal_id)
        step = rows[0]
        revision = step.get('plan_revision')
        if revision is None:
            revision = goal['plan_revision']
        return {'step_id': step['step_id'], 'version': int(step['version']),
                'plan_revision': int(revision or 0), 'thread_id': thread}

    def bind_checkpoint(self, goal_id, step_id, checkpoint_ref, expected_version=None,
                        run_id=None, proof=None):
        """绑定恢复点：真实 CAS + 可信来源校验 + 回执固化。

        首次绑定必须有 `proof`（执行侧 Checkpoint 写入回执）。没有回执时返回/抛出
        `checkpoint_binding_source_unavailable`：4a 目前没有生产写入源，宁可不绑定，
        也不让"同线程存在 + 活跃 run"这种自报条件把旧 Checkpoint 挂到新 run 上。
        """
        if not checkpoint_ref:
            raise ValueError('checkpoint_ref_required')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT version,status,checkpoint_ref,checkpoint_run_id '
                             'FROM scheduler_steps WHERE goal_id=? AND step_id=?',
                             (goal_id, step_id)).fetchone()
            if not row:
                db.execute('ROLLBACK')
                raise KeyError('unknown step')
            if expected_version is not None and int(row['version']) != int(expected_version):
                db.execute('ROLLBACK')
                raise ValueError('version_conflict')
            if row['status'] == 'completed':
                same = row['checkpoint_ref'] == checkpoint_ref
                if not same or (run_id is not None and row['checkpoint_run_id'] != run_id):
                    db.execute('ROLLBACK')
                    raise ValueError('completed_step_checkpoint_immutable')
                db.execute('ROLLBACK')
                return {'status': 'unchanged', 'checkpoint_ref': checkpoint_ref}
            thread = self._thread_id(db, goal_id)
            ids, store_error = self._checkpoint_ids(thread)
            binding = db.execute('SELECT run_id FROM scheduler_checkpoints '
                                 'WHERE goal_id=? AND checkpoint_id=?',
                                 (goal_id, checkpoint_ref)).fetchone()
            if store_error:
                db.execute('ROLLBACK')
                raise ValueError(store_error)
            if checkpoint_ref not in ids:
                db.execute('ROLLBACK')
                raise ValueError('checkpoint_not_owned_by_goal')
            if binding is None:
                problem = self._binding_proof_problem(db, proof, goal_id, step_id,
                                                      checkpoint_ref, run_id, thread)
                if problem:
                    db.execute('ROLLBACK')
                    raise ValueError(problem)
                run = self._trusted_run(db, goal_id, run_id)
                if not run['known']:
                    db.execute('ROLLBACK')
                    raise ValueError(run['reason'])
                if not run['current']:
                    db.execute('ROLLBACK')
                    raise ValueError('checkpoint_run_not_current')
                db.execute(
                    'INSERT INTO scheduler_checkpoints(goal_id,checkpoint_id,run_id,thread_id,'
                    'receipt_seq,bound_at) VALUES(?,?,?,?,?,?)',
                    (goal_id, checkpoint_ref, run_id, thread, int(proof['event_seq']), now()))
            elif binding[0] != run_id:
                db.execute('ROLLBACK')
                raise ValueError('checkpoint_bound_to_other_run')
            verified_run = binding[0] if binding else run_id
            changed = db.execute(
                'UPDATE scheduler_steps SET checkpoint_ref=?,checkpoint_run_id=?,'
                'version=version+1,updated=? WHERE goal_id=? AND step_id=? AND version=?',
                (checkpoint_ref, verified_run, now(), goal_id, step_id,
                 int(row['version']))).rowcount
            if changed != 1:
                db.execute('ROLLBACK')
                raise ValueError('version_conflict')
            self._bump_dirty(db, goal_id)
            db.execute('COMMIT')
        return {'status': 'bound', 'checkpoint_ref': checkpoint_ref, 'run_id': verified_run,
                'version': int(row['version']) + 1}

    def complete(self, goal_id, step_id, expected_version, evidence_refs, checkpoint_ref=None,
                 run_id=None):
        """标记完成：必须带证据；必须能给出可恢复位置；版本必须匹配（真实 CAS）。"""
        if not evidence_refs:
            raise ValueError('completion_requires_evidence')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM scheduler_steps WHERE goal_id=? AND step_id=?',
                             (goal_id, step_id)).fetchone()
            if not row:
                db.execute('ROLLBACK')
                raise KeyError('unknown step')
            row = self._row(dict(row))
            if row['status'] == 'completed':
                db.execute('ROLLBACK')
                return {'status': 'already_completed', 'version': row['version']}
            if int(row['version']) != int(expected_version):
                db.execute('ROLLBACK')
                raise ValueError('version_conflict')
            if row['status'] == 'cancelled':
                db.execute('ROLLBACK')
                raise ValueError('cancelled_step_cannot_complete')
            self._verify_evidence(db, goal_id, step_id, evidence_refs)
            checkpoint = checkpoint_ref or row['checkpoint_ref']
            if not checkpoint:
                db.execute('ROLLBACK')
                raise ValueError('completion_requires_recovery_point')
            thread = self._thread_id(db, goal_id)
            ids, store_error = self._checkpoint_ids(thread)
            resolved, checkpoint_run = self._resolve_checkpoint(
                ids, store_error, thread, goal_id, db, checkpoint,
                run_id or row['checkpoint_run_id'], required=True,
                declared=bool(checkpoint_ref))
            changed = db.execute(
                'UPDATE scheduler_steps SET status=?,evidence_refs=?,checkpoint_ref=?,'
                'checkpoint_run_id=?,version=version+1,updated=? '
                'WHERE goal_id=? AND step_id=? AND version=? AND status NOT IN '
                "('completed','cancelled')",
                ('completed', json.dumps(list(evidence_refs)), checkpoint, checkpoint_run,
                 now(), goal_id, step_id, int(expected_version))).rowcount
            if changed != 1:
                db.execute('ROLLBACK')
                raise ValueError('version_conflict')
            # 完成是**实质变更**：同一事务内推进 dirty_seq（幂等/回滚语义不变：
            # already_completed/version_conflict 都已提前 ROLLBACK，不会自增）。
            self._bump_dirty(db, goal_id)
            db.execute('COMMIT')
        return {'status': 'completed', 'version': int(expected_version) + 1,
                'checkpoint_run_id': checkpoint_run}

    # ---------- 安全边界 ----------
    def boundary(self, goal_id, run_id=None, plan_revision=None):
        """能否在此让出执行权。

        检查项：当次目标 / run / 步骤 / 计划代次、证据与恢复点来源、
        未决与未知动作、控制库可读性。
        """
        reasons = []
        goal = self.goal(goal_id)
        if goal is None:
            return {'ok': False, 'reasons': ['goal_not_projected'], 'run_id': None,
                    'plan_revision': None}
        current_run = run_id if run_id is not None else goal.get('run_id')
        if plan_revision is not None and int(plan_revision) != int(goal['plan_revision']):
            reasons.append('plan_revision_mismatch')
        with self.history.db() as db:
            thread = self._thread_id(db, goal_id)
            try:
                run_ids = {row[0] for row in db.execute(
                    'SELECT id FROM task_runs WHERE task_id=?', (goal_id,))}
            except sqlite3.Error:
                run_ids = set()
            try:
                bound = {row[0] for row in db.execute(
                    'SELECT checkpoint_id FROM scheduler_checkpoints WHERE goal_id=?',
                    (goal_id,))}
            except sqlite3.Error:
                bound = set()
        ids, store_error = self._checkpoint_ids(thread)
        steps = self.steps(goal_id)
        if not steps:
            reasons.append('no_steps')
        with self.history.db() as db:
            for step in steps:
                step_id = step['step_id']
                if int(step['plan_revision']) != int(goal['plan_revision']):
                    reasons.append('step_plan_revision_mismatch:%s' % step_id)
                if step['status'] == 'completed':
                    if not step['evidence_refs']:
                        reasons.append('completed_step_without_evidence:%s' % step_id)
                    else:
                        for item in step['evidence_refs']:
                            problem = self._evidence_problem(db, goal_id, step_id, item,
                                                             run_ids)
                            if problem:
                                reasons.append('completed_step_evidence_unverified:%s:%s'
                                               % (step_id, problem))
                                break
                if not step['checkpoint_ref']:
                    reasons.append('completed_step_without_recovery_point:%s' % step_id)
                elif store_error:
                    reasons.append('completed_step_checkpoint_unverified:%s:%s'
                                   % (step_id, store_error))
                elif step['checkpoint_ref'] not in ids:
                    reasons.append('completed_step_checkpoint_unverified:%s:'
                                   'checkpoint_not_owned_by_goal' % step_id)
                elif step['checkpoint_ref'] not in bound:
                    reasons.append('completed_step_checkpoint_unbound:%s' % step_id)
                elif not step['checkpoint_run_id']:
                    reasons.append('completed_step_checkpoint_unverified:%s:'
                                   'checkpoint_run_unknown' % step_id)
                elif step['checkpoint_run_id'] not in run_ids:
                    reasons.append('completed_step_checkpoint_unverified:%s:'
                                   'checkpoint_run_not_in_ledger' % step_id)
                if step['status'] == 'running':
                    if not step['checkpoint_ref']:
                        reasons.append('running_step_without_checkpoint:%s' % step_id)
                    elif not step['checkpoint_run_id']:
                        reasons.append('checkpoint_provenance_unknown:%s' % step_id)
                    elif current_run is None:
                        reasons.append('run_unknown:%s' % step_id)
                    elif step['checkpoint_run_id'] != current_run:
                        reasons.append('checkpoint_from_previous_run:%s' % step_id)
        if self.control is not None:
            try:
                with self.control.db() as db:
                    pending = db.execute("SELECT COUNT(*) FROM actions WHERE task_id=? AND state "
                                         "IN ('queued','running')", (goal_id,)).fetchone()[0]
                    unknown = db.execute("SELECT COUNT(*) FROM actions WHERE task_id=? AND "
                                         "state='unknown'", (goal_id,)).fetchone()[0]
            except Exception:
                pending = unknown = None
            if pending is None:
                reasons.append('control_store_unreadable')
            else:
                if pending:
                    reasons.append('pending_actions:%d' % pending)
                if unknown:
                    reasons.append('unknown_actions:%d' % unknown)
        return {'ok': not reasons, 'reasons': reasons, 'run_id': current_run,
                'plan_revision': int(goal['plan_revision'])}
