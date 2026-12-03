"""SAMG-4c 第一片：只读、有界、可复现的全局 ready 步骤证据快照 + 纯确定性排序预览。

可证正确性边界（本片**只读**：不写库、不派发、不抢 GUI/模型租约、不自动切换）：

1. **依赖 fail closed**：`dependencies` 必须是字符串列表 JSON；损坏或类型不符 ⇒ 该步骤**不 ready**
   （记 `bad_dependencies`），绝不退化成"无依赖"。
2. **旧修订不满足新依赖**：只有 `status='completed'` **且** `plan_revision == 目标当前 plan_revision`
   的上游步骤才算已满足；未完成/旧修订/不存在分别记 `unmet_dependency` / `stale_dependency`
   / `missing_dependency`。
3. **不展示孤儿**：`INNER JOIN tasks`，没有权威任务行的投影不进候选。
4. **代际在同一读事务内核对**：`settings.conversation_id` 与 `task_routes.generation` 都从**本次**
   事务读出；与调用方给的 `generation` 不一致 ⇒ `stale_generation=True` 且 `candidates=[]`。
5. **恢复点复用 StepStore 契约语义**：`task_runs` 判定 run 归属/状态。从未运行 ⇒ `not_applicable`；
   曾运行但无可信 run / 无回执 / 当前 ready 步骤无 `checkpoint_ref` ⇒ `missing`；run 不符 ⇒ `stale`；
   同 run + 回执 + 步骤已绑定 ⇒ `proven`。**只有 `proven`（或从未运行）进入可排序候选**。
6. **扫描有界**：目标分页 `max_goals`（`scan_truncated` + `next_goal_after`），每目标 steps 读取上限
   （`steps_truncated`），输出再受 `limit`/`max_steps`/文本长度限制（`truncated`）。
7. **诊断与可排序 ready 分离**：`diagnostics[]` 只解释排除原因与恢复点不可信原因。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

MAX_CANDIDATES = 20
MAX_STEPS_PER_GOAL = 12
MAX_TEXT = 200
MAX_GOALS_SCANNED = 200
MAX_STEPS_READ = 64

ROUTE_STATES = ('queued', 'running', 'waiting_event', 'waiting_continue')
EXCLUDED_ROUTE_STATES = ('paused_by_user', 'cancelled', 'verified', 'answered', 'error',
                         'needs_review')


def _text(value, limit=MAX_TEXT):
    return (value or '')[:limit]


def parse_dependencies(raw):
    """返回 (deps, problem)；problem 非空 ⇒ fail closed。"""
    if raw in (None, ''):
        return [], None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return [], 'bad_json'
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return [], 'bad_type'
    return value, None


CHECKPOINT_WRITE_KIND = 'checkpoint_write'

CHECKPOINT_WRITE_KIND = 'checkpoint_write'
RESUMABLE_RUN_STATES = ('running', 'reporting', 'yielded')


def _trusted_run(db, goal_id, run_id):
    """run 归属/状态核对。`yielded` 是合法让出，可由可信 Checkpoint 恢复，必须允许。"""
    if not run_id:
        return {'known': False, 'reason': 'no_run'}
    try:
        row = db.execute('SELECT task_id, state FROM task_runs WHERE id=?', (run_id,)).fetchone()
    except Exception:
        return {'known': False, 'reason': 'run_table_missing'}
    if not row:
        return {'known': False, 'reason': 'run_not_found'}
    if row['task_id'] != goal_id:
        return {'known': False, 'reason': 'run_belongs_to_other_task'}
    if row['state'] not in RESUMABLE_RUN_STATES:
        return {'known': False, 'reason': 'run_not_resumable'}
    return {'known': True, 'state': row['state']}


def deadline_key(value):
    """deadline 按**解析后的时刻**排序（UTC），缺失/非法排最后。"""
    if not value:
        return datetime.max.replace(tzinfo=timezone.utc)
    text = str(value).strip().replace('Z', '+00:00')
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return datetime.max.replace(tzinfo=timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def verify_receipt(db, goal_id, run_id, step, checkpoint, revision):
    """核验步骤的恢复点：`receipt_seq` 必须是**本目标**真实 `checkpoint_write` 事件，
    且其载荷的 step/checkpoint/run/revision 与当前目标、当前步骤一致。

    纯读、复用同一连接（不开新快照）。返回 `(ok, reason)`。
    """
    if checkpoint is None or checkpoint.get('receipt_seq') is None:
        return False, 'no_receipt_seq'
    row = db.execute('SELECT seq, task_id, kind, data FROM events WHERE seq=?',
                     (int(checkpoint['receipt_seq']),)).fetchone()
    if row is None:
        return False, 'receipt_row_missing'
    if row['task_id'] != goal_id:
        return False, 'receipt_other_task'
    if row['kind'] != CHECKPOINT_WRITE_KIND:
        return False, 'receipt_wrong_kind'
    try:
        payload = json.loads(row['data'] or '{}')
    except ValueError:
        return False, 'receipt_bad_payload'
    if payload.get('step_id') != step['step_id']:
        return False, 'receipt_other_step'
    if payload.get('checkpoint_id') != checkpoint.get('checkpoint_id'):
        return False, 'receipt_other_checkpoint'
    if payload.get('run_id') != run_id:
        return False, 'receipt_other_run'
    if int(payload.get('plan_revision') or -1) != int(revision):
        return False, 'receipt_wrong_revision'
    return True, 'verified'


def _sort_key(candidate):
    """确定性排序：声明优先级 → deadline 时刻 → suggested_priority **ASC**（NULL 末位）
    → created → goal_id。与 orchestration `_candidates` 的 `coalesce(suggested_priority,999) ASC`
    同一语义，**不反转权重**。"""
    priority = 0 if (candidate['declared_priority'] or '').strip() else 1
    suggested = candidate['suggested_priority']
    if not isinstance(suggested, (int, float)):
        suggested = 999
    deadline = deadline_key(candidate['deadline'])
    return (priority, deadline, suggested, candidate['created'] or '', candidate['goal_id'])


def yielded_active_step(db, goal_id, run_id, active_step_id, steps, revision):
    """yielded 路由的**窄**可恢复判断：仅当真实 yielded run + active_step 为 running。

    归属/状态一律在同一连接用 `_trusted_run` 重验，没有"调用方声明"的绕过参数。
    """
    if not active_step_id:
        return False, 'yielded_without_active_step'
    if _trusted_run(db, goal_id, run_id).get('state') != 'yielded':
        return False, 'yielded_run_unverified'
    target = next((s for s in steps if s['step_id'] == active_step_id), None)
    if target is None:
        return False, 'yielded_active_step_missing'
    if target['status'] != 'running':
        return False, 'yielded_active_step_not_running'
    if target['plan_revision'] != revision:
        return False, 'stale_step'
    return True, None


def _scope_ids(scope_goals):
    """显式验收批的目标范围：None = 全局（默认）；否则必须是 1..2 个非空目标 ID。

    空列表、非字符串、超过两个一律 fail-closed；不允许"范围写错就悄悄变成全局"。
    """
    if scope_goals is None:
        return None
    if isinstance(scope_goals, str) or not isinstance(scope_goals, (list, tuple, set)):
        raise ValueError('invalid ready snapshot scope')
    values = list(scope_goals)
    if not 1 <= len(values) <= 2:
        raise ValueError('invalid ready snapshot scope')
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError('invalid ready snapshot scope')
    return sorted({value.strip() for value in values})


def snapshot(history, limit=MAX_CANDIDATES, generation=None, max_steps=MAX_STEPS_PER_GOAL,
             max_goals=MAX_GOALS_SCANNED, goal_after='', include_provisional=False,
             scope_goals=None):
    scope = _scope_ids(scope_goals)
    candidates, diagnostics, targets = [], [], []
    provisional = []
    scanned = 0
    scan_truncated = steps_truncated = truncated = False
    stale_generation = False
    with history.db() as db:
        db.execute('BEGIN')                      # 普通读事务，不加 IMMEDIATE，不挡写入
        try:
            row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
            current = str(row[0]) if row else str(history.conversation_id)
            if generation is not None and str(generation) != current:
                stale_generation = True
            columns = {c[1] for c in db.execute('PRAGMA table_info(scheduler_goals)')}
            dirty = 'coalesce(g.dirty_seq,0)' if 'dirty_seq' in columns else '0'
            active = 'g.active_step_id' if 'active_step_id' in columns else 'NULL'
            # 范围过滤发生在 ORDER/LIMIT **之前**：显式验收批不会因全局分页/截断读不到本批目标。
            scope_sql = ''
            params = [current, goal_after or '']
            if scope:
                scope_sql = ' AND g.goal_id IN (%s)' % ','.join('?' * len(scope))
                params = params + scope
            rows = [dict(r) for r in db.execute(
                'SELECT g.goal_id, g.plan_revision, g.run_id, ' + dirty + ' AS dirty_seq, '
                + active + ' AS active_step_id, r.state AS route_state, '
                'r.version AS route_version, t.goal AS goal_text, t.created AS created, '
                't.declared_priority, t.suggested_priority, t.deadline '
                'FROM scheduler_goals g JOIN task_routes r ON r.task_id = g.goal_id '
                'JOIN tasks t ON t.id = g.goal_id '
                "WHERE coalesce(r.generation,'')=? AND g.goal_id > ?" + scope_sql
                + ' ORDER BY g.goal_id LIMIT ?',
                tuple(params + [int(max_goals) + 1]))]
            scan_truncated = len(rows) > int(max_goals)
            rows = rows[:int(max_goals)]
            scanned = len(rows)
            from .adoption import unverified_goals
            blocked_goals = unverified_goals(db, current)
            unknown_blocked = '__unknown__' in blocked_goals
            for row in (rows if not stale_generation else []):
                if unknown_blocked or row['goal_id'] in blocked_goals:
                    diagnostics.append({'goal_id': row['goal_id'],
                                        'reason': 'adoption_unverified'})
                    continue
                state = row['route_state']
                if state in EXCLUDED_ROUTE_STATES:
                    diagnostics.append({'goal_id': row['goal_id'], 'reason': 'route_state',
                                        'detail': state})
                    continue
                yielded_route = state == 'yielded'
                if state not in ROUTE_STATES and not yielded_route:
                    diagnostics.append({'goal_id': row['goal_id'], 'reason': 'unknown_state'})
                    continue
                steps = [dict(s) for s in db.execute(
                    'SELECT step_id, status, dependencies, checkpoint_ref, estimated_cost, '
                    'version, plan_revision FROM scheduler_steps WHERE goal_id=? '
                    'ORDER BY step_id LIMIT ?', (row['goal_id'], int(MAX_STEPS_READ)))]
                if len(steps) >= int(MAX_STEPS_READ):
                    steps_truncated = True
                revision = row['plan_revision']
                completed, bad = {}, False
                for step in steps:
                    deps, problem = parse_dependencies(step['dependencies'])
                    if problem:
                        diagnostics.append({'goal_id': row['goal_id'], 'reason': problem,
                                            'step_id': step['step_id']})
                        bad = bad or step['status'] == 'pending'
                        continue
                    if step['status'] == 'completed' and step['plan_revision'] == revision:
                        completed[step['step_id']] = True
                ready = []
                yielded_ok, yielded_why = (False, 'not_yielded')
                if yielded_route:
                    yielded_ok, yielded_why = yielded_active_step(
                        db, row['goal_id'], row['run_id'], row['active_step_id'],
                        steps, revision)
                    if not yielded_ok:
                        diagnostics.append({'goal_id': row['goal_id'],
                                            'reason': yielded_why,
                                            'detail': state})
                for step in steps:
                    if yielded_route:
                        if not yielded_ok or step['step_id'] != row['active_step_id']:
                            continue
                    elif step['status'] != 'pending':
                        continue
                    deps, problem = parse_dependencies(step['dependencies'])
                    if problem:
                        continue
                    if step['plan_revision'] != revision:
                        diagnostics.append({'goal_id': row['goal_id'], 'reason': 'stale_step',
                                            'step_id': step['step_id']})
                        continue
                    unmet = [dep for dep in deps if dep not in completed]
                    if unmet:
                        detail = []
                        for dep in unmet:
                            match = next((s for s in steps if s['step_id'] == dep), None)
                            if match is None:
                                detail.append(dep + ':missing_dependency')
                            elif match['status'] == 'completed':
                                detail.append(dep + ':stale_dependency')
                            else:
                                detail.append(dep + ':unmet_dependency')
                        diagnostics.append({'goal_id': row['goal_id'],
                                            'reason': 'dependencies_unsatisfied',
                                            'step_id': step['step_id'],
                                            'detail': ','.join(detail)[:200]})
                        continue
                    ready.append({'step_id': _text(step['step_id'], 80),
                                  'dependencies': [_text(d, 80) for d in deps][:8],
                                  'estimated_cost': step['estimated_cost'],
                                  'version': step['version'],
                                  'plan_revision': step['plan_revision'],
                                  'checkpoint_ref': step['checkpoint_ref']})
                if bad or not ready:
                    diagnostics.append({'goal_id': row['goal_id'],
                                        'reason': 'bad_dependencies' if bad else 'no_ready_step'})
                    continue
                run = _trusted_run(db, row['goal_id'], row['run_id'])
                checkpoints = {}
                for ck in db.execute(
                        'SELECT checkpoint_id, run_id, receipt_seq FROM scheduler_checkpoints '
                        'WHERE goal_id=?', (row['goal_id'],)):
                    checkpoints[ck['checkpoint_id']] = dict(ck)
                trusted = {ck_id: ck for ck_id, ck in checkpoints.items()
                           if ck['run_id'] == row['run_id'] and ck['receipt_seq'] is not None}
                classifications = []
                for step in ready:
                    ck_id = step.get('checkpoint_ref')
                    ck = checkpoints.get(ck_id) if ck_id else None
                    if not row['run_id']:
                        cls = 'first_entry'            # 真正首次进入：尚无运行
                    elif run['known'] and ck_id in trusted and step['plan_revision'] == revision:
                        ok, reason = verify_receipt(db, row['goal_id'], row['run_id'], step,
                                                    ck, revision)
                        cls = 'needs_resume' if ok else 'unverifiable'
                        if not ok:
                            diagnostics.append({'goal_id': row['goal_id'],
                                                'reason': 'receipt_' + reason,
                                                'step_id': step['step_id']})
                    else:
                        cls = 'unverifiable'
                    step['restore'] = cls
                    classifications.append(cls)
                step_ok = all(c in ('first_entry', 'needs_resume') for c in classifications)
                if not step_ok:
                    diagnostics.append({'goal_id': row['goal_id'],
                                        'reason': 'restore_unverifiable',
                                        'detail': ','.join(sorted(set(classifications)))})
                checkpoint = None
                if row['run_id']:
                    checkpoint = db.execute(
                        'SELECT checkpoint_id, run_id, receipt_seq FROM scheduler_checkpoints '
                        'WHERE goal_id=? ORDER BY bound_at DESC LIMIT 1',
                        (row['goal_id'],)).fetchone()
                if not row['run_id']:
                    restore = 'not_applicable'
                elif not step_ok and not trusted and checkpoints:
                    restore = 'stale'                 # 有回执但 run 归属不符
                elif not step_ok and not trusted:
                    restore = 'missing'               # 曾运行但完全没有可信回执
                elif not step_ok:
                    restore = 'unverifiable'
                elif not run['known']:
                    restore = 'missing'
                else:
                    restore = 'proven'             # 全部 ready 步骤都是 trusted 恢复或首次进入
                if restore not in ('proven', 'not_applicable'):
                    diagnostics.append({'goal_id': row['goal_id'], 'reason': 'restore_' + restore,
                                        'detail': run.get('reason') or ''})
                if len(ready) > int(max_steps):
                    ready = ready[:int(max_steps)]
                    truncated = True
                targets.append({'goal_id': row['goal_id'], 'goal_text': _text(row['goal_text']),
                                'route_state': state, 'route_version': row['route_version'],
                                'plan_revision': revision, 'dirty_seq': row['dirty_seq'],
                                'active_step_id': row['active_step_id'],
                                'ready_steps': ready, 'ready_count': len(ready),
                                'completed_steps': sorted(completed)[:int(max_steps) * 2],
                                'declared_priority': _text(row['declared_priority'], 40),
                                'suggested_priority': row['suggested_priority'],
                                'deadline': row['deadline'], 'created': row['created'],
                                'restore_point': restore,
                                'checkpoint_id': checkpoint['checkpoint_id'] if checkpoint else None,
                                'run_id': row['run_id']})
            if include_provisional:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                    "AND name='candidate_ready_steps'").fetchone()
                if exists:
                    from .candidate_planner import content_of
                    rows = [dict(r) for r in db.execute(
                        'SELECT goal_id, job_id, candidate_version, content_revision, '
                        'route_version, generation, step_id, title, dependencies '
                        'FROM candidate_ready_steps ORDER BY goal_id, candidate_version DESC, '
                        'step_id LIMIT ?', (int(max_goals) * int(max_steps),))]
                    # 每个 job 是独立接纳池；不以跨 job 的 max(version) 认"最新"
                    grouped = {}
                    for row in rows:
                        grouped.setdefault((row['goal_id'], row['job_id']), []).append(row)
                    for (goal_id, job_id), steps in grouped.items():
                        route = db.execute('SELECT state, version, generation FROM task_routes '
                                           'WHERE task_id=?', (goal_id,)).fetchone()
                        if route is None or str(route['generation']) != current:
                            continue          # 异代不展示
                        if route['state'] != 'queued':
                            continue          # 只展示真实未运行
                        task = db.execute('SELECT goal FROM tasks WHERE id=?',
                                          (goal_id,)).fetchone()
                        if task is None:
                            continue
                        job_ctx = db.execute('SELECT ctx FROM candidate_jobs WHERE job_id=?',
                                             (job_id,)).fetchone()
                        try:
                            frozen = json.loads((job_ctx or {})['ctx'] or '{}').get('frozen') or {}
                        except (ValueError, TypeError, KeyError):
                            frozen = {}
                        identity = content_of(
                            db, current, goal_id, task['goal'] or '',
                            int(frozen.get('supplement_budget') or 800),
                            int(frozen.get('supplement_chars') or 300))['identity']
                        if steps[0]['content_revision'] != identity:
                            continue          # 修订已变 ⇒ 旧池不展示
                        if int(steps[0]['route_version']) != int(route['version']):
                            continue          # 路由版本已变
                        active = db.execute('SELECT COUNT(*) FROM scheduler_steps '
                                            'WHERE goal_id=? AND status IN '
                                            "('pending','running')", (goal_id,)).fetchone()
                        if active and int(active[0]) > 0:
                            continue          # 已有权威计划 ⇒ provisional 让位
                        present = {s['step_id'] for s in steps}
                        ready_ids = []
                        for step in steps:
                            try:
                                deps = json.loads(step['dependencies'] or '[]')
                            except ValueError:
                                deps = None
                            if not isinstance(deps, list) or any(not isinstance(d, str)
                                                                 for d in deps):
                                continue      # 畸形/未知 ⇒ 保守 blocked，且不猜
                            if deps == []:
                                ready_ids.append(step['step_id'])   # 新目标无完成证据：仅空依赖首步
                            elif any(dep not in present for dep in deps):
                                diagnostics.append({'goal_id': goal_id, 'step_id': step['step_id'],
                                                    'reason': 'provisional_dependency_unknown'})
                            elif all(dep in present for dep in deps):
                                diagnostics.append({'goal_id': goal_id, 'step_id': step['step_id'],
                                                    'reason': 'provisional_dependency_blocked'})
                        provisional.append({
                            'goal_id': goal_id, 'job_id': steps[0]['job_id'],
                            'candidate_version': steps[0]['candidate_version'],
                            'route_version': steps[0]['route_version'],
                            'content_identity': steps[0]['content_revision'],
                            'steps': [{'step_id': s['step_id'], 'title': _text(s['title'], 120),
                                       'ready': s['step_id'] in ready_ids} for s in steps],
                            'ready_steps': ready_ids,
                            'source': 'provisional',
                            'authoritative': False,
                            'eligible_for_execution': False,
                            'restore_point': 'unknown'})
            db.execute('COMMIT')
        except Exception:
            db.execute('ROLLBACK')
            raise
    limits = {'candidates': limit, 'steps_per_goal': max_steps, 'text': MAX_TEXT,
              'goals_scanned': max_goals}
    if stale_generation:
        return {'generation': current, 'stale_generation': True, 'candidates': [],
                'diagnostics': diagnostics, 'count': 0, 'scanned_goals': scanned,
                'truncated': False, 'scan_truncated': scan_truncated,
                'steps_truncated': steps_truncated, 'limits': limits, 'next_goal_after': None}
    sortable = [c for c in targets if c['restore_point'] in ('proven', 'not_applicable')]
    sortable.sort(key=_sort_key)
    if len(sortable) > int(limit):
        sortable = sortable[:int(limit)]
        truncated = True
    result = {'generation': current, 'stale_generation': False, 'candidates': sortable,
            'diagnostics': diagnostics, 'count': len(sortable),
            'excluded': len(targets) - len(sortable), 'truncated': truncated,
            'scan_truncated': scan_truncated, 'steps_truncated': steps_truncated,
            'scanned_goals': scanned, 'limits': limits,
            'next_goal_after': targets[-1]['goal_id'] if targets else None}
    if scope:
        result['scope_goals'] = scope
    if include_provisional:
        result['provisional'] = provisional
    return result


def digest(result):
    """快照内容摘要（纯函数）：同快照同摘要，用于审计与差分。"""
    import hashlib
    payload = json.dumps({'generation': result.get('generation'),
                          'candidates': result.get('candidates') or [],
                          'truncated': result.get('truncated'),
                          'scan_truncated': result.get('scan_truncated'),
                          'stale_generation': result.get('stale_generation'),
                          **({'scope_goals': result['scope_goals']}
                             if result.get('scope_goals') else {})},
                         ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]


def preview(history, **kwargs):
    """只读预览：一次快照 + 摘要 + 与上一版差异（不保存执行顺序、不派发）。"""
    result = snapshot(history, **kwargs)
    return {'digest': digest(result), 'candidates': result['candidates'],
            'diagnostics': result['diagnostics'], 'truncated': result['truncated'],
            'scan_truncated': result['scan_truncated'],
            'stale_generation': result['stale_generation'],
            'limits': result['limits'], 'next_goal_after': result['next_goal_after']}


def diff(before, after, key='goal_id'):
    """纯差分：只报顺序与集合变化，供人工审计。"""
    old = [c[key] for c in before.get('candidates') or []]
    new = [c[key] for c in after.get('candidates') or []]
    return {'added': [g for g in new if g not in old],
            'removed': [g for g in old if g not in new],
            'order_changed': [g for g in new if g in old and old.index(g) != new.index(g)],
            'digest_before': before.get('digest') if 'digest' in before else digest(before),
            'digest_after': after.get('digest') if 'digest' in after else digest(after)}
