"""provisional → 权威计划的**纯只读**采纳校验器（默认 off，不写库、不派发）。

定位：`project_scheduler_plan()` 只是权威计划创建后的投影，不能拿它当创建入口。
本模块只做一件事：把"已接纳的 provisional 候选"转换为**符合 create_plan 正规 schema** 的
plan-input，并在只读事务内验证身份与前置条件；不调用 create_plan、不写 StepStore、不改 state。

拒绝条件（任一即拒，绝不编造字段）：
- 候选池不存在 / job 与目标不匹配；
- 非当前 generation；
- 内容修订或 route_version 与候选记录不一致（旧候选）；
- 候选步骤缺 `entry_condition` 或 `completion_condition`（必须由调用方显式提供）；
- 当前没有**合法 active run**（`task_runs` 该目标最新行且 state ∈ running/reporting）；
- 目标已存在有效权威计划（`active_step_id` 非空，或存在 pending/running 步骤）。
"""
from __future__ import annotations

import json

ACCEPTABLE_RUN_STATES = ('running', 'reporting')


def build_plan_input(history, goal_id, job_id, run_id, conditions=None):
    """返回 `{'ok', 'reason', 'plan'}`；`conditions={step_id: {'entry_condition','completion_condition'}}`。"""
    from .candidate_planner import content_of

    conditions = conditions or {}
    with history.db() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='candidate_ready_steps'").fetchone()
        if not exists:
            return {'ok': False, 'reason': 'provisional_absent'}
        rows = [dict(r) for r in db.execute(
            'SELECT job_id, candidate_version, content_revision, route_version, step_id, '
            'title, dependencies FROM candidate_ready_steps WHERE goal_id=? AND job_id=? '
            'ORDER BY step_id LIMIT 100', (goal_id, job_id))]
        if not rows:
            return {'ok': False, 'reason': 'candidate_missing'}
        generation_row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
        generation = str(generation_row[0]) if generation_row else str(history.conversation_id)
        route = db.execute('SELECT state, version, generation FROM task_routes WHERE task_id=?',
                           (goal_id,)).fetchone()
        if route is None:
            return {'ok': False, 'reason': 'route_missing'}
        if str(route['generation']) != generation:
            return {'ok': False, 'reason': 'other_generation'}
        if int(route['version']) != int(rows[0]['route_version']):
            return {'ok': False, 'reason': 'route_version_changed'}
        task = db.execute('SELECT goal FROM tasks WHERE id=?', (goal_id,)).fetchone()
        if task is None:
            return {'ok': False, 'reason': 'goal_missing'}
        identity = content_of(db, generation, goal_id, task['goal'] or '')['identity']
        if identity != rows[0]['content_revision']:
            return {'ok': False, 'reason': 'content_revision_changed'}
        goals_columns = {c[1] for c in db.execute('PRAGMA table_info(scheduler_goals)')}
        active = db.execute('SELECT ' + ('active_step_id' if 'active_step_id' in goals_columns
                                         else 'NULL') + ' AS a FROM scheduler_goals WHERE goal_id=?',
                            (goal_id,)).fetchone()
        if active is not None and active['a']:
            return {'ok': False, 'reason': 'plan_already_exists'}
        live = db.execute("SELECT COUNT(*) FROM scheduler_steps WHERE goal_id=? "
                          "AND status IN ('pending','running')", (goal_id,)).fetchone()
        if live and int(live[0]) > 0:
            return {'ok': False, 'reason': 'plan_already_exists'}
        run = db.execute('SELECT task_id, state FROM task_runs WHERE id=?',
                         (run_id,)).fetchone() if run_id else None
        if run is None or run['task_id'] != goal_id:
            return {'ok': False, 'reason': 'active_run_missing'}
        if run['state'] not in ACCEPTABLE_RUN_STATES:
            return {'ok': False, 'reason': 'active_run_not_authoritative'}
        latest = db.execute('SELECT id FROM task_runs WHERE task_id=? ORDER BY rowid DESC LIMIT 1',
                            (goal_id,)).fetchone()
        if latest is None or latest['id'] != run_id:
            return {'ok': False, 'reason': 'active_run_superseded'}
        steps = []
        for row in rows:
            extra = conditions.get(row['step_id']) or {}
            entry = extra.get('entry_condition')
            completion = extra.get('completion_condition')
            if not isinstance(entry, str) or not entry.strip():
                return {'ok': False, 'reason': 'entry_condition_missing:%s' % row['step_id']}
            if not isinstance(completion, str) or not completion.strip():
                return {'ok': False, 'reason': 'completion_condition_missing:%s' % row['step_id']}
            try:
                deps = json.loads(row['dependencies'] or '[]')
            except ValueError:
                return {'ok': False, 'reason': 'dependencies_malformed:%s' % row['step_id']}
            if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
                return {'ok': False, 'reason': 'dependencies_malformed:%s' % row['step_id']}
            step = {'id': row['step_id'], 'title': row['title'],
                    'entry_condition': entry, 'completion_condition': completion,
                    'depends_on': deps}
            # STEP 没有 estimated_cost 字段（p3_session.py:18-21）：
            # 代价只留在 provisional/调度元数据，标准 create_plan input 永不带此字段。
            steps.append(step)
        return {'ok': True, 'reason': 'ok',
                'plan': {'goal_id': goal_id, 'run_id': run_id, 'generation': generation,
                         'candidate_version': rows[0]['candidate_version'],
                         'content_revision': identity, 'route_version': int(route['version']),
                         'steps': steps},
                'writes': False, 'dispatches': False}
