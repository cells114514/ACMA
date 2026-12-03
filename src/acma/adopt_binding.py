"""采纳前的**真实认领绑定**校验（默认 off、纯只读、不写库）。

背景：候选在 `queued` 时被接纳，随后真实认领会推进 `task_routes.version`。不能靠"忽略版本"
放行——必须能把"版本变化"绑定到**该 run 的真实认领事件**上，否则拒绝。

判定（只读）：
1. 当前路由必须存在且与候选同代；
2. 若 `route_version` 与候选一致 ⇒ `binding='unchanged'`；
3. 若不一致 ⇒ 必须能证明是**本次认领**造成：存在 `task_runs(id=run_id, task_id=goal)` 且
   存在与该 run 关联的认领事件（`event_inbox.source_id` 为 run 相关，或 `task_runs.started`
   晚于候选接纳时间）——否则 `route_version_unexplained`；
4. 用户修订 / 暂停 / 取消 / 既有权威计划一律拒绝。

返回 `observed` 携带**真实前后值**，便于诊断（含 route 版本、run 状态、候选版本）。
"""
from __future__ import annotations

import json

ACCEPTABLE_RUN_STATES = ('running', 'reporting')
CLAIM_STATES = ('claimed', 'received', 'handled', 'deferred')


def resolve_active(history, goal_id):
    """只读：当前路由/目标投影/最新 run 的真实值。"""
    with history.db() as db:
        route = db.execute('SELECT state, version, generation FROM task_routes WHERE task_id=?',
                           (goal_id,)).fetchone()
        task = db.execute('SELECT goal FROM tasks WHERE id=?', (goal_id,)).fetchone()
        columns = {c[1] for c in db.execute('PRAGMA table_info(scheduler_goals)')}
        goal = db.execute('SELECT plan_revision, ' +
                          ('active_step_id' if 'active_step_id' in columns else 'NULL') +
                          ' AS active_step_id FROM scheduler_goals WHERE goal_id=?',
                          (goal_id,)).fetchone()
        run = db.execute('SELECT id, state, started FROM task_runs WHERE task_id=? '
                         'ORDER BY rowid DESC LIMIT 1', (goal_id,)).fetchone()
        return {'route_state': route['state'] if route else None,
                'route_version': int(route['version']) if route else None,
                'route_generation': route['generation'] if route else None,
                'goal_text': task['goal'] if task else None,
                'plan_revision': int(goal['plan_revision']) if goal else None,
                'active_step_id': goal['active_step_id'] if goal else None,
                'run_id': run['id'] if run else None,
                'run_state': run['state'] if run else None,
                'run_started': run['started'] if run else None}


def claim_binding(history, goal_id, job_id, run_id):
    """返回 `{'ok','reason','binding','observed'}`；不写库、不派发。"""
    from .candidate_planner import content_of

    observed = resolve_active(history, goal_id)
    with history.db() as db:
        rows = [dict(r) for r in db.execute(
            'SELECT candidate_version, content_revision, route_version, step_id, dependencies '
            'FROM candidate_ready_steps WHERE goal_id=? AND job_id=? LIMIT 200', (goal_id, job_id))]
        if not rows:
            return {'ok': False, 'reason': 'candidate_missing', 'observed': observed}
        generation_row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
        generation = str(generation_row[0]) if generation_row else str(history.conversation_id)
        if str(observed['route_generation']) != generation:
            return {'ok': False, 'reason': 'other_generation', 'observed': observed}
        if observed['route_state'] == 'paused_by_user':
            return {'ok': False, 'reason': 'paused_by_user', 'observed': observed}
        if observed['route_state'] in ('cancelled', 'verified', 'answered', 'error'):
            return {'ok': False, 'reason': 'route_terminal:%s' % observed['route_state'],
                    'observed': observed}
        if observed['active_step_id']:
            return {'ok': False, 'reason': 'plan_already_exists', 'observed': observed}
        live = db.execute("SELECT COUNT(*) FROM scheduler_steps WHERE goal_id=? "
                          "AND status IN ('pending','running')", (goal_id,)).fetchone()
        if live and int(live[0]) > 0:
            return {'ok': False, 'reason': 'plan_already_exists', 'observed': observed}
        identity = content_of(db, generation, goal_id,
                              observed['goal_text'] or '')['identity']
        if identity != rows[0]['content_revision']:
            return {'ok': False, 'reason': 'content_revision_changed', 'observed': observed}
        candidate_version = int(rows[0]['route_version'])
        observed = dict(observed, candidate_route_version=candidate_version)
        # 真实首次认领只 INSERT task_runs + UPDATE route.state/active_run，**不推进 version**。
        # 因此候选与当前路由版本必须精确一致；任何无法由权威事件证明的增量一律拒绝。
        if candidate_version != int(observed['route_version'] or 0):
            return {'ok': False, 'reason': 'route_version_changed_unproven', 'observed': observed}
        if not run_id:
            return {'ok': False, 'reason': 'active_run_missing', 'observed': observed}
        route_active = db.execute('SELECT active_run FROM task_routes WHERE task_id=?',
                                  (goal_id,)).fetchone()
        if route_active is None or route_active['active_run'] != run_id:
            return {'ok': False, 'reason': 'route_active_run_mismatch', 'observed': observed}
        run = db.execute('SELECT id, task_id, state, event_id FROM task_runs WHERE id=?',
                         (run_id,)).fetchone()
        if run is None or run['task_id'] != goal_id:
            return {'ok': False, 'reason': 'active_run_missing', 'observed': observed}
        if run['state'] not in ACCEPTABLE_RUN_STATES:
            return {'ok': False, 'reason': 'active_run_not_authoritative', 'observed': observed}
        latest = db.execute('SELECT id FROM task_runs WHERE task_id=? '
                            'ORDER BY rowid DESC LIMIT 1', (goal_id,)).fetchone()
        if latest is None or latest['id'] != run_id:
            return {'ok': False, 'reason': 'active_run_superseded', 'observed': observed}
        if not run['event_id']:
            return {'ok': False, 'reason': 'claim_event_unproven', 'observed': observed}
        # 权威存储是 event_inbox.id（EventRuntime.begin 也按它 SELECT）；不查 events payload
        inbox = db.execute('SELECT id, task_id, generation, state FROM event_inbox WHERE id=?',
                           (run['event_id'],)).fetchone()
        if inbox is None:
            return {'ok': False, 'reason': 'claim_event_unproven', 'observed': observed}
        if inbox['task_id'] != goal_id:
            return {'ok': False, 'reason': 'claim_event_other_task', 'observed': observed}
        if str(inbox['generation']) != generation:
            return {'ok': False, 'reason': 'claim_event_other_generation', 'observed': observed}
        if inbox['state'] not in CLAIM_STATES:
            return {'ok': False, 'reason': 'claim_event_not_active:%s' % inbox['state'],
                    'observed': observed}
        binding = 'proven'
        return {'ok': True, 'reason': 'ok', 'binding': binding,
                'candidate_version': rows[0]['candidate_version'],
                'observations': {'observed': observed,
                                 'candidate_route_version': candidate_version},
                'writes': False, 'dispatches': False}
