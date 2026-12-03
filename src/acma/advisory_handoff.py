"""SAMG-4e：把一条建议交接给**现有** SwitchProtocol（复用真实安全边界，不另造协议）。

要点（按源码事实修正归因）：
- 模型租约 `ModelLoopLease(self.history)` 与 `orchestration_switches` **同库**（`history`），
  所以 `commit()` 的 `BEGIN IMMEDIATE` 内推进租约代际与切换是**原子的**；
- 控制库（`control`）只承载 GUI 动作/暂停/屏障：`request()` 在 history 事务内**先立屏障**，
  `finalize()` 在事务外清屏障并唤醒目标 —— 这是既有的、跨库**非原子但可恢复**边界；
- 因此本模块**不新增两阶段协议**，只做：入参校验 → `request → advance → commit → finalize`。

授权边界（绝不把历史记录直接当授权）：
- `advisory_submissions.eligible_for_execution` 始终为 0，**只作记录**，本模块不读取它作为许可；
- 必须由调用方显式给出 `token`（租约 token）与 `selection`（要交接的 `(goal_id, step_id)` 与版本），
  并在交接前重验：提交记录存在、代际一致、路由未暂停/未取消、版本未漂移；
- 人工暂停/取消、未确认动作、失效 token、过期建议一律拒绝，不产生任何切换。
"""
from __future__ import annotations

import json

from . import advisory_ledger
from .ready_snapshot import verify_receipt, yielded_active_step


def _submission(history, plan_id):
    for row in advisory_ledger.entries(history):
        if row['plan_id'] == plan_id:
            return row
    return None


def _commit_problem(db, plan_id, expected, row):
    """commit 事务内重验：真实 switch row + 提交记录 + 当前权威状态。"""
    submission = db.execute('SELECT goal_id, generation, plan_revision, dirty_seq, '
                            'route_version, step_versions FROM advisory_submissions '
                            'WHERE plan_id=?', (plan_id,)).fetchone()
    if submission is None:
        return 'submission_missing'
    if row is not None:
        if row.get('target_goal_id') != submission['goal_id']:
            return 'switch_target_mismatch'
        if row.get('source_goal_id') == submission['goal_id']:
            return 'switch_source_is_target'
        if expected.get('switch_id') and row.get('switch_id') != expected['switch_id']:
            return 'switch_id_mismatch'
    if submission['goal_id'] != expected['goal_id']:
        return 'selection_goal_mismatch'
    from .adoption import unverified_goals
    generation_row = db.execute("SELECT value FROM settings WHERE key='conversation_id'")
    current = generation_row.fetchone()
    blocked = unverified_goals(db, current[0] if current else None)
    if '__unknown__' in blocked or submission['goal_id'] in blocked:
        return 'adoption_unverified'
    current = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
    generation = str(current[0]) if current else None
    if generation is not None and generation != submission['generation']:
        return 'stale_generation'
    step = db.execute('SELECT step_id, status, version, plan_revision, dependencies, '
                      'checkpoint_ref FROM scheduler_steps WHERE goal_id=? AND step_id=?',
                      (expected['goal_id'], expected['step_id'])).fetchone()
    if step is None:
        return 'step_missing'
    recorded = json.loads(submission['step_versions'] or '{}')
    if recorded.get(expected['step_id']) != int(step['version']):
        return 'step_version_changed'
    if int(step['plan_revision']) != int(submission['plan_revision']):
        return 'step_plan_revision_changed'
    columns = {c[1] for c in db.execute('PRAGMA table_info(scheduler_goals)')}
    dirty = 'coalesce(dirty_seq,0)' if 'dirty_seq' in columns else '0'
    active = 'active_step_id' if 'active_step_id' in columns else 'NULL'
    goal = db.execute('SELECT plan_revision, ' + dirty + ' AS dirty_seq, run_id, '
                      + active + ' AS active_step_id '
                      'FROM scheduler_goals WHERE goal_id=?', (expected['goal_id'],)).fetchone()
    if goal is None:
        return 'goal_not_projected'
    if int(goal['plan_revision']) != int(submission['plan_revision']):
        return 'plan_revision_changed'
    if int(goal['dirty_seq']) != int(submission['dirty_seq']):
        return 'dirty_seq_changed'
    done = {r['step_id'] for r in db.execute(
        "SELECT step_id FROM scheduler_steps WHERE goal_id=? AND status='completed' "
        'AND plan_revision=?', (expected['goal_id'], goal['plan_revision']))}
    deps = json.loads(step['dependencies'] or '[]') if step['dependencies'] else []
    if any(dep not in done for dep in deps):
        return 'dependency_unsatisfied'
    route = db.execute('SELECT state, version, generation FROM task_routes WHERE task_id=?',
                       (expected['goal_id'],)).fetchone()
    if route is None:
        return 'route_missing'
    if route['state'] == 'paused_by_user':
        return 'paused_by_user'
    yielded = route['state'] == 'yielded'
    if yielded:
        if str(route['generation']) != str(submission['generation']):
            return 'yielded_generation_mismatch'
        ok, why = yielded_active_step(db, expected['goal_id'], goal['run_id'],
                                      goal['active_step_id'], [dict(step)],
                                      goal['plan_revision'])
        if not ok:
            return 'yielded_not_restorable:' + why
    elif step['status'] != 'pending':
        return 'step_not_pending'
    if int(route['version']) != int(submission['route_version']):
        return 'route_version_changed'
    if goal['run_id']:
        if not step['checkpoint_ref']:
            return 'checkpoint_ref_missing'
        checkpoint = db.execute('SELECT checkpoint_id, run_id, receipt_seq '
                                'FROM scheduler_checkpoints WHERE goal_id=? AND checkpoint_id=?',
                                (expected['goal_id'], step['checkpoint_ref'])).fetchone()
        if yielded and (checkpoint is None or checkpoint['run_id'] != goal['run_id']):
            return 'yielded_checkpoint_run_mismatch'
        ok, reason = verify_receipt(db, expected['goal_id'], goal['run_id'], dict(step),
                                    dict(checkpoint) if checkpoint else None,
                                    goal['plan_revision'])
        if not ok:
            return 'checkpoint_untrusted:' + reason
    return None


def prepare(history, plan_id, selection):
    """只读前置校验；返回 `(ok, reason, target)`。"""
    row = _submission(history, plan_id)
    if row is None:
        return False, 'submission_missing', None
    if row['status'] != 'advisory_only':
        return False, 'submission_not_advisory', None
    if not isinstance(selection, dict) or not selection.get('goal_id'):
        return False, 'selection_missing', None
    if selection['goal_id'] != row['goal_id']:
        return False, 'selection_goal_mismatch', None
    with history.db() as db:
        current = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
        generation = str(current[0]) if current else str(history.conversation_id)
        if generation != row['generation']:
            return False, 'stale_generation', None
        route = db.execute('SELECT state, version, generation FROM task_routes '
                           'WHERE task_id=?',
                           (row['goal_id'],)).fetchone()
        if route is None:
            return False, 'route_missing', None
        if route['state'] == 'paused_by_user':
            return False, 'paused_by_user', None
        if route['state'] in ('cancelled', 'verified', 'answered', 'error'):
            return False, 'route_terminal:%s' % route['state'], None
        if int(route['version']) != int(row['route_version']):
            return False, 'route_version_changed', None
        # 精确步骤与版本：必须与提交记录、当前投影、快照成员一致
        if not selection.get('step_id'):
            return False, 'selection_step_missing', None
        step = db.execute('SELECT step_id, status, version, plan_revision, dependencies, '
                          'checkpoint_ref FROM scheduler_steps WHERE goal_id=? AND step_id=?',
                          (row['goal_id'], selection['step_id'])).fetchone()
        if step is None:
            return False, 'step_missing', None
        if int(step['plan_revision']) != int(row['plan_revision']):
            return False, 'step_plan_revision_changed', None
        recorded = json.loads(row['step_versions'] or '{}')
        if recorded.get(selection['step_id']) != int(step['version']):
            return False, 'step_version_changed', None
        if 'step_version' in selection and int(selection['step_version']) != int(step['version']):
            return False, 'selection_step_version_changed', None
        columns = {c[1] for c in db.execute('PRAGMA table_info(scheduler_goals)')}
        dirty = 'coalesce(dirty_seq,0)' if 'dirty_seq' in columns else '0'
        active = 'active_step_id' if 'active_step_id' in columns else 'NULL'
        goal = db.execute('SELECT plan_revision, ' + dirty + ' AS dirty_seq, run_id, '
                          + active + ' AS active_step_id '
                          'FROM scheduler_goals WHERE goal_id=?', (row['goal_id'],)).fetchone()
        if goal is None:
            return False, 'goal_not_projected', None
        if int(goal['plan_revision']) != int(row['plan_revision']):
            return False, 'plan_revision_changed', None
        if int(goal['dirty_seq']) != int(row['dirty_seq']):
            return False, 'dirty_seq_changed', None
        route_yielded = str(route['state']) == 'yielded'
        if route_yielded:
            _gen = route['generation'] if 'generation' in route.keys() else None
            _sub_gen = row['generation'] if 'generation' in row.keys() else None
            if _gen is None or _sub_gen is None:
                return False, 'yielded_generation_missing', None
            if str(_gen) != str(_sub_gen):
                return False, 'yielded_generation_mismatch', None
            ok, why = yielded_active_step(db, row['goal_id'], goal['run_id'],
                                          goal['active_step_id'], [dict(step)],
                                          goal['plan_revision'])
            if not ok:
                return False, 'yielded_not_restorable:' + why, None
            done = {r['step_id'] for r in db.execute(
                "SELECT step_id FROM scheduler_steps WHERE goal_id=? AND status='completed' "
                'AND plan_revision=?', (row['goal_id'], goal['plan_revision']))}
            deps = json.loads(step['dependencies'] or '[]') if step['dependencies'] else []
            if any(dep not in done for dep in deps):
                return False, 'dependency_unsatisfied', None
        elif step['status'] != 'pending':
            return False, 'step_not_pending:%s' % step['status'], None
        if goal['run_id']:
            if not step['checkpoint_ref']:
                return False, 'checkpoint_ref_missing', None
            checkpoint = db.execute(
                'SELECT checkpoint_id, run_id, receipt_seq FROM scheduler_checkpoints '
                'WHERE goal_id=? AND checkpoint_id=?',
                (row['goal_id'], step['checkpoint_ref'])).fetchone()
            if route_yielded and (checkpoint is None
                                  or checkpoint['run_id'] != goal['run_id']):
                return False, 'yielded_checkpoint_run_mismatch', None
            ok, reason = verify_receipt(db, row['goal_id'], goal['run_id'], dict(step),
                                        dict(checkpoint) if checkpoint else None,
                                        goal['plan_revision'])
            if not ok:
                return False, 'checkpoint_untrusted:' + reason, None
    return True, 'ok', row['goal_id']


def handoff(history, protocol, plan_id, selection, token, evidence=None, enabled=False):
    """显式交接。**默认不可执行**：只有 `enabled=True` 且完整证据齐备才走到 commit。

    当前事实：完整合法链路（source_quiesced / target_admitted 的权威证据）尚未验证，
    因此默认返回 `rehearsal`（只做只读前置校验），**不写 switch、不立屏障、不改租约**。
    调用方自报的 `evidence` 一律不作为权威证据（不做转发）。
    """
    ok, reason, target = prepare(history, plan_id, selection)
    if not ok:
        return {'outcome': 'rejected', 'reason': reason, 'wrote': False,
                'stage': 'prepare', 'executed': False}
    if not enabled:
        return {'outcome': 'rehearsal', 'reason': 'entry_not_enabled',
                'target': target, 'wrote': False, 'executed': False,
                'note': '完整权威 phase 证据未验证；入口保持不可执行'}
    if evidence:
        return {'outcome': 'rejected', 'reason': 'self_certified_evidence_rejected',
                'wrote': False, 'stage': 'evidence', 'executed': False}
    # 尚未接上权威 phase 证据生成器（_yield_to_proposal 的共用探针）⇒ 即使 enabled 也不 request
    return {'outcome': 'blocked', 'reason': 'authoritative_evidence_unavailable',
            'stage': 'evidence', 'wrote': False, 'executed': False}
    requested = protocol.request(target, token, decision_id=plan_id)
    if requested.get('outcome') == 'rejected':
        return {'outcome': 'rejected', 'reason': requested.get('reason'),
                'stage': 'request', 'wrote': False, 'executed': False}
    switch_id = requested.get('switch_id') or requested.get('id')
    expected = {'goal_id': target, 'step_id': selection['step_id'],
                'switch_id': switch_id}

    def validator(db, row):
        """4e 专用：在 commit 的同一事务内重验来源建议绑定（prepare 之后可能被编辑）。"""
        return _commit_problem(db, plan_id, expected, row)

    committed = protocol.commit(switch_id, token, validator=validator)
    if committed.get('outcome') != 'accepted':
        aborted = protocol.abort(switch_id, 'commit_rejected:%s' % committed.get('reason'), token)
        return {'outcome': 'rejected', 'reason': committed.get('reason'), 'stage': 'commit',
                'switch_id': switch_id, 'wrote': True, 'aborted': aborted,
                'executed': False}
    finalized = protocol.finalize(switch_id)
    settled = bool((finalized or {}).get('settled')) if isinstance(finalized, dict) else False
    return {'outcome': 'accepted' if settled else 'pending_finalize',
            'switch_id': switch_id, 'phase': committed.get('phase'),
            'idempotent': bool(committed.get('idempotent')),
            'settled': settled, 'finalized': finalized,
            'wrote': True, 'executed': True, 'eligible_for_execution': False}
