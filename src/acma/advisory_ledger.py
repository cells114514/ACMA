"""SAMG-4e 首片：不可变、版本化的**建议提交**账本（默认 off，仅显式测试/影子调用）。

边界（本片只做"advisory / ineligible for execution"）：

- 提交写入独立表 `advisory_submissions`，**不是**当前执行计划，也**不派发**；
- 每次提交在**单一权威 ledger 事务**（`BEGIN IMMEDIATE`）内重新校验：generation、goal/route 状态与
  版本、`plan_revision`/`dirty_seq`、step 版本、依赖满足、可信 checkpoint 归属（复用 `verify_receipt`）、
  以及**由程序重算**的 snapshot digest（禁止客户端自报摘要）；
- 校验不通过 ⇒ **不落任何行**（无变更拒绝）；
- 相同规范化计划 ⇒ 幂等返回既有记录；同 `plan_id` 异 payload ⇒ 冲突拒绝；
- 无关事件（消息、旁任务、日志）不使提交失效（无触发器、无缓存依赖）；
- 执行租约/围栏在控制库存放，与账本**不是同一库**，因此本片**不宣称**原子执行或跨库围栏，
  记录显式标 `eligible_for_execution=0`，真正的 switch 提交留给下一片。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone

from .ready_snapshot import yielded_active_step, digest as snapshot_digest, _scope_ids
from .ready_snapshot import snapshot as authoritative_snapshot
from .ready_snapshot import verify_receipt

SCHEMA = """
CREATE TABLE IF NOT EXISTS advisory_submissions(
  plan_id TEXT PRIMARY KEY,
  goal_id TEXT NOT NULL,
  generation TEXT NOT NULL,
  plan_revision INTEGER NOT NULL,
  dirty_seq INTEGER NOT NULL,
  route_version INTEGER NOT NULL,
  step_versions TEXT NOT NULL,
  source_snapshot_digest TEXT NOT NULL,
  advisory_reason TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'advisory_only',
  eligible_for_execution INTEGER NOT NULL DEFAULT 0,
  created TEXT NOT NULL,
  UNIQUE(goal_id, plan_revision, dirty_seq, route_version, source_snapshot_digest));
"""

PLANNABLE = ('queued', 'running', 'waiting_event', 'waiting_continue')


def _now():
    return datetime.now(timezone.utc).isoformat()


def _canonical(payload):
    return json.dumps({'goal_id': payload['goal_id'],
                       'plan_revision': int(payload['plan_revision']),
                       'dirty_seq': int(payload['dirty_seq']),
                       'route_version': int(payload['route_version']),
                       'step_versions': payload['step_versions'],
                       'source_snapshot_digest': payload['source_snapshot_digest']},
                      sort_keys=True, ensure_ascii=False)


def plan_id_for(payload):
    return 'adv-' + hashlib.sha256(_canonical(payload).encode('utf-8')).hexdigest()[:24]


def _schema_problem(payload):
    """严格 schema：类型、非空、边界。"""
    for key in ('goal_id', 'generation', 'source_snapshot_digest'):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            return 'schema_missing:%s' % key
    if not isinstance(payload.get('step_versions'), dict) or not payload['step_versions']:
        return 'schema_step_versions_empty'
    for step_id, version in payload['step_versions'].items():
        if not isinstance(step_id, str) or not isinstance(version, int):
            return 'schema_step_versions_invalid'
    for key in ('plan_revision', 'dirty_seq', 'route_version'):
        if not isinstance(payload.get(key), int):
            return 'schema_missing:%s' % key
    if len(payload['step_versions']) > 32:
        return 'schema_step_versions_over_limit'
    return None


def submit(history, payload, snapshot=None, actor='shadow', enabled=False, scope_goals=None):
    """显式提交建议。**快照来源由服务端生成**，调用方传入的 snapshot 一律忽略。

    返回 `{'result': 'saved'|'idempotent'|'rejected'|'off', 'reason'}`。
    拒绝时不写任何行。
    """
    if not enabled:
        return {'result': 'off', 'reason': 'advisory_ledger_disabled'}
    problem = _schema_problem(payload)
    if problem:
        return {'result': 'rejected', 'reason': problem}
    try:
        scope = _scope_ids(scope_goals)
    except ValueError:
        return {'result': 'rejected', 'reason': 'invalid_scope'}
    if scope is not None and payload['goal_id'] not in scope:
        return {'result': 'rejected', 'reason': 'goal_outside_scope'}
    with history.db() as db:
        db.executescript(SCHEMA)
    # 服务端可信快照：在同一信任边界内生成，不采信调用方 dict 或自报摘要。
    trusted = authoritative_snapshot(history, scope_goals=scope)
    trusted['digest'] = snapshot_digest(trusted)
    if trusted.get('stale_generation'):
        return {'result': 'rejected', 'reason': 'trusted_snapshot_stale_generation'}
    if trusted.get('partial') or trusted.get('truncated') or trusted.get('scan_truncated') \
            or trusted.get('steps_truncated'):
        return {'result': 'rejected', 'reason': 'trusted_snapshot_partial'}
    if payload.get('generation') != trusted.get('generation'):
        return {'result': 'rejected', 'reason': 'stale_generation'}
    if payload['source_snapshot_digest'] != trusted['digest']:
        return {'result': 'rejected', 'reason': 'snapshot_digest_mismatch',
                'expected': trusted['digest']}
    by_goal = {c['goal_id']: c for c in trusted.get('candidates') or []}
    candidate = by_goal.get(payload['goal_id'])
    if candidate is None:
        return {'result': 'rejected', 'reason': 'goal_not_in_trusted_snapshot'}
    if candidate.get('restore_point') not in ('proven', 'not_applicable'):
        return {'result': 'rejected', 'reason': 'restore_point_untrusted'}
    if candidate.get('plan_revision') != payload['plan_revision']:
        return {'result': 'rejected', 'reason': 'plan_revision_changed'}
    if candidate.get('dirty_seq') != payload['dirty_seq']:
        return {'result': 'rejected', 'reason': 'dirty_seq_changed'}
    if candidate.get('route_version') != payload['route_version']:
        return {'result': 'rejected', 'reason': 'route_version_changed'}
    members = {step['step_id']: step for step in candidate.get('ready_steps') or []}
    if not members:
        return {'result': 'rejected', 'reason': 'no_ready_member'}
    for step_id, version in payload['step_versions'].items():
        member = members.get(step_id)
        if member is None:
            return {'result': 'rejected', 'reason': 'step_not_in_trusted_snapshot:%s' % step_id}
        if member.get('version') != version:
            return {'result': 'rejected', 'reason': 'step_version_changed:%s' % step_id}
    expected_digest = payload['source_snapshot_digest']
    plan_id = plan_id_for(payload)
    with history.db() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
            generation = str(row[0]) if row else str(history.conversation_id)
            if payload.get('generation') != generation:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'stale_generation'}
            route = db.execute('SELECT state, version, generation FROM task_routes '
                               'WHERE task_id=?', (payload['goal_id'],)).fetchone()
            if route is None:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'route_missing'}
            if route['state'] == 'paused_by_user':
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'paused_by_user'}
            yielded = route['state'] == 'yielded'
            if yielded and str(route['generation']) != generation:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'yielded_generation_mismatch'}
            if not yielded and route['state'] not in PLANNABLE:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'route_not_plannable:%s' % route['state']}
            if int(route['version']) != int(payload['route_version']):
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'route_version_changed'}
            columns = {c[1] for c in db.execute('PRAGMA table_info(scheduler_goals)')}
            dirty = 'coalesce(dirty_seq,0)' if 'dirty_seq' in columns else '0'
            active = 'active_step_id' if 'active_step_id' in columns else 'NULL'
            goal = db.execute('SELECT plan_revision, ' + dirty + ' AS dirty_seq, run_id, '
                              + active + ' AS active_step_id '
                              'FROM scheduler_goals WHERE goal_id=?',
                              (payload['goal_id'],)).fetchone()
            if goal is None:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'goal_not_projected'}
            if int(goal['plan_revision']) != int(payload['plan_revision']):
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'plan_revision_changed'}
            if int(goal['dirty_seq']) != int(payload['dirty_seq']):
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'dirty_seq_changed'}
            steps = {s['step_id']: dict(s) for s in db.execute(
                'SELECT step_id, status, dependencies, checkpoint_ref, version, plan_revision '
                'FROM scheduler_steps WHERE goal_id=?', (payload['goal_id'],))}
            done = {sid for sid, s in steps.items()
                    if s['status'] == 'completed' and s['plan_revision'] == goal['plan_revision']}
            for step_id, version in payload['step_versions'].items():
                current = steps.get(step_id)
                if current is None:
                    db.execute('ROLLBACK')
                    return {'result': 'rejected', 'reason': 'step_missing:%s' % step_id}
                if int(current['version']) != int(version):
                    db.execute('ROLLBACK')
                    return {'result': 'rejected', 'reason': 'step_version_changed:%s' % step_id}
                if yielded:
                    ok, reason = yielded_active_step(db, payload['goal_id'], goal['run_id'],
                                                     goal['active_step_id'], [current],
                                                     goal['plan_revision'])
                    if not ok:
                        db.execute('ROLLBACK')
                        return {'result': 'rejected', 'reason': 'yielded_not_restorable:' + reason}
                deps = json.loads(current['dependencies'] or '[]') if current['dependencies'] else []
                if any(dep not in done for dep in deps):
                    db.execute('ROLLBACK')
                    return {'result': 'rejected',
                            'reason': 'dependency_unsatisfied:%s' % step_id}
                if goal['run_id']:
                    # 已有运行 ⇒ 必须有可核验的 checkpoint 归属，不允许"无 ref 就跳过"
                    if not current['checkpoint_ref']:
                        db.execute('ROLLBACK')
                        return {'result': 'rejected',
                                'reason': 'checkpoint_ref_missing:%s' % step_id}
                    checkpoint = db.execute(
                        'SELECT checkpoint_id, run_id, receipt_seq FROM scheduler_checkpoints '
                        'WHERE goal_id=? AND checkpoint_id=?',
                        (payload['goal_id'], current['checkpoint_ref'])).fetchone()
                    if yielded and (checkpoint is None
                                    or checkpoint['run_id'] != goal['run_id']):
                        db.execute('ROLLBACK')
                        return {'result': 'rejected',
                                'reason': 'yielded_checkpoint_run_mismatch:%s' % step_id}
                    ok, reason = verify_receipt(db, payload['goal_id'], goal['run_id'], current,
                                                dict(checkpoint) if checkpoint else None,
                                                goal['plan_revision'])
                    if not ok:
                        db.execute('ROLLBACK')
                        return {'result': 'rejected', 'reason': 'checkpoint_untrusted:' + reason}
            existing = db.execute('SELECT plan_id, created FROM advisory_submissions '
                                  'WHERE goal_id=? AND plan_revision=? AND dirty_seq=? AND '
                                  'route_version=? AND source_snapshot_digest=?',
                                  (payload['goal_id'], int(payload['plan_revision']),
                                   int(payload['dirty_seq']), int(payload['route_version']),
                                   expected_digest)).fetchone()
            if existing:
                db.execute('COMMIT')
                return {'result': 'idempotent', 'plan_id': existing['plan_id'],
                        'created': existing['created'], 'status': 'advisory_only',
                        'eligible_for_execution': False}
            clash = db.execute('SELECT plan_id FROM advisory_submissions WHERE plan_id=?',
                               (plan_id,)).fetchone()
            if clash:
                db.execute('ROLLBACK')
                return {'result': 'rejected', 'reason': 'plan_id_conflict'}
            db.execute('INSERT INTO advisory_submissions(plan_id,goal_id,generation,plan_revision,'
                       'dirty_seq,route_version,step_versions,source_snapshot_digest,'
                       'advisory_reason,actor,status,eligible_for_execution,created) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (plan_id, payload['goal_id'], generation, int(payload['plan_revision']),
                        int(payload['dirty_seq']), int(payload['route_version']),
                        json.dumps(payload['step_versions'], sort_keys=True),
                        expected_digest, str(payload.get('advisory_reason') or '')[:200],
                        str(actor)[:60], 'advisory_only', 0, _now()))
            db.execute('COMMIT')
            return {'result': 'saved', 'plan_id': plan_id, 'status': 'advisory_only',
                    'eligible_for_execution': False}
        except Exception:
            db.execute('ROLLBACK')
            raise


def entries(history):
    with history.db() as db:
        db.executescript(SCHEMA)
        return [dict(r) for r in db.execute(
            'SELECT * FROM advisory_submissions ORDER BY created, plan_id')]
