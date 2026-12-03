"""SAMG-3c1：持久化目标切换协议（阶段记录 + 受控执行权转移）。

四态单向推进：

    switch_requested → source_quiesced → target_admitted → switch_committed

本模块的硬约束（3e 前置修正后）：

1. 阶段只能逐级前进；重复提交同一阶段幂等；跳级/倒退一律拒绝。
2. 每个阶段必须有证据，不接受"模型声明自己已经安全让出"：
   - 未决/未知动作必须**可读且为 0**；控制库读不到时按 `unknown` 处理并阻止，
     绝不把"读不到"当成"没有"；
   - `source_quiesced` 的 checkpoint 证据必须真的属于来源目标的线程
     （checkpoint 库不可用时同样阻止）；
   - 目标必须在工作空间内、状态可调度。
3. 提交（commit）在**同一个 history 事务**里完成：租约代际推进、编排状态更新、
   切换阶段、来源 run/route/task/入口事件的结算。任何一步失败整体回滚，
   不会出现"执行权已经转到 B 而 A 的 run 还写着 running"的中间态。
4. 跨库副作用（清屏障、唤醒目标）在提交之后执行，并且是可恢复、幂等的收尾：
   `settlement` 记在切换行里，失败可 `finalize()` 重试，进程崩溃后
   `finalize_pending()` 能补完，重复唤醒不会把已经在跑的目标打回队列。
5. 重启只恢复记录与未完成的收尾，不自动补完切换、不自动运行模型。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timezone

PHASES = ('switch_requested', 'source_quiesced', 'target_admitted', 'switch_committed')
TERMINAL = ('aborted', 'needs_review', 'switch_committed')
NEXT = {
    'switch_requested': 'source_quiesced',
    'source_quiesced': 'target_admitted',
    'target_admitted': 'switch_committed',
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS orchestration_switches(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  switch_id TEXT NOT NULL UNIQUE,
  decision_id TEXT,
  source_goal_id TEXT,
  target_goal_id TEXT NOT NULL,
  phase TEXT NOT NULL,
  expected_state_version INTEGER,
  source_checkpoint_id TEXT,
  environment_epoch INTEGER,
  owner_id TEXT,
  fencing_token INTEGER,
  run_id TEXT,
  event_id TEXT,
  settled INTEGER NOT NULL DEFAULT 0,
  settlement TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  failure_reason TEXT,
  evidence TEXT);
CREATE INDEX IF NOT EXISTS orchestration_switches_phase
  ON orchestration_switches(phase, updated_at);
"""

# 旧库补列：只加列，不改历史行（历史行的 settled 为默认 0，表示"收尾未证明"）
_SWITCH_COLUMNS = {
    'run_id': 'TEXT', 'event_id': 'TEXT', 'settled': 'INTEGER NOT NULL DEFAULT 0',
    'settlement': 'TEXT',
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def thread_for(conversation_id, goal_id):
    """与 console_service.task_thread_id 保持同一口径（此处避免循环导入）。"""
    if not conversation_id or not goal_id:
        return None
    return '%s:%s' % (conversation_id, goal_id)


class SwitchProtocol:
    def __init__(self, history, lease, workspace='default', control=None, runtime=None,
                 checkpoints_path=None):
        self.history = history
        self.lease = lease
        self.control = control
        self.runtime = runtime
        self.workspace = workspace or 'default'
        if checkpoints_path is None:
            directory = getattr(history, 'directory', None)
            checkpoints_path = (os.path.join(str(directory), 'checkpoints.sqlite3')
                                if directory is not None else 'checkpoints.sqlite3')
        self.checkpoints_path = str(checkpoints_path)
        with history.db() as db:
            db.executescript(SCHEMA)
            self._migrate(db)

    @staticmethod
    def _migrate(db):
        columns = {row[1] for row in db.execute('PRAGMA table_info(orchestration_switches)')}
        for name, kind in _SWITCH_COLUMNS.items():
            if name not in columns:
                db.execute('ALTER TABLE orchestration_switches ADD COLUMN %s %s' % (name, kind))

    # ---- 创建 ----
    def request(self, target_goal_id, token, source_goal_id=None, decision_id=None,
                expected_state_version=None, switch_id=None, run_id=None, event_id=None):
        switch_id = switch_id or ('switch-' + uuid.uuid4().hex)
        existing = self.get(switch_id)
        if existing:
            return {**existing, 'idempotent': True}
        if not target_goal_id:
            return {'outcome': 'rejected', 'reason': 'missing_target_goal_id'}
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            lease = self._lease_row(db)
            verdict = self._check_token(lease, token)
            if verdict:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': verdict}
            source = source_goal_id or lease['active_goal_id']
            if source and target_goal_id == source:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'target_is_source'}
            if self.control is not None and source:
                # 先立屏障再读未决动作：堵住"检查后又有新动作提交"的窗口
                self.control.set_barrier(source, 'switch:' + switch_id, switch_id)
            db.execute(
                'INSERT INTO orchestration_switches(switch_id,decision_id,source_goal_id,'
                'target_goal_id,phase,expected_state_version,environment_epoch,owner_id,'
                'fencing_token,run_id,event_id,created_at,updated_at,evidence) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (switch_id, decision_id, source, target_goal_id, 'switch_requested',
                 expected_state_version, self._epoch(db), lease['owner_id'],
                 lease['fencing_token'], run_id, event_id, _now(), _now(),
                 json.dumps({'requested_by': 'orchestration'}, ensure_ascii=False)))
            db.execute('COMMIT')
        return {'outcome': 'accepted', 'switch_id': switch_id, 'phase': 'switch_requested',
                'source_goal_id': source, 'target_goal_id': target_goal_id}

    # ---- 推进 ----
    def advance(self, switch_id, phase, token, evidence=None):
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM orchestration_switches WHERE switch_id=?',
                             (switch_id,)).fetchone()
            if not row:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'switch_not_found'}
            row = dict(row)
            if row['phase'] == phase:
                db.execute('ROLLBACK')
                return {'outcome': 'accepted', 'switch_id': switch_id, 'phase': phase,
                        'idempotent': True}
            if row['phase'] in ('aborted', 'needs_review'):
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'switch_terminal',
                        'phase': row['phase']}
            if phase == 'switch_committed':
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'commit_requires_execution_transfer'}
            if NEXT.get(row['phase']) != phase:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'illegal_transition',
                        'expected': NEXT.get(row['phase'])}

            lease = self._lease_row(db)
            verdict = self._check_token(lease, token)
            if verdict:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': verdict}
            if phase == 'source_quiesced':
                problem = self._quiesce_problem(db, row, lease, evidence)
                if problem:
                    db.execute('ROLLBACK')
                    return {'outcome': 'rejected', 'reason': problem}
            if phase == 'target_admitted':
                problem = self._admit_problem(db, row)
                if problem:
                    db.execute('ROLLBACK')
                    return {'outcome': 'rejected', 'reason': problem}

            db.execute('UPDATE orchestration_switches SET phase=?,updated_at=?,evidence=?,'
                       'source_checkpoint_id=coalesce(?,source_checkpoint_id),'
                       'run_id=coalesce(?,run_id),event_id=coalesce(?,event_id) '
                       'WHERE switch_id=?',
                       (phase, _now(), json.dumps(evidence or {}, ensure_ascii=False),
                        (evidence or {}).get('checkpoint_id'),
                        (evidence or {}).get('run_id'), (evidence or {}).get('event_id'),
                        switch_id))
            db.execute('COMMIT')
        return {'outcome': 'accepted', 'switch_id': switch_id, 'phase': phase}

    def commit(self, switch_id, token, checkpoint_id=None, run_id=None, event_id=None,
               validator=None):
        """提交切换：执行权从 source 转到 target，并推进执行代际。

        同一个 history 事务内完成：校验 owner/token/source、阶段证据、目标状态与版本、
        未决动作；然后推进租约代际、写代际事件、更新编排状态、写切换阶段，
        并**结算来源 run/route/task/入口事件**。

        事务之外只做可恢复收尾（清屏障、唤醒目标），由 `finalize()` 承担。

        `validator(db, row)` 是 **4e 专用**的可选校验钩子：在同一 history 事务内再次核对
        来源建议所绑定的目标/步骤/版本/恢复证据；返回原因字符串即回滚拒绝。
        不传时（SAMG-3e 的正常路径）行为与之前完全一致。
        """
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM orchestration_switches WHERE switch_id=?',
                             (switch_id,)).fetchone()
            if not row:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'switch_not_found'}
            row = dict(row)
            if row['phase'] == 'switch_committed':
                db.execute('ROLLBACK')
                return {'outcome': 'accepted', 'switch_id': switch_id,
                        'phase': 'switch_committed', 'idempotent': True,
                        'settled': bool(row.get('settled'))}
            if validator is not None:
                # 4e 专用：已确认不是"已提交"的重试之后、租约推进之前核验绑定
                problem = validator(db, row)
                if problem:
                    db.execute('ROLLBACK')
                    return {'outcome': 'rejected', 'reason': 'validator:' + str(problem),
                            'switch_id': switch_id}
            if row['phase'] != 'target_admitted':
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'phase_not_target_admitted',
                        'phase': row['phase']}
            lease = self._lease_row(db)
            verdict = self._check_token(lease, token)
            if verdict:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': verdict}
            if lease.get('active_goal_id') != row['source_goal_id']:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'source_not_active'}
            actions = self._action_state(row['source_goal_id'])
            if not actions['readable']:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'control_store_unreadable',
                        'detail': actions.get('error')}
            if actions['pending']:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'source_has_pending_actions',
                        'pending_actions': actions['pending']}
            if actions['unknown']:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'unknown_actions_require_reconciliation',
                        'unknown_actions': actions['unknown']}
            problem = self._checkpoint_problem(db, row, checkpoint_id or row['source_checkpoint_id'])
            if problem:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': problem}
            problem = self._settlement_problem(db, row, run_id or row.get('run_id'),
                                               event_id or row.get('event_id'))
            if problem:
                # 结算目标（run/入口事件）不是当次 active run 或不属于同一任务：
                # 拒绝提交，绝不"先转执行权再想办法结算"。
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': problem}
            problem = self._admit_problem(db, row)
            if problem:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': problem}

            new_token = int(lease['fencing_token']) + 1   # 推进执行代际：旧 token 立即失效
            db.execute('UPDATE model_loop_lease SET active_goal_id=?,fencing_token=?,'
                       'heartbeat_at=?,expires_at=? WHERE id=1',
                       (row['target_goal_id'], new_token, _now(),
                        time.time() + self._ttl(db)))
            db.execute("INSERT INTO model_loop_events(time,kind,data) VALUES(?,?,?)",
                       (_now(), 'generation_advanced',
                        json.dumps({'owner_id': lease['owner_id'],
                                    'from_token': lease['fencing_token'],
                                    'to_token': new_token, 'from_goal': row['source_goal_id'],
                                    'to_goal': row['target_goal_id'], 'switch_id': switch_id},
                                   ensure_ascii=False)))
            state_row = db.execute('SELECT version,payload FROM orchestration_state '
                                   'WHERE id=1').fetchone()
            payload = json.loads(state_row['payload'])
            payload['active_goal_id'] = row['target_goal_id']
            payload['active_since'] = _now()
            payload['active_reason'] = {'switch_id': switch_id,
                                        'from': row['source_goal_id'],
                                        'to': row['target_goal_id']}
            payload['proposed_goal_id'] = None
            payload['last_decision'] = {'kind': 'switch_committed', 'goal_id': row['target_goal_id'],
                                        'switch_id': switch_id, 'at': _now(),
                                        'outcome': 'accepted'}
            # 来源的恢复指针：让"切回来源"这件事在恢复门上有据可依
            # （`ResumeCheck.allow_action` 只有看到指针才要求重新观察）。
            source = row['source_goal_id']
            if source:
                from .console_service import task_thread_id
                pointers = payload.get('resume_pointers') or {}
                pointers[source] = {
                    'yielded_at': _now(), 'reason_code': 'switch',
                    'env_epoch_at_yield': int(payload.get('environment_epoch') or 0),
                    'run_id': run_id or row.get('run_id'),
                    'thread_id': task_thread_id(self._conversation_id(db), source),
                    'switch_id': switch_id,
                    'resume_condition': {'kind': 'user_continue'}}
                payload['resume_pointers'] = self._trim_pointers(pointers)
            changed = db.execute('UPDATE orchestration_state SET version=version+1,payload=? '
                                 'WHERE id=1 AND version=?',
                                 (json.dumps(payload), int(state_row['version']))).rowcount
            if not changed:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'stale_state_version'}

            settlement = self._settle_source(db, row, run_id or row.get('run_id'),
                                             event_id or row.get('event_id'))
            settlement = {**settlement,
                          'barrier': {'required': self.control is not None, 'done': False},
                          'wake': {'required': True, 'done': False}}
            db.execute("UPDATE orchestration_switches SET phase='switch_committed',updated_at=?,"
                       'source_checkpoint_id=coalesce(?,source_checkpoint_id),'
                       'run_id=coalesce(?,run_id),event_id=coalesce(?,event_id),'
                       'settled=0,settlement=? WHERE switch_id=?',
                       (_now(), checkpoint_id, run_id, event_id,
                        json.dumps(settlement, ensure_ascii=False), switch_id))
            db.execute('COMMIT')
        post = self.finalize(switch_id)
        return {'outcome': 'accepted', 'switch_id': switch_id, 'phase': 'switch_committed',
                'active_goal_id': row['target_goal_id'], 'fencing_token': new_token,
                'previous_fencing_token': int(lease['fencing_token']),
                'source_settlement': settlement, 'settled': bool(post.get('settled'))}

    def finalize(self, switch_id):
        """提交后的可恢复收尾：解除来源屏障、唤醒目标。幂等，可重复调用。

        两类副作用都做了"可判定"而不是"能重试就重试"：
        - 屏障按 switch_id 条件清理，旧切换的迟到收尾不会删掉同一目标的新屏障；
          `absent/cleared/superseded/legacy` 都是终态，`superseded` 表示新屏障已接管，
          不回滚、不报错、也不再动它。
        - 唤醒与路由更新同一账本事务提交（见 `_revive_target`），并用
          `switch_id` 级的幂等键，所以"提交后、投递前"崩溃不会丢事件，
          A→B→A→B→A 重返同一目标会各自得到独立的唤醒。
        """
        row = self.get(switch_id)
        if not row:
            return {'switch_id': switch_id, 'settled': False, 'reason': 'switch_not_found'}
        if row['phase'] != 'switch_committed':
            return {'switch_id': switch_id, 'settled': False,
                    'reason': 'not_committed', 'phase': row['phase']}
        settlement = json.loads(row.get('settlement') or '{}')
        errors = []
        review = []
        if self.control is not None and row['source_goal_id']:
            try:
                result = self.control.clear_barrier_for_switch(row['source_goal_id'], switch_id)
                settlement['barrier'] = dict(result, required=True,
                                             done=result['result'] != 'legacy')
                if result['result'] == 'legacy':
                    review.append('legacy_barrier_not_owned')
                elif result['result'] == 'superseded':
                    review.append('barrier_superseded_by:%s' % result.get('held_by'))
            except Exception as error:
                errors.append('barrier:%s' % type(error).__name__)
                settlement['barrier'] = {'required': True, 'done': False,
                                         'error': type(error).__name__}
        try:
            wake = self._revive_target(switch_id)
            reason = wake.get('reason')
            retryable = reason in ('generation_unknown', 'lost_race', 'route_missing',
                                   'target_goal_missing', 'switch_not_found')
            settlement['wake'] = {'required': True,
                                  'done': bool(wake.get('woken')) and not retryable,
                                  'route_state': wake.get('route_state'),
                                  'event': wake.get('event'),
                                  'reason': reason,
                                  'event_state': wake.get('event_state'),
                                  'held_by': wake.get('held_by')}
            if reason == 'target_not_schedulable':
                review.append('wake_skipped_target_not_schedulable')
            if reason == 'wake_already_delivered':
                review.append('wake_already_delivered')
            if reason == 'superseded':
                review.append('wake_superseded_by:%s' % wake.get('held_by'))
            if retryable:
                # 读不到代次、路由并发变化这类是真失败：不能记成已结算。
                errors.append('wake:%s' % reason)
            if wake.get('error'):
                errors.append('wake:%s' % wake['error'])
        except Exception as error:
            errors.append('wake:%s' % type(error).__name__)
            settlement['wake'] = {'required': True, 'done': False,
                                  'error': type(error).__name__}
        if review:
            settlement['review'] = review
        settled = not errors
        with self.history.db() as db:
            db.execute('UPDATE orchestration_switches SET settled=?,settlement=?,updated_at=? '
                       'WHERE switch_id=?',
                       (1 if settled else 0, json.dumps(settlement, ensure_ascii=False),
                        _now(), switch_id))
        if errors:
            self._event(None, 'switch_settlement_pending',
                        {'switch_id': switch_id, 'errors': errors})
        return {'switch_id': switch_id, 'settled': settled, 'errors': errors,
                'review': review, 'settlement': settlement}

    def finalize_pending(self, limit=20):
        """补完提交后崩溃留下的收尾（不推进任何切换、不跑模型）。"""
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT switch_id FROM orchestration_switches "
                "WHERE phase='switch_committed' AND coalesce(settled,0)=0 "
                'ORDER BY seq LIMIT ?', (int(limit),))]
        result = []
        for row in rows:
            try:
                result.append(self.finalize(row['switch_id']))
            except Exception as error:
                result.append({'switch_id': row['switch_id'], 'settled': False,
                               'reason': type(error).__name__})
        return result

    def abort(self, switch_id, reason, token):
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT phase,source_goal_id FROM orchestration_switches '
                             'WHERE switch_id=?', (switch_id,)).fetchone()
            if not row:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'switch_not_found'}
            if row['phase'] == 'switch_committed':
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': 'already_committed'}
            lease = self._lease_row(db)
            verdict = self._check_token(lease, token)
            if verdict:
                db.execute('ROLLBACK')
                return {'outcome': 'rejected', 'reason': verdict}
            db.execute("UPDATE orchestration_switches SET phase='aborted',failure_reason=?,"
                       'updated_at=?,settled=1 WHERE switch_id=?',
                       (reason, _now(), switch_id))
            source = row['source_goal_id']
            db.execute('COMMIT')
        barrier = None
        if self.control is not None and source:
            # 只清自己的屏障：旧切换的迟到中止不能解开同一目标上的新屏障。
            barrier = self.control.clear_barrier_for_switch(source, switch_id)
        return {'outcome': 'accepted', 'switch_id': switch_id, 'phase': 'aborted',
                'reason': reason, 'barrier': barrier}

    # ---- 3c3：恢复编排（只做检查、受控中止与安全重试） ----
    def inspect_recovery(self, switch_id):
        """只读：返回阶段、屏障、租约、未决动作、收尾状态与恢复建议。"""
        row = self.get(switch_id)
        if not row:
            return {'switch_id': switch_id, 'state': 'unknown_switch'}
        lease = self.lease.status()
        barrier = self.control.barrier(row['source_goal_id']) if self.control else None
        actions = self._action_state(row['source_goal_id'])
        phase = row['phase']
        token_matches = int(lease.get('fencing_token') or 0) == int(row['fencing_token'] or 0)
        advice = 'none'
        blocker = None
        if not actions['readable']:
            advice, blocker = 'needs_review', 'control_store_unreadable'
        elif actions['unknown']:
            advice, blocker = 'needs_review', 'unknown_actions_require_reconciliation'
        elif phase == 'switch_committed':
            if not row.get('settled'):
                advice = 'finalize'
            else:
                advice = 'clear_orphan_barrier' if barrier else 'none'
            if barrier and not token_matches:
                advice, blocker = 'needs_review', 'committed_but_generation_mismatch'
        elif phase in ('switch_requested', 'source_quiesced', 'target_admitted'):
            advice = 'abort_or_retry'
            if actions['pending']:
                blocker = 'source_has_pending_actions'
            elif phase == 'source_quiesced' and not row['source_checkpoint_id']:
                blocker = 'missing_checkpoint_evidence'
            elif lease.get('active_goal_id') != row['source_goal_id']:
                blocker = 'source_not_active'
        elif phase in ('aborted', 'needs_review'):
            advice = 'clear_orphan_barrier' if barrier else 'none'
        return {'switch_id': switch_id, 'phase': phase, 'advice': advice, 'blocker': blocker,
                'source_goal_id': row['source_goal_id'],
                'target_goal_id': row['target_goal_id'],
                'source_checkpoint_id': row['source_checkpoint_id'],
                'barrier': barrier, 'pending_actions': actions['pending'],
                'unknown_actions': actions['unknown'], 'actions_readable': actions['readable'],
                'settled': bool(row.get('settled')),
                'settlement': json.loads(row.get('settlement') or '{}'),
                'lease': {'owner_id': lease.get('owner_id'),
                          'fencing_token': lease.get('fencing_token'),
                          'active_goal_id': lease.get('active_goal_id')},
                'generation_matches_record': token_matches}

    def abort_recovery(self, switch_id, reason, token=None):
        """受控中止未提交的切换，并在确认安全后解除屏障。"""
        info = self.inspect_recovery(switch_id)
        if info.get('state') == 'unknown_switch':
            return {'outcome': 'rejected', 'reason': 'switch_not_found'}
        if info['phase'] == 'switch_committed':
            return {'outcome': 'rejected', 'reason': 'already_committed'}
        if not info['actions_readable']:
            return {'outcome': 'rejected', 'reason': 'control_store_unreadable'}
        if info['unknown_actions']:
            return {'outcome': 'rejected', 'reason': 'unknown_actions_require_reconciliation'}
        if token is not None:
            lease = self.lease.status()
            if int(lease.get('fencing_token') or 0) != int(token):
                return {'outcome': 'rejected', 'reason': 'lease_invalid'}
        return self.abort(switch_id, reason, token if token is not None else
                          self.lease.status().get('fencing_token'))

    def retry_recovery(self, switch_id, token, expected_state_version=None):
        """重新执行全部准入检查后再尝试推进；不沿用崩溃前的授权。"""
        info = self.inspect_recovery(switch_id)
        lease = self.lease.status()
        if info.get('state') == 'unknown_switch':
            return {'outcome': 'rejected', 'reason': 'switch_not_found'}
        if info['phase'] == 'switch_committed':
            # 已提交：唯一允许的动作是补完收尾。
            post = self.finalize(switch_id)
            return {**post, 'outcome': 'accepted', 'reason': 'already_committed',
                    'phase': 'switch_committed',
                    'fencing_token': lease.get('fencing_token')}
        if not info['actions_readable']:
            return {'outcome': 'rejected', 'reason': 'control_store_unreadable'}
        if info['unknown_actions']:
            return {'outcome': 'rejected', 'reason': 'unknown_actions_require_reconciliation'}
        lease = self.lease.status()
        if not lease.get('owner_id') or int(lease.get('fencing_token') or 0) != int(token):
            return {'outcome': 'rejected', 'reason': 'lease_invalid'}
        row = self.get(switch_id)
        if expected_state_version is not None:
            with self.history.db() as db:
                version = db.execute('SELECT version FROM orchestration_state '
                                     'WHERE id=1').fetchone()[0]
            if int(expected_state_version) != int(version):
                return {'outcome': 'rejected', 'reason': 'stale_version'}
        if row['phase'] == 'switch_requested':
            return self.advance(switch_id, 'source_quiesced', token,
                                {'checkpoint_id': row['source_checkpoint_id'],
                                 'run_id': row.get('run_id'),
                                 'event_id': row.get('event_id')})
        if row['phase'] == 'source_quiesced':
            return self.advance(switch_id, 'target_admitted', token)
        if row['phase'] == 'target_admitted':
            return self.commit(switch_id, token, checkpoint_id=row['source_checkpoint_id'],
                               run_id=row.get('run_id'), event_id=row.get('event_id'))
        return {'outcome': 'rejected', 'reason': 'phase_not_retryable', 'phase': row['phase']}

    def orphan_barriers(self):
        """屏障存在但对应切换已提交/不存在：属于提交后崩溃留下的残留。"""
        if self.control is None:
            return []
        result = []
        for barrier in self.control.barriers():
            switch_id = barrier.get('switch_id')
            if not switch_id:
                # 迁移前建立的屏障没有 switch_id：无法证明它已失效，绝不当成可清理的孤立屏障。
                continue
            switch = self.get(switch_id)
            if switch is None or switch['phase'] in ('switch_committed', 'aborted', 'needs_review'):
                result.append({'goal_id': barrier['goal_id'],
                               'switch_id': switch_id,
                               'switch_phase': (switch or {}).get('phase'),
                               'pending_actions': self._action_state(barrier['goal_id'])['pending']})
        return result

    def legacy_barriers(self):
        """没有 switch_id 的旧屏障：只报告，不参与自动清理。"""
        if self.control is None:
            return []
        return [{'goal_id': row['goal_id'], 'reason': row.get('reason')}
                for row in self.control.barriers() if not row.get('switch_id')]

    def clear_orphan_barrier(self, goal_id):
        """清理孤立屏障：必须确认没有未决动作，且没有仍在进行的切换。"""
        if self.control is None:
            return {'outcome': 'rejected', 'reason': 'no_control_store'}
        barrier = self.control.barrier(goal_id)
        if not barrier:
            return {'outcome': 'rejected', 'reason': 'no_barrier'}
        actions = self._action_state(goal_id)
        if not actions['readable']:
            return {'outcome': 'rejected', 'reason': 'control_store_unreadable'}
        if actions['pending']:
            return {'outcome': 'rejected', 'reason': 'pending_actions'}
        if not barrier.get('switch_id'):
            return {'outcome': 'rejected', 'reason': 'legacy_barrier_requires_manual_review'}
        switch = self.get(barrier['switch_id'])
        if switch and switch['phase'] in ('switch_requested', 'source_quiesced',
                                          'target_admitted'):
            return {'outcome': 'rejected', 'reason': 'switch_still_in_progress'}
        self.control.clear_barrier(goal_id)
        return {'outcome': 'accepted', 'goal_id': goal_id, 'reason': barrier['reason']}

    # ---- 查询与恢复 ----
    def get(self, switch_id):
        with self.history.db() as db:
            row = db.execute('SELECT * FROM orchestration_switches WHERE switch_id=?',
                             (switch_id,)).fetchone()
        return dict(row) if row else None

    def incomplete(self):
        marks = ','.join('?' for _ in PHASES[:3])
        with self.history.db() as db:
            rows = [dict(r) for r in db.execute(
                f'SELECT * FROM orchestration_switches WHERE phase IN ({marks}) '
                'ORDER BY seq', PHASES[:3])]
        return rows

    def recover(self):
        """只报告未完成切换与未完成收尾，不做任何推进、不改租约、不跑模型。"""
        pending = self.incomplete()
        with self.history.db() as db:
            unsettled = [dict(r) for r in db.execute(
                "SELECT switch_id,source_goal_id,target_goal_id,settlement "
                "FROM orchestration_switches WHERE phase='switch_committed' "
                'AND coalesce(settled,0)=0 ORDER BY seq')]
        return {'pending': len(pending), 'switches': [
            {'switch_id': row['switch_id'], 'phase': row['phase'],
             'source_goal_id': row['source_goal_id'], 'target_goal_id': row['target_goal_id'],
             'updated_at': row['updated_at']} for row in pending],
            'unsettled': [{'switch_id': row['switch_id'],
                           'target_goal_id': row['target_goal_id'],
                           'settlement': json.loads(row['settlement'] or '{}')}
                          for row in unsettled],
            'auto_advanced': False}

    # ---- 内部 ----
    def _ttl(self, db):
        try:
            return float(self.lease.ttl)
        except Exception:
            return 90.0

    def _lease_row(self, db):
        row = db.execute('SELECT owner_id,fencing_token,active_goal_id,expires_at '
                         'FROM model_loop_lease WHERE id=1').fetchone()
        return dict(row) if row else {}

    def _check_token(self, lease, token):
        if token is None or not lease.get('owner_id'):
            return 'lease_invalid'
        if int(lease.get('fencing_token') or 0) != int(token):
            return 'lease_invalid'
        expires = lease.get('expires_at')
        if expires and float(expires) <= time.time():
            return 'lease_invalid'
        return None

    def _epoch(self, db):
        try:
            row = db.execute('SELECT payload FROM orchestration_state WHERE id=1').fetchone()
            if row:
                return int(json.loads(row['payload']).get('environment_epoch') or 0)
        except Exception:
            pass
        return 0

    def _action_state(self, goal_id):
        """控制库动作状态：区分"确认为 0"与"读不到"。

        旧的实现把异常吞成 0，等于"控制库打不开 → 认定没有未决动作 → 允许切换"，
        这是 fail-open。这里返回三态：readable / pending / unknown / error。
        """
        if self.control is None:
            return {'readable': True, 'pending': 0, 'unknown': 0, 'error': None}
        try:
            with self.control.db() as db:
                pending = db.execute(
                    "SELECT COUNT(*) FROM actions WHERE task_id=? AND state IN "
                    "('queued','running')", (goal_id,)).fetchone()[0]
                unknown = db.execute(
                    "SELECT COUNT(*) FROM actions WHERE task_id=? AND state='unknown'",
                    (goal_id,)).fetchone()[0]
            return {'readable': True, 'pending': int(pending), 'unknown': int(unknown),
                    'error': None}
        except Exception as error:
            return {'readable': False, 'pending': None, 'unknown': None,
                    'error': type(error).__name__ + ': ' + str(error)[:200]}

    def _pending_actions(self, goal_id):
        state = self._action_state(goal_id)
        return state['pending'] if state['readable'] else None

    def _unknown_actions(self, goal_id):
        state = self._action_state(goal_id)
        return state['unknown'] if state['readable'] else None

    def _conversation_id(self, db):
        try:
            row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
            return row[0] if row else None
        except Exception:
            return None

    def _checkpoint_problem(self, db, row, checkpoint_id):
        """校验 checkpoint 证据的存在与归属：是不是来源目标线程的恢复点。

        库不存在/打不开 → 无法证明归属 → 阻止（不退化成"没有证据也算过"）。
        """
        if not checkpoint_id:
            return 'missing_checkpoint_evidence'
        thread = thread_for(self._conversation_id(db), row['source_goal_id'])
        if not thread:
            return 'source_thread_unknown'
        path = self.checkpoints_path
        if not path or not os.path.exists(path):
            return 'checkpoint_store_unavailable'
        conn = None
        try:
            conn = sqlite3.connect('file:%s?mode=ro' % path.replace('\\', '/'), uri=True,
                                   timeout=1.0)
            found = conn.execute('SELECT 1 FROM checkpoints WHERE thread_id=? AND checkpoint_id=?',
                                 (thread, checkpoint_id)).fetchone()
            if not found:
                return 'checkpoint_not_owned_by_source'
            return None
        except Exception:
            return 'checkpoint_store_unreadable'
        finally:
            if conn is not None:
                conn.close()

    def _settlement_problem(self, db, row, run_id, event_id):
        """校验结算目标：run 与入口事件必须真的属于来源目标、且是当次 run。

        旧实现的 event UPDATE 只按 `id`，run 命中 0 行时 route/task 照样被结算——
        也就是说，一个错的 run_id/event_id 也能把来源标成 yielded 并转走执行权。
        """
        source = row['source_goal_id']
        route = db.execute('SELECT state,active_run FROM task_routes WHERE task_id=?',
                           (source,)).fetchone()
        run = None
        if run_id:
            run = db.execute('SELECT id,task_id,event_id,state FROM task_runs WHERE id=?',
                             (run_id,)).fetchone()
            if not run:
                return 'settlement_run_not_found'
            if run['task_id'] != source:
                return 'settlement_run_belongs_to_other_task'
            if run['state'] not in ('running', 'reporting'):
                return 'settlement_run_not_active'
            latest = db.execute('SELECT id FROM task_runs WHERE task_id=? '
                                'ORDER BY rowid DESC LIMIT 1', (source,)).fetchone()
            if latest and latest['id'] != run_id:
                return 'settlement_run_not_current'
            if route and route['active_run'] and route['active_run'] != run_id:
                return 'settlement_route_points_to_other_run'
            if event_id and run['event_id'] != event_id:
                return 'settlement_event_not_entry_of_run'
        else:
            if route and route['state'] == 'running':
                return 'settlement_run_unknown'
            if event_id:
                return 'settlement_event_without_run'
        if event_id:
            event = db.execute('SELECT task_id,state FROM event_inbox WHERE id=?',
                               (event_id,)).fetchone()
            if not event:
                return 'settlement_event_not_found'
            if event['task_id'] != source:
                return 'settlement_event_belongs_to_other_task'
        return None

    def _settle_source(self, db, row, run_id, event_id):
        """在同库事务内结算来源的 run/route/task/入口事件（不跨库）。

        调用前必须已通过 `_settlement_problem`：这里的 UPDATE 只针对**已验证**的
        run 与入口事件，不再出现"run 命中 0 行但 route 照样被结算"。
        """
        source = row['source_goal_id']
        result = {'run_id': run_id, 'event_id': event_id, 'run': 0, 'route': 0, 'task': 0,
                  'event': 0}
        if run_id:
            result['run'] = db.execute(
                "UPDATE task_runs SET state='yielded',finished=? WHERE id=? AND task_id=? "
                "AND state IN ('running','reporting')", (_now(), run_id, source)).rowcount
            result['route'] = db.execute(
                "UPDATE task_routes SET state='yielded',active_run=NULL,version=version+1 "
                "WHERE task_id=? AND state IN ('running','queued','reporting') "
                'AND (active_run IS NULL OR active_run=?)', (source, run_id)).rowcount
        else:
            result['route'] = db.execute(
                "UPDATE task_routes SET state='yielded',active_run=NULL,version=version+1 "
                "WHERE task_id=? AND state IN ('running','queued','reporting') "
                'AND active_run IS NULL', (source,)).rowcount
        result['task'] = db.execute(
            "UPDATE tasks SET state='yielded' WHERE id=? AND state IN ('running','queued')",
            (source,)).rowcount
        if event_id:
            result['event'] = db.execute(
                "UPDATE event_inbox SET state='handled',lease_until=NULL,error='yielded_to_switch' "
                "WHERE id=? AND task_id=? AND state IN ('claimed','received','deferred')",
                (event_id, source)).rowcount
        result['at'] = _now()
        return result

    def _admit_problem(self, db, row):
        target = row['target_goal_id']
        goal = db.execute('SELECT t.workspace, r.state FROM tasks t LEFT JOIN task_routes r '
                          'ON r.task_id=t.id WHERE t.id=?', (target,)).fetchone()
        if not goal:
            return 'target_not_found'
        if (goal['workspace'] or 'default') != self.workspace:
            return 'target_outside_workspace'
        # yielded 目标正是"切回去"的合法目标：它会在 commit 时被恢复为 queued。
        if goal['state'] not in ('queued', 'running', 'yielded'):
            return 'target_not_schedulable'
        return None

    def _quiesce_problem(self, db, row, lease, evidence):
        """进入 source_quiesced 的证据要求（不接受自我声明）。"""
        source = row['source_goal_id']
        # actions 在控制库（另一文件），不能与本事务同事务；这里读取"紧邻事务前"的事实，
        # 并在事务内重新校验租约与阶段，保证不会基于明显过期的证据推进。
        actions = self._action_state(source)
        if not actions['readable']:
            return 'control_store_unreadable'
        if actions['pending']:
            return 'source_has_pending_actions'
        if actions['unknown']:
            return 'unknown_actions_require_reconciliation'
        checkpoint_id = (evidence or {}).get('checkpoint_id')
        problem = self._checkpoint_problem(db, row, checkpoint_id)
        if problem:
            return problem
        if (evidence or {}).get('run_id') or (evidence or {}).get('event_id'):
            problem = self._settlement_problem(db, row, (evidence or {}).get('run_id'),
                                               (evidence or {}).get('event_id'))
            if problem:
                return problem
        if lease.get('active_goal_id') and lease['active_goal_id'] != source:
            return 'source_is_not_active_goal'
        return None

    def _event(self, goal_id, kind, payload):
        try:
            self.history.event(goal_id, {'kind': kind, **payload})
        except Exception:
            pass

    def _revive_target(self, switch_id, goal_id=None):
        """把目标恢复为可调度，并在**同一账本事务**里投出唤醒事件。

        为什么不分成两步：旧实现先提交 `yielded→queued`、再单独 emit。两者之间
        进程退出或抛异常，路由已经是 queued，`finalize` 重跑就只会返回
        "not_yielded"，把一次丢掉的唤醒记成 `settled=1`。

        幂等键带 `switch_id`：`resume:<goal>:<switch_id>`。同一目标第二次真正恢复
        （A→B→A→B→A）会拿到新的 switch_id，因此得到独立事件；同一次切换重试只
        会命中同一行，不会重复入队。

        重跑安全：本事务**先**查该切换的唤醒是否已经落过库。
        - 已落库 → 这条切换的唤醒已经交付过，路由一律不动（零改动），直接返回
          `wake_already_delivered`。否则会出现"B 在 S2 里又 yielded，重跑 S1 把它
          翻成 queued，而事件被 S1 的已处理事件去重"→ queued 但永远不会被认领。
        - 未落库且目标仍是 yielded，但当前生效的切换已经不是这条（被后继切换替代）
          → 记 `superseded`，同样不动路由。
        - 读不到 generation 这类真失败 → 返回错误，不能当成已结算。
        """
        row = self.get(switch_id) if switch_id else None
        if switch_id and row is None:
            return {'woken': False, 'reason': 'switch_not_found'}
        goal_id = goal_id or (row or {}).get('target_goal_id')
        if not goal_id:
            return {'woken': False, 'reason': 'target_goal_missing'}
        source_id = 'resume:%s:%s' % (goal_id, switch_id or 'manual')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            route = db.execute('SELECT state FROM task_routes WHERE task_id=?',
                               (goal_id,)).fetchone()
            if not route:
                db.execute('ROLLBACK')
                return {'woken': False, 'reason': 'route_missing'}
            state = route['state']
            existing = db.execute('SELECT id,state FROM event_inbox WHERE type=? AND source=? '
                                  'AND source_id=?', ('task.wake', 'switch', source_id)).fetchone()
            if existing is not None:
                # 这条切换的唤醒已经持久化（可能已被认领或处理）：不许再动路由。
                db.execute('ROLLBACK')
                return {'woken': True, 'route_state': state, 'event': existing['id'],
                        'event_state': existing['state'], 'flipped': False,
                        'reason': 'wake_already_delivered'}
            current = self._current_switch_id(db)
            if switch_id and current not in (None, switch_id):
                # 未唤醒的旧提交已被后继切换替代：显式记 superseded，不改当前路由。
                db.execute('ROLLBACK')
                return {'woken': False, 'route_state': state,
                        'reason': 'superseded', 'held_by': current}
            if state in ('cancelled', 'answered', 'error', 'verified', 'needs_review'):
                # 不唤醒已取消/已终结的目标：切换只转移执行权，不复活目标。
                db.execute('ROLLBACK')
                return {'woken': False, 'route_state': state,
                        'reason': 'target_not_schedulable'}
            flipped = False
            if state == 'yielded':
                changed = db.execute(
                    "UPDATE task_routes SET state='queued',active_run=NULL,version=version+1 "
                    "WHERE task_id=? AND state='yielded'", (goal_id,)).rowcount
                if changed != 1:
                    db.execute('ROLLBACK')
                    return {'woken': False, 'reason': 'lost_race'}
                db.execute("UPDATE tasks SET state='queued' WHERE id=? AND state='yielded'",
                           (goal_id,))
                flipped = True
            elif state != 'queued':
                db.execute('ROLLBACK')
                return {'woken': False, 'route_state': state, 'reason': 'not_resumable'}
            generation = None
            try:
                generation = db.execute("SELECT value FROM settings WHERE key='conversation_id'"
                                        ).fetchone()[0]
            except Exception:
                generation = None
            if not generation:
                db.execute('ROLLBACK')
                return {'woken': False, 'reason': 'generation_unknown'}
            # 同一目标同代的**旧 switch 唤醒**若仍待领取，本次权威唤醒将其作废，
            # 避免更早的 priority 20 旧事件抢先成为新 run 的起点。仅限 received/deferred、
            # 且 source 明确来自 switch 的 task.wake；不碰已处理事件、web.* 或其它目标。
            if switch_id:
                db.execute(
                    "UPDATE event_inbox SET state='ignored', lease_until=NULL, "
                    "error='superseded_by_switch' "
                    "WHERE task_id=? AND generation=? AND type='task.wake' "
                    "AND source='switch' AND state IN ('received','deferred') "
                    "AND source_id != ?",
                    (goal_id, generation, source_id))
            payload = {'reason': 'goal_resumed_after_switch'}
            if switch_id:
                payload['switch_id'] = switch_id
            try:
                event = self._insert_wake(db, generation, goal_id, switch_id, source_id, payload)
            except Exception as error:
                # 事件写不进去就整笔回滚：宁可路由仍是 yielded（下次收尾重来），
                # 也不要留下"可调度但永远不会被唤醒"的中间态。
                db.execute('ROLLBACK')
                return {'woken': False, 'route_state': state,
                        'error': type(error).__name__}
            db.execute('COMMIT')
        return {'woken': True, 'route_state': 'queued', 'event': event, 'flipped': flipped}

    @staticmethod
    def _trim_pointers(pointers, limit=20):
        """恢复指针有界：超出时保留最近让出的那些（与编排模块同一口径）。"""
        if len(pointers) <= limit:
            return pointers
        ordered = sorted(pointers.items(), key=lambda item: item[1].get('yielded_at') or '')
        return dict(ordered[-limit:])

    def _current_switch_id(self, db):
        """当前生效的切换（编排状态里记录的那个），读不到时返回 None。"""
        try:
            row = db.execute('SELECT payload FROM orchestration_state WHERE id=1').fetchone()
            reason = json.loads(row['payload']).get('active_reason') or {}
            return reason.get('switch_id')
        except Exception:
            return None

    def _insert_wake(self, db, generation, goal_id, switch_id, source_id, payload):
        from .event_runtime import uid
        runtime = self.runtime
        if runtime is None:
            from .event_runtime import EventRuntime
            runtime = EventRuntime(self.history)
        return runtime._insert(db, uid('event'), generation, 'task.wake', goal_id,
                               'switch', source_id, payload, 20,
                               'switch:' + str(switch_id) if switch_id else None)
