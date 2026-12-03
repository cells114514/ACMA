"""跨阶段桥（最小）：把 4b **已成功产出的候选**转成"可排序步骤池"。

职责边界（关键）：
- 输入是 4b 的真实产物：`candidate_jobs`（`state='done'`、`kind='plan'`、带 `claim_epoch`/`ctx`）
  与其 `candidate_plans.steps`；**不依赖 4c**，因此没有循环依赖；
- 输出是**独立的可排序步骤池** `candidate_ready_steps`，**不是**主执行 PlanState 的权威状态；
  本模块**不写 `scheduler_steps`**、不伪造恢复点、不覆盖主 Agent 输出；
- 默认 **off**（`enabled=False` 时零写入）；
- 事务内重验：代际（`settings.conversation_id`）、路由状态可接受、目标当前正文修订与候选冻结时一致、
  候选作业版本匹配；
- 拒绝：目标已有活跃计划（`scheduler_goals.active_step_id` 非空或存在 pending/running 步骤）⇒
  `plan_active_conflict`；用户修订变化 ⇒ `content_revision_changed`；路由不可接受 ⇒ `route_state:*`；
- 幂等：同一 `(goal_id, job_id, candidate_version)` 重复接纳返回 `idempotent`，不重复写。
"""
from __future__ import annotations

import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidate_ready_steps(
  goal_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  candidate_version INTEGER NOT NULL,
  content_revision TEXT NOT NULL,
  route_version INTEGER NOT NULL,
  generation TEXT NOT NULL,
  step_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  dependencies TEXT NOT NULL DEFAULT '[]',
  created TEXT NOT NULL,
  PRIMARY KEY(goal_id, job_id, candidate_version, step_id));
"""

ACCEPTABLE_ROUTES = ('queued', 'running', 'waiting_event', 'waiting_continue')


def _columns(db, table):
    return {row[1] for row in db.execute('PRAGMA table_info(%s)' % table)}


def accept(history, job_id, enabled=False):
    """把候选落成可排序步骤；返回 `{'result': 'off'|'saved'|'idempotent'|'rejected', 'reason'}`。"""
    if not enabled:
        return {'result': 'off', 'reason': 'candidate_bridge_disabled'}
    with history.db() as db:
        db.executescript(SCHEMA)
    from .candidate_planner import content_of
    with history.db() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            job = db.execute('SELECT goal_id, kind, state, worker_id, ctx FROM candidate_jobs '
                             'WHERE job_id=?', (job_id,)).fetchone()
            if job is None:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'job_missing'}
            if job['state'] != 'done' or job['kind'] != 'plan':
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'job_not_done:%s/%s'
                        % (job['kind'], job['state'])}
            plan = db.execute('SELECT payload, version, plan_revision, dirty_seq, verdict '
                              'FROM candidate_plans WHERE job_id=?', (job_id,)).fetchone()
            if plan is None:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'plan_missing'}
            steps = (json.loads(plan['payload'] or '{}') or {}).get('steps') or []
            if not steps:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'plan_empty'}
            row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
            generation = str(row[0]) if row else str(history.conversation_id)
            route = db.execute('SELECT state, version, generation FROM task_routes '
                               'WHERE task_id=?', (job['goal_id'],)).fetchone()
            if route is None:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'route_missing'}
            if str(route['generation']) != generation:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'other_generation'}
            if route['state'] not in ACCEPTABLE_ROUTES:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'route_state:%s' % route['state']}
            task = db.execute('SELECT goal FROM tasks WHERE id=?', (job['goal_id'],)).fetchone()
            if task is None:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'goal_missing'}
            # 基准 = 该 job enqueue 时冻结的 ctx（内容 identity + 代际 + 路由版本）
            try:
                frozen = json.loads(job['ctx'] or '{}').get('frozen') or {}
            except ValueError:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'ctx_malformed'}
            bench_identity = frozen.get('goal_fingerprint')
            bench_generation = frozen.get('route_generation')
            bench_route_version = frozen.get('route_version')
            if not isinstance(bench_identity, str) or not bench_identity:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'ctx_identity_unproven'}
            if bench_generation is None or str(bench_generation) != generation:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'ctx_other_generation'}
            # 内容身份：与 enqueue 同一个权威函数（planner._content），不做二次实现
            current_identity = content_of(
                db, generation, job['goal_id'], task['goal'] or '',
                int(frozen.get('supplement_budget') or 800),
                int(frozen.get('supplement_chars') or 300))['identity']
            if current_identity != bench_identity:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'content_revision_changed'}
            # 路由版本单独对照（lifecycle 变化 ⇒ 该作业不再代表当前路由）
            if bench_route_version is not None and int(bench_route_version) != int(route['version']):
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'route_version_changed'}
            goals_columns = _columns(db, 'scheduler_goals')
            active = db.execute('SELECT ' + ('active_step_id' if 'active_step_id' in goals_columns
                                             else 'NULL') + ' AS a FROM scheduler_goals '
                                'WHERE goal_id=?', (job['goal_id'],)).fetchone()
            if active is not None and active['a']:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'plan_active_conflict'}
            live = db.execute("SELECT COUNT(*) FROM scheduler_steps WHERE goal_id=? "
                              "AND status IN ('pending','running')",
                              (job['goal_id'],)).fetchone()
            if live and int(live[0]) > 0:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'plan_active_conflict'}
            candidate_version = int(plan['version'])
            revision = current_identity
            existing = db.execute('SELECT COUNT(*) FROM candidate_ready_steps WHERE goal_id=? '
                                  'AND job_id=? AND candidate_version=?',
                                  (job['goal_id'], job_id, candidate_version)).fetchone()
            if existing and int(existing[0]) > 0:
                db.execute('COMMIT')
                return {'result': 'idempotent', 'goal_id': job['goal_id'],
                        'candidate_version': candidate_version}
            stamp = 'bridge'
            for index, step in enumerate(steps):
                step_id = str(step.get('id') or step.get('step_id') or 'c%d' % index)
                db.execute('INSERT INTO candidate_ready_steps(goal_id, job_id, candidate_version,'
                           'content_revision, route_version, generation, step_id, title, '
                           'dependencies, created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (job['goal_id'], job_id, candidate_version, revision,
                            int(route['version']), generation, step_id,
                            str(step.get('title') or '')[:200],
                            json.dumps([d for d in (step.get('depends_on')
                                                    or step.get('dependencies') or [])
                                        if isinstance(d, str)]),
                            stamp))
            db.execute('COMMIT')
            return {'result': 'saved', 'goal_id': job['goal_id'],
                    'candidate_version': candidate_version, 'steps': len(steps)}
        except Exception:
            db.execute('ROLLBACK')
            raise


def sortable(history, goal_id=None):
    """可排序步骤池（只读）。注意：这不是主执行 PlanState 的权威状态。"""
    with history.db() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='candidate_ready_steps'").fetchone()
        if not exists:
            return []
        sql = ('SELECT goal_id, job_id, candidate_version, content_revision, route_version, '
               'generation, step_id, title, dependencies FROM candidate_ready_steps')
        if goal_id:
            return [dict(r) for r in db.execute(sql + ' WHERE goal_id=? ORDER BY step_id',
                                                (goal_id,))]
        return [dict(r) for r in db.execute(sql + ' ORDER BY goal_id, step_id')]
