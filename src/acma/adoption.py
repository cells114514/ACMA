"""跨阶段采纳的**受控私有接线**（默认 off，无公开工具、不自动启用、不派发）。

本层只做"准入门 + staged 输出"，**不做**跨库写入：

- 输入必须显式给出 `job_id`（候选作业）、`run_id`（真实 claimed run）、`token`（租约 token）
  与正规 `conditions`（每步 entry/completion），**不从后台候选自动挑选**；
- 依次复用 `claim_binding`（真实 active_run + `event_inbox` 认领证明 + 版本精确一致）与
  `build_plan_input`（正规 schema，**不含** `estimated_cost`）；
- 资格判定还要求"目标首次、且无既有权威计划"（由前述两者覆盖），并复核租约 token 仍然有效；
- **提交事务无法跨库一致**（模型租约与计划投影在会话库，控制库另有屏障/动作），因此本层
  不写 `scheduler_steps`、不调用 `create_plan`，只返回 `staged` 计划 + 拒绝原因；
  真正写入必须由调用方在同一权威路径内完成，且失败不得留下半计划。
"""
from __future__ import annotations


def adopt(console, job_id, run_id, token, conditions, enabled=False):
    """返回 `{'outcome': 'off'|'rejected'|'staged', 'reason', 'plan'}`；不写库、不派发。"""
    if not enabled:
        return {'outcome': 'off', 'reason': 'adoption_disabled', 'writes': False}
    history = console.history
    goal_id = None
    with history.db() as db:
        row = db.execute('SELECT goal_id FROM candidate_ready_steps WHERE job_id=? LIMIT 1',
                         (job_id,)).fetchone()
        goal_id = row['goal_id'] if row else None
    if not goal_id:
        return {'outcome': 'rejected', 'reason': 'candidate_missing', 'writes': False}
    from .adopt_binding import claim_binding
    binding = claim_binding(history, goal_id, job_id, run_id)
    if not binding.get('ok'):
        return {'outcome': 'rejected', 'reason': binding.get('reason'),
                'observed': binding.get('observed'), 'writes': False}
    lease = getattr(console, 'model_loop', None)
    if lease is None or not lease.check(token):
        return {'outcome': 'rejected', 'reason': 'lease_token_invalid', 'writes': False}
    from .advisory_adopt import build_plan_input
    built = build_plan_input(history, goal_id, job_id, run_id, conditions)
    if not built.get('ok'):
        return {'outcome': 'rejected', 'reason': built.get('reason'), 'writes': False}
    for step in built['plan']['steps']:
        if 'estimated_cost' in step:
            return {'outcome': 'rejected', 'reason': 'schema_field_not_allowed', 'writes': False}
    return {'outcome': 'staged', 'reason': 'awaiting_authoritative_write',
            'goal_id': goal_id, 'plan': built['plan'], 'binding': binding.get('binding'),
            'writes': False, 'dispatches': False,
            'note': '跨库无法原子提交：本层只 staged，写入由权威路径完成'}


INTENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS adoption_intents(
  run_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  candidate_version INTEGER NOT NULL,
  conditions_digest TEXT NOT NULL,
  state TEXT NOT NULL,
  call_id TEXT NOT NULL,
  result TEXT,
  created TEXT NOT NULL,
  updated TEXT NOT NULL,
  goal_id TEXT,
  generation TEXT,
  proof_version INTEGER,
  canonical_args TEXT,
  PRIMARY KEY(run_id, job_id, candidate_version));
"""

BLOCKING_STATES = ('intent', 'projection_failed')
PROOF_VERSION = 2          # 当前持久证明格式；旧行(NULL/更小)一律不视为已验证


PLAN_GOAL_LIMIT = 2000


def bounded_plan_goal(text):
    """把权威任务正文映射成 `create_plan.goal`（≤2000）。

    - 正文本身合法且 ≤2000：**原样返回**（短正文/历史 canonical_args 完全兼容）；
    - 超长：保留尽量多的前缀并追加**显式**标记（字符数 + sha256 前 12 位 + 说明全文仍权威），
      不做静默截断；被裁掉的内容仍是用户要求，由 `tasks.goal` 与运行上下文逐字承担；
    - 来源缺失/非字符串/空白：`ValueError('goal_source_invalid')`，fail-closed 不提交。
    """
    import hashlib
    if not isinstance(text, str) or not text.strip():
        raise ValueError('goal_source_invalid')
    if len(text) <= PLAN_GOAL_LIMIT:
        return text
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]
    marker = ' …[plan_goal_truncated chars=%d sha256=%s; full task text remains authoritative]' % (
        len(text), digest)
    keep = PLAN_GOAL_LIMIT - len(marker)
    if keep <= 0:
        raise ValueError('goal_source_invalid')
    return text[:keep] + marker

def _ensure_intent_columns(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(adoption_intents)')}
    for name, kind in (('goal_id', 'TEXT'), ('generation', 'TEXT'),
                       ('plan_json', 'TEXT'), ('expected_revision', 'INTEGER'),
                       ('proof_version', 'INTEGER'), ('canonical_args', 'TEXT')):
        if name not in columns:
            db.execute('ALTER TABLE adoption_intents ADD COLUMN %s %s' % (name, kind))


def unverified_goals(db, generation=None):
    """读侧隔离：返回**未确认**（在途 / 投影失败 / 失败 / 旧代未验证）的 goal 集合。

    失败关闭策略：
    - 表不存在 ⇒ 空集（普通计划从未用过采纳，可正常工作）；
    - 有行但 `goal_id` 为空（迁移前旧行）⇒ 用 `run_id → task_runs.task_id` 反查归属；
      反查不到 ⇒ 记入 `unknown`，由调用方把当前候选视为不可用（不会误放行）；
    - 若给出 `generation`，只计入同代（`generation IS NULL` 视作未知 ⇒ 计入）；
    - `state` 为 `intent` / `projection_failed` / `failed` 一律视为未确认；
      `committed` 在缺少 generation 绑定时也视为未验证（旧提交不当作通过）。
    """
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='adoption_intents'").fetchone()
    if not exists:
        return set()
    columns = {row[1] for row in db.execute('PRAGMA table_info(adoption_intents)')}
    has_goal = 'goal_id' in columns
    has_gen = 'generation' in columns
    has_proof = 'proof_version' in columns
    select = 'SELECT run_id, state%s%s%s FROM adoption_intents' % (
        ', goal_id' if has_goal else ', NULL', ', generation' if has_gen else ', NULL',
        ', proof_version' if has_proof else ', NULL')
    blocked = set()
    for row in db.execute(select):
        run_id, state, goal_id, row_gen = row[0], row[1], row[2], row[3]
        if generation is not None and row_gen is not None and str(row_gen) != str(generation):
            continue                      # 别的代际：不拦当前代
        raw_proof = row[4] if len(row) > 4 else None
        proof = raw_proof if type(raw_proof) is int else None
        if (state == 'committed' and row_gen is not None
                and proof is not None and proof == PROOF_VERSION):
            continue                      # 同代 + 当前证明格式：放行
        # committed 但缺 proof/旧 proof 一律视为未确认
        if state not in ('intent', 'projection_failed', 'failed', 'committed'):
            blocked.add(goal_id or '__unknown__')
            continue
        if not goal_id:
            try:
                owner = db.execute('SELECT task_id FROM task_runs WHERE id=?',
                                   (run_id,)).fetchone()
            except Exception:
                owner = None
            goal_id = owner[0] if owner else None
        blocked.add(goal_id or '__unknown__')
    return blocked


def verify_commit(db, goal_id, run_id, generation, expected_steps, revision=None,
                  call_id=None):
    """确定性持久核对（同一连接、只读）：返回 `(ok, problems)`。

    证据要求：权威 `scheduler_steps` 步骤集合与预期一致；`scheduler_goals` 行存在且
    `plan_revision` 匹配（给定 revision 时）；给定 `call_id` 时必须有已完成的
    `tool_requests` 行；若存在 `task_steps` 表，其步骤集合也必须一致。
    任何查询异常 ⇒ 失败关闭（返回问题，不抛）。
    """
    problems = []
    snap_plan = None
    if not run_id:
        return False, ['run_id_missing']
    if not generation:
        return False, ['generation_missing']
    if revision is None:
        return False, ['revision_missing']
    try:
        run = db.execute('SELECT task_id FROM task_runs WHERE id=?', (run_id,)).fetchone()
        if run is None or run[0] != goal_id:
            problems.append('task_run_mismatch')
        current = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
        if current is None or str(current[0]) != str(generation):
            problems.append('generation_mismatch')
        rows = [r[0] for r in db.execute(
            'SELECT step_id FROM scheduler_steps WHERE goal_id=? ORDER BY step_id', (goal_id,))]
        if rows != sorted(expected_steps):
            problems.append('scheduler_steps_mismatch')
        goal = db.execute('SELECT plan_revision FROM scheduler_goals WHERE goal_id=?',
                          (goal_id,)).fetchone()
        if goal is None:
            problems.append('scheduler_goal_missing')
        elif revision is not None and int(goal[0]) != int(revision):
            problems.append('plan_revision_mismatch')
        if call_id:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='tool_requests'").fetchone()
            if not exists:
                problems.append('tool_requests_absent')
            else:
                cols = {c[1] for c in db.execute('PRAGMA table_info(tool_requests)')}
                idcol = 'call_id' if 'call_id' in cols else ('id' if 'id' in cols else None)
                if idcol is None:
                    problems.append('tool_requests_no_id')
                else:
                    row = db.execute(
                        "SELECT 1 FROM tool_requests WHERE task_id=? AND tool=? AND %s=? "
                        "AND state='finished'" % idcol,
                        (goal_id, 'create_plan', call_id)).fetchone()
                    if row is None:
                        problems.append('tool_request_missing')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='task_steps'").fetchone():
            steps = [r[0] for r in db.execute(
                'SELECT step_id FROM task_steps WHERE task_id=? ORDER BY step_id', (goal_id,))]
            if steps != sorted(expected_steps):
                problems.append('task_steps_mismatch')
    except Exception as error:
        problems.append('verify_error:%s' % type(error).__name__)
    return (not problems), problems


def task_blocked(db, goal_id):
    """同一连接判定：该任务是否因未确认采纳计划而必须阻断变更动作。"""
    try:
        row = db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
        blocked = unverified_goals(db, str(row[0]) if row else None)
    except Exception:
        return True, 'adoption_state_unknown'
    if '__unknown__' in blocked:
        return True, 'adoption_unverified'
    if goal_id in blocked:
        return True, 'adoption_unverified'
    return False, None


def _conditions_digest(conditions):
    import hashlib
    import json as _json
    payload = _json.dumps(conditions or {}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]


def adopt_into_run(console, bridge, job_id, run_id, token, conditions, enabled=False):
    """把**账本重建**的 staged 计划送入现有内部 create_plan 分支（默认 off）。

    共同提交边界：校验 + 意图登记 + 写入都在 `bridge.lock` 内完成（`ToolBridge.call`
    自身也取同一把 RLock，可重入）；因此不存在"校验后窗口"被同桥其它调用插队的路径。

    幂等：同一 `(run_id, job_id, candidate_version)` 重复调用时，条件摘要一致 ⇒ 返回
    `replayed`（不重复写计划）；摘要不同 ⇒ `conditions_conflict`（不写）。
    身份：`console.active` 必须是该 bridge，`task_id/run_id/lease_token` 三者必须**显式匹配**；
    缺一即拒（不回退到 active、不默许缺失）。
    """
    from datetime import datetime, timezone
    import json as _json

    if not enabled:
        return {'outcome': 'off', 'reason': 'adoption_disabled'}
    active = getattr(console, 'active', None)
    if active is None:
        return {'outcome': 'rejected', 'reason': 'console_not_active'}
    target_bridge = bridge if bridge is not None else active
    if not hasattr(target_bridge, 'call'):
        return {'outcome': 'rejected', 'reason': 'bridge_unavailable'}
    if target_bridge is not active and target_bridge is not getattr(active, 'bridge', None):
        return {'outcome': 'rejected', 'reason': 'bridge_not_active'}
    digest = _conditions_digest(conditions)
    lock = getattr(target_bridge, 'lock', None)
    if lock is None:
        return {'outcome': 'rejected', 'reason': 'bridge_lock_missing'}
    from .write_gate import write_gate
    # 锁序（已审）：bridge.lock → write_gate，闸门覆盖 决定/意图/已有计划检查/staging/真实 create_plan。
    with lock, write_gate():
        # 等待锁之前缓存的 active 不能作为提交证明：进入边界后重验当前 active 与租约
        current = getattr(console, 'active', None)
        if current is None or current is not target_bridge:
            return {'outcome': 'rejected', 'reason': 'active_replaced'}
        live_token = getattr(current, 'lease_token', None)
        if not live_token:
            return {'outcome': 'rejected', 'reason': 'lease_token_missing'}
        if live_token != token:
            return {'outcome': 'rejected', 'reason': 'bridge_lease_token_mismatch'}
        lease = getattr(console, 'model_loop', None)
        if lease is None or not lease.check(live_token):
            return {'outcome': 'rejected', 'reason': 'lease_not_current'}
        identity = {name: getattr(current, name, None)
                    for name in ('task_id', 'run_id')}
        if not identity['task_id'] or not identity['run_id']:
            return {'outcome': 'rejected', 'reason': 'bridge_identity_missing',
                    'identity': identity}
        if identity['run_id'] != run_id:
            return {'outcome': 'rejected', 'reason': 'bridge_run_id_mismatch',
                    'expected': run_id, 'actual': identity['run_id']}
        # 用权威候选身份/版本查 exact 意图（早于 staging 的"已有计划"限制）
        history = console.history
        generation = str(history.conversation_id)
        with history.db() as db:
            db.executescript(INTENT_SCHEMA)
            rows = [dict(r) for r in db.execute(
                'SELECT DISTINCT goal_id, candidate_version, content_revision FROM '
                'candidate_ready_steps WHERE job_id=? ORDER BY candidate_version DESC',
                (job_id,))]
        if not rows:
            return {'outcome': 'rejected', 'reason': 'candidate_missing'}
        goals = {r['goal_id'] for r in rows}
        if len(goals) != 1:
            return {'outcome': 'rejected', 'reason': 'candidate_ambiguous'}
        row = rows[0]
        if row['goal_id'] != identity['task_id']:
            return {'outcome': 'rejected', 'reason': 'bridge_task_id_mismatch',
                    'expected': row['goal_id'], 'actual': identity['task_id']}
        newest = rows[0]['candidate_version']
        if any(r['candidate_version'] != newest for r in rows if r['goal_id'] == row['goal_id']
               and r['candidate_version'] > newest):
            return {'outcome': 'rejected', 'reason': 'candidate_version_ambiguous'}
        version = int(row['candidate_version'])
        call_id = '%s:adopt:%s:%s' % (run_id, job_id, version)
        with history.db() as db:
            try:
                _ensure_intent_columns(db)     # 旧表可能缺 proof/goal/generation 列
                existing = db.execute(
                    'SELECT conditions_digest, state, call_id, result, proof_version, '
                    'goal_id, generation FROM adoption_intents '
                    'WHERE run_id=? AND job_id=? AND candidate_version=?',
                    (run_id, job_id, version)).fetchone()
            except Exception as error:
                return {'outcome': 'rejected',
                        'reason': 'intent_read_error:%s' % type(error).__name__}
        if existing is not None:
            if existing['conditions_digest'] != digest:
                return {'outcome': 'rejected', 'reason': 'conditions_conflict',
                        'call_id': existing['call_id']}
            state = existing['state']
            if state == 'committed':
                proof = existing['proof_version']
                if type(proof) is not int or proof != PROOF_VERSION:
                    return {'outcome': 'rejected', 'reason': 'proof_not_current',
                            'call_id': existing['call_id']}
                if (not existing['goal_id'] or existing['goal_id'] != identity['task_id']
                        or not existing['generation']
                        or str(existing['generation']) != generation
                        or existing['call_id'] != call_id):
                    # 缺字段/异代/换 ID 的旧行只能走可证的 reconcile 迁移，不能直接回放
                    return {'outcome': 'rejected', 'reason': 'intent_owner_mismatch',
                            'call_id': existing['call_id']}
                try:
                    payload = _json.loads(existing['result'] or 'null')
                except ValueError:
                    return {'outcome': 'rejected', 'reason': 'intent_result_corrupt',
                            'call_id': existing['call_id']}
                if not isinstance(payload, dict) or payload.get('accepted') is not True:
                    return {'outcome': 'rejected', 'reason': 'intent_result_untrusted',
                            'call_id': existing['call_id']}
                return {'outcome': 'replayed', 'reason': 'already_committed',
                        'call_id': existing['call_id'], 'version': version,
                        'result': payload, 'writes': False, 'dispatches': False}
            if state == 'intent':
                return {'outcome': 'rejected', 'reason': 'intent_in_flight',
                        'call_id': existing['call_id']}
            if state == 'projection_failed':
                return {'outcome': 'rejected', 'reason': 'intent_unverified_no_replay',
                        'call_id': existing['call_id']}
            return {'outcome': 'rejected', 'reason': 'intent_failed_no_retry',
                    'call_id': existing['call_id']}
        staged = adopt(console, job_id, run_id, token, conditions, enabled=True)
        if staged.get('outcome') != 'staged':
            return {'outcome': 'rejected', 'reason': staged.get('reason'),
                    'observed': staged.get('observed')}
        goal_id = staged['goal_id']
        if identity['task_id'] != goal_id:
            return {'outcome': 'rejected', 'reason': 'bridge_task_id_mismatch',
                    'expected': goal_id, 'actual': identity['task_id']}
        engine = getattr(current, 'engine', None)
        data = getattr(getattr(engine, 'plan_state', None), 'data', None) or {}
        if data.get('steps'):
            return {'outcome': 'rejected', 'reason': 'plan_already_in_engine'}
        with history.db() as db:
            _ensure_intent_columns(db)
            stamp = datetime.now(timezone.utc).isoformat()
            generation_local = str(history.conversation_id)
            engine_obj = getattr(active, 'engine', None)
            plan_data = getattr(getattr(engine_obj, 'plan_state', None), 'data', None) or {}
            expected_revision_local = int(plan_data.get('revision') or 0) + 1
            task = db.execute('SELECT goal FROM tasks WHERE id=?', (goal_id,)).fetchone()
            # create_plan 的 goal 受 task_contract 的 1..2000 上限约束；原始正文仍是唯一权威
            # （tasks.goal 与 engine.user_requests 逐字保留），这里只放有界目标标识。
            try:
                plan_goal = bounded_plan_goal(task['goal'] if task else None)
            except ValueError as error:
                with history.db() as failed_db:
                    failed_db.execute('UPDATE adoption_intents SET state=?, updated=? '
                                      'WHERE run_id=? AND job_id=? AND candidate_version=?',
                                      ('failed', stamp, run_id, job_id, version))
                return {'outcome': 'rejected', 'reason': str(error),
                        'call_id': call_id}
            canonical_args = {'goal': plan_goal,
                              'revision_reason': 'candidate_adoption',
                              'steps': staged['plan']['steps'],
                              'completion': []}
            db.execute('INSERT INTO adoption_intents(run_id,job_id,candidate_version,'
                       'conditions_digest,state,call_id,created,updated,goal_id,generation,'
                       'plan_json,expected_revision,canonical_args) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (run_id, job_id, version, digest, 'intent', call_id, stamp, stamp,
                        goal_id, generation_local,
                        _json.dumps(staged['plan'], ensure_ascii=False, sort_keys=True),
                        int(expected_revision_local),
                        _json.dumps(canonical_args, ensure_ascii=False)))
        try:
            result = current.call(call_id, 'create_plan', canonical_args)
        except Exception as error:
            # 晚期故障（tool_finish/snapshot 等）：可能已有写入，状态必须表达"未确认"
            with history.db() as db:
                _ensure_intent_columns(db)
                db.execute('UPDATE adoption_intents SET state=?, updated=? '
                           'WHERE run_id=? AND job_id=? AND candidate_version=?',
                           ('projection_failed', datetime.now(timezone.utc).isoformat(),
                            run_id, job_id, version))
            return {'outcome': 'unverified', 'reason': 'call_raised',
                    'detail': '%s: %s' % (type(error).__name__, str(error)[:200]),
                    'goal_id': goal_id, 'call_id': call_id, 'version': version,
                    'writes': 'unknown', 'dispatches': False}
        try:
            state, stored, commit_out = _finalize_intent(history, run_id, job_id, version)
        except Exception as error:
            # 最终落账失败：保留原始 intent（未确认），不得伪造任何记录
            return {'outcome': 'unverified', 'reason': 'finalize_failed',
                    'detail': '%s: %s' % (type(error).__name__, str(error)[:200]),
                    'goal_id': goal_id, 'call_id': call_id, 'version': version,
                    'result': result, 'writes': 'unknown', 'dispatches': False}
        if state is None:
            return {'outcome': 'unverified',
                    'reason': (commit_out or {}).get('reason'),
                    'problems': (commit_out or {}).get('problems'),
                    'goal_id': goal_id, 'call_id': call_id, 'version': version,
                    'writes': 'unknown', 'dispatches': False}
        return {'outcome': 'accepted', 'reason': None,
                'result': (commit_out or {}).get('result'),
                'goal_id': goal_id, 'call_id': call_id, 'version': version,
                'state': state, 'writes': True, 'dispatches': False}


def _commit_verified_intent(history, run_id, job_id, version):
    """单一 BEGIN IMMEDIATE 内：读意图/settings → 共享核验 → 落账。

    首次提交与重开补账都走这里；`version` 必须是精确的持久候选版本。
    """
    import json as _json
    from datetime import datetime, timezone

    with history.db() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='adoption_intents'").fetchone()
        if not exists:
            return {'outcome': 'needs_review', 'reason': 'intent_table_absent'}
        _ensure_intent_columns(db)
        db.execute('BEGIN IMMEDIATE')
        try:
            current_row = db.execute("SELECT value FROM settings WHERE key='conversation_id'"
                                     ).fetchone()
            current = str(current_row[0]) if current_row else None
            row = db.execute('SELECT goal_id, candidate_version, state, call_id, plan_json, '
                             'expected_revision, generation, canonical_args, proof_version '
                             'FROM adoption_intents '
                             'WHERE run_id=? AND job_id=? AND candidate_version=?',
                             (run_id, job_id, version)).fetchone()
            if row is None:
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'intent_version_missing',
                        'version': version}
            goal_id, state, call_id = row[0], row[2], row[3]
            intent_generation = row['generation']
            if intent_generation is None:
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'intent_generation_missing',
                        'call_id': call_id}
            if str(intent_generation) != current:
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'intent_other_generation',
                        'call_id': call_id}
            try:
                plan = _json.loads(row['plan_json'] or '{}')
                expected = [s.get('id') for s in plan.get('steps') or []]
                revision = int(row['expected_revision'])
            except Exception:
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'intent_evidence_corrupt',
                        'call_id': call_id}
            if not expected:
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'intent_plan_missing',
                        'call_id': call_id}
            _proof_ok = (state == 'committed'
                         and type(row['proof_version']) is int
                         and row['proof_version'] == PROOF_VERSION)
            if not _proof_ok:
                content_revision = plan.get('content_revision')
                task_row = db.execute('SELECT goal FROM tasks WHERE id=?',
                                      (goal_id,)).fetchone()
                if not isinstance(content_revision, str) or not content_revision \
                        or task_row is None:
                    db.execute('ROLLBACK')
                    return {'outcome': 'needs_review',
                            'reason': 'content_revision_unprovable',
                            'call_id': call_id}
                from .candidate_planner import content_of
                try:
                    actual = content_of(db, current, goal_id, task_row[0] or '')['identity']
                except Exception:
                    db.execute('ROLLBACK')
                    return {'outcome': 'needs_review',
                            'reason': 'content_revision_unreadable',
                            'call_id': call_id}
                if actual != content_revision:
                    db.execute('ROLLBACK')
                    return {'outcome': 'needs_review',
                            'reason': 'content_revision_changed',
                            'call_id': call_id, 'version': version,
                            'goal_id': goal_id}
            if call_id != '%s:adopt:%s:%s' % (run_id, job_id, version):
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'stable_call_id_mismatch',
                        'call_id': call_id}
            try:
                canonical_args = _json.loads(row['canonical_args'] or 'null')
            except Exception:
                canonical_args = None
            if not isinstance(canonical_args, dict):
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': 'intent_arguments_missing',
                        'call_id': call_id}
            parsed, problems = verify_intent_evidence(db, goal_id, run_id, current,
                                                      expected, revision, call_id, plan,
                                                      canonical_args=canonical_args)
            if problems:
                db.execute('ROLLBACK')
                return {'outcome': 'needs_review', 'reason': problems[0],
                        'problems': problems[:6], 'goal_id': goal_id, 'call_id': call_id}
            if state == 'committed':
                proof_current = db.execute(
                    'SELECT proof_version FROM adoption_intents WHERE run_id=? AND job_id=? '
                    'AND candidate_version=?', (run_id, job_id, version)).fetchone()[0]
                if type(proof_current) is int and proof_current == PROOF_VERSION:
                    db.execute('ROLLBACK')
                    return {'outcome': 'already_committed', 'call_id': call_id,
                            'version': version, 'result': parsed,
                            'writes': False, 'dispatches': False}
                # 旧 committed（无证明/旧格式）：证据已核验 ⇒ 同事务升级 proof，不放宽验证
                db.execute("UPDATE adoption_intents SET proof_version=?, result=?, updated=? "
                           "WHERE run_id=? AND job_id=? AND candidate_version=?",
                           (PROOF_VERSION,
                            _json.dumps(parsed, ensure_ascii=False, default=str),
                            datetime.now(timezone.utc).isoformat(),
                            run_id, job_id, version))
                db.execute('COMMIT')
                return {'outcome': 'proof_upgraded', 'call_id': call_id,
                        'version': version, 'result': parsed,
                        'writes': False, 'dispatches': False}
            updated = db.execute(
                "UPDATE adoption_intents SET state='committed', result=?, updated=?, "
                "proof_version=? "
                "WHERE run_id=? AND job_id=? AND candidate_version=? AND state<>'committed'",
                (_json.dumps(parsed, ensure_ascii=False, default=str),
                 datetime.now(timezone.utc).isoformat(), PROOF_VERSION,
                 run_id, job_id, version)).rowcount
            db.execute('COMMIT')
        except Exception as error:
            db.execute('ROLLBACK')
            return {'outcome': 'needs_review',
                    'reason': 'commit_error:%s' % type(error).__name__,
                    'call_id': locals().get('call_id')}
    return {'outcome': 'reconciled', 'call_id': call_id, 'version': version,
            'goal_id': goal_id, 'result': parsed,
            'writes': False, 'dispatches': False}


def _finalize_intent(history, run_id, job_id, version):
    """首次采纳的落账入口（保留为可注入点）：直接走 shared 事务提交函数。"""
    out = _commit_verified_intent(history, run_id, job_id, version)
    ok = out['outcome'] in ('reconciled', 'already_committed')
    return (('committed' if ok else None),
            (out.get('result') if ok else None),
            out)


def plan_steps_valid(steps):
    """严格形态：list[dict]，必需字符串字段，depends_on 必须是 list（不默认空）。"""
    if not isinstance(steps, list) or not steps:
        return False
    for step in steps:
        if not isinstance(step, dict):
            return False
        for key in ('id', 'title', 'entry_condition', 'completion_condition', 'status'):
            value = step.get(key)
            if not isinstance(value, str) or not value:
                return False
        if not isinstance(step.get('depends_on'), list):
            return False
    return True


def plan_step_signature(steps):
    """任务无关的可比步骤签名：id/定义/依赖/状态（忽略 evidence、时间等）。"""
    return [(s.get('id'), s.get('title'), s.get('entry_condition'),
             s.get('completion_condition'), tuple(s.get('depends_on') or []),
             s.get('status')) for s in (steps or [])]


def steps_from_plan(plan, expected_ids=None):
    """取持久化计划里的步骤定义（按给定 ID 顺序；不存在时按原顺序）。"""
    steps = list((plan or {}).get('steps') or [])
    if not expected_ids:
        return steps
    index = {s.get('id'): s for s in steps}
    return [index[i] for i in expected_ids if i in index]


def verify_intent_evidence(db, goal_id, run_id, generation, expected_ids, revision,
                           call_id, plan=None, canonical_args=None):
    """共享证据核验（首次提交与恢复共用、同一连接、调用方事务内）。

    返回 `(parsed_result, problems)`；`problems` 非空即表示证据不足（调用方保持未确认）。
    核对：finished 工具行 → 回执 JSON/accepted → arguments 步骤与计划定义一致 →
    `verify_commit`（run/generation/revision/步骤集合/task_steps/任务行）。
    """
    import json as _json

    problems = []
    tool_row = None
    try:
        cols = {c[1] for c in db.execute('PRAGMA table_info(tool_requests)')}
        idcol = 'call_id' if 'call_id' in cols else ('id' if 'id' in cols else None)
        if idcol is None:
            return None, ['tool_requests_no_id']
        tool_row = db.execute(
            'SELECT result, arguments FROM tool_requests WHERE task_id=? AND tool=? '
            "AND %s=? AND state='finished'" % idcol,
            (goal_id, 'create_plan', call_id)).fetchone()
    except Exception as error:
        return None, ['evidence_error:%s' % type(error).__name__]
    if tool_row is None or not tool_row[0]:
        return None, ['tool_result_missing']
    try:
        parsed = _json.loads(tool_row[0])
    except Exception:
        return None, ['tool_result_corrupt']
    if not isinstance(parsed, dict) or parsed.get('accepted') is not True:
        return None, ['tool_result_not_accepted']
    try:
        arguments = _json.loads(tool_row[1] or '{}')
    except Exception:
        return None, ['tool_arguments_corrupt']
    def _norm(steps):
        return [(s.get('id'), s.get('title'), s.get('entry_condition'),
                 s.get('completion_condition'), tuple(s.get('depends_on') or []))
                for s in (steps or [])]

    if canonical_args is None:
        return None, ['intent_arguments_missing']
    if arguments != canonical_args:
        return None, ['tool_arguments_mismatch']
    if plan:
        try:
            if list(plan.get('steps') or []) and                     [s.get('id') for s in plan['steps']] != list(expected_ids):
                problems.append('plan_definition_mismatch')
        except Exception:
            problems.append('plan_definition_corrupt')
    snap_plan = None
    if plan and not problems:
        _snap = db.execute('SELECT snapshot FROM task_runs WHERE id=? AND task_id=?',
                           (run_id, goal_id)).fetchone()
        if _snap is None or not _snap[0]:
            problems.append('snapshot_missing')
        else:
            try:
                _doc = _json.loads(_snap[0])
            except Exception:
                problems.append('snapshot_corrupt')
            else:
                if not isinstance(_doc, dict) or _doc.get('task_id') != goal_id \
                        or _doc.get('run_id') != run_id:
                    problems.append('snapshot_scope_mismatch')
                elif not isinstance(_doc.get('plan'), dict):
                    problems.append('snapshot_plan_invalid')
                else:
                    snap_plan = _doc['plan']
                    _need = ('task_id', 'revision', 'goal', 'revision_reason',
                             'current_step_id')
                    if any(k not in snap_plan for k in _need):
                        problems.append('snapshot_fields_missing')
                    elif snap_plan.get('task_id') != goal_id:
                        problems.append('snapshot_task_mismatch')
                    elif type(snap_plan.get('revision')) is not int or (
                            revision is not None and snap_plan['revision'] != int(revision)):
                        problems.append('snapshot_revision_mismatch')
                    elif not plan_steps_valid(snap_plan.get('steps')):
                        problems.append('snapshot_steps_invalid')
                    elif [s.get('id') for s in snap_plan['steps']] != list(expected_ids):
                        problems.append('snapshot_steps_mismatch')
                    elif canonical_args and snap_plan.get('goal') != canonical_args.get('goal'):
                        problems.append('snapshot_goal_mismatch')
                    elif canonical_args and snap_plan.get('revision_reason') != \
                            canonical_args.get('revision_reason'):
                        problems.append('snapshot_reason_mismatch')
                    elif snap_plan.get('current_step_id') is not None and \
                            snap_plan['current_step_id'] not in list(expected_ids):
                        problems.append('snapshot_active_step_invalid')
    if plan and not problems and isinstance(snap_plan, dict):
        _tp = parsed.get('plan')
        if not isinstance(_tp, dict):
            problems.append('tool_result_plan_missing')
        else:
            for _f in ('task_id', 'revision', 'goal', 'revision_reason', 'current_step_id'):
                if _tp.get(_f, '__missing__') != snap_plan.get(_f, '__missing__'):
                    problems.append('tool_result_plan_mismatch')
                    break
            else:
                if not plan_steps_valid(_tp.get('steps')) or \
                        plan_step_signature(_tp['steps']) != \
                        plan_step_signature(snap_plan['steps']):
                    problems.append('tool_result_plan_mismatch')
    # 可信 PlanState（固定根 + 合法 task_id）：路径 / 读取 / 解析分段处理，字段严格核对
    if plan and not problems:
        disk = None
        try:
            from .p3_session import plan_state_path
            path = plan_state_path(goal_id)
        except ValueError:
            problems.append('plan_file_path_invalid')
        except Exception:
            problems.append('plan_file_path_error')
        else:
            import pathlib
            try:
                text = pathlib.Path(path).read_text(encoding='utf-8')
            except FileNotFoundError:
                problems.append('plan_file_missing')
            except Exception:
                problems.append('plan_file_unreadable')
            else:
                try:
                    disk = _json.loads(text)
                except Exception:
                    problems.append('plan_file_corrupt')
        if disk is not None and not problems and snap_plan is not None:
            if not isinstance(disk, dict):
                problems.append('plan_file_shape_invalid')
            elif disk.get('task_id') != goal_id:
                problems.append('plan_file_task_mismatch')
            elif type(disk.get('revision')) is not int:
                problems.append('plan_file_revision_missing')
            elif revision is not None and disk['revision'] != int(revision):
                problems.append('plan_file_revision_mismatch')
            else:
                planned = steps_from_plan(plan, expected_ids)
                snap_ref = snap_plan
                if 'goal' not in disk or disk['goal'] != snap_ref.get('goal'):
                    problems.append('plan_file_goal_mismatch')
                if 'revision_reason' not in disk or \
                        disk['revision_reason'] != snap_ref.get('revision_reason'):
                    problems.append('plan_file_reason_mismatch')
                if ('current_step_id' in disk) != ('current_step_id' in snap_ref) or \
                        disk.get('current_step_id') != snap_ref.get('current_step_id'):
                    problems.append('plan_file_active_step_mismatch')
                if not plan_steps_valid(disk.get('steps')) or \
                        plan_step_signature(disk['steps']) != \
                        plan_step_signature(snap_plan['steps']):
                    problems.append('plan_file_steps_mismatch')
    # 权威投影证据（生产必经）：snapshot 为状态权威，task_steps/scheduler 逐步核对
    if plan and not problems:
        try:
            snap_steps = snap_plan.get('steps') if isinstance(snap_plan, dict) else None
            if not isinstance(snap_steps, list) or not all(isinstance(s, dict)
                                                           for s in snap_steps):
                problems.append('snapshot_steps_invalid')
            elif [s.get('id') for s in snap_steps] != list(expected_ids):
                problems.append('snapshot_steps_mismatch')
        except Exception as error:
            problems.append('snapshot_evidence_error:%s' % type(error).__name__)
            snap_steps = None
        if not problems and isinstance(snap_steps, list):
            from .scheduler_steps import STATUS_MAP
            status_by_id = {s.get('id'): s.get('status') for s in snap_steps}
            if any(v is None for v in status_by_id.values()):
                problems.append('snapshot_step_status_missing')
            # task_steps：表必须存在、行集合一致、revision/state/definition 四键精确
            try:
                has_ts = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                    "AND name='task_steps'").fetchone()
                if not has_ts:
                    problems.append('task_steps_table_missing')
                else:
                    rows_ts = {r[0]: r for r in db.execute(
                        'SELECT step_id,revision,state,definition FROM task_steps '
                        'WHERE task_id=?', (goal_id,))}
                    if set(rows_ts) != set(expected_ids):
                        problems.append('task_steps_set_mismatch')
                    else:
                        by_id = {s.get('id'): s for s in steps_from_plan(plan, expected_ids)}
                        for step_id in expected_ids:
                            row_ts = rows_ts[step_id]
                            if type(row_ts[1]) is not int or \
                                    (revision is not None and row_ts[1] != int(revision)):
                                problems.append('task_step_revision_mismatch')
                                break
                            if row_ts[2] != status_by_id[step_id]:
                                problems.append('task_step_state_mismatch')
                                break
                            try:
                                definition = _json.loads(row_ts[3] or 'null')
                            except Exception:
                                problems.append('task_step_definition_corrupt')
                                break
                            step = by_id.get(step_id) or {}
                            depends = step.get('depends_on')
                            if not isinstance(depends, list):
                                problems.append('task_step_depends_invalid')
                                break
                            expected_definition = {
                                'title': step.get('title'),
                                'entry_condition': step.get('entry_condition'),
                                'completion_condition': step.get('completion_condition'),
                                'depends_on': depends}
                            if not isinstance(definition, dict) or \
                                    set(definition) != set(expected_definition):
                                problems.append('task_step_definition_missing')
                                break
                            if definition != expected_definition:
                                problems.append('task_step_definition_mismatch')
                                break
            except Exception as error:
                problems.append('task_steps_error:%s' % type(error).__name__)
        if not problems and isinstance(snap_steps, list):
            from .scheduler_steps import STATUS_MAP
            try:
                goal_row = db.execute('SELECT run_id,plan_revision,active_step_id '
                                      'FROM scheduler_goals WHERE goal_id=?',
                                      (goal_id,)).fetchone()
                if goal_row is None:
                    problems.append('scheduler_goal_missing')
                else:
                    if goal_row[0] != run_id:
                        problems.append('scheduler_run_mismatch')
                    if revision is None or type(goal_row[1]) is not int \
                            or goal_row[1] != int(revision):
                        problems.append('scheduler_revision_mismatch')
                    current = snap_plan.get('current_step_id')
                    expected_active = current if (
                        current and {s.get('id'): s for s in snap_steps}.get(
                            current, {}).get('status') == 'in_progress') else None
                    if goal_row[2] != expected_active:
                        problems.append('scheduler_active_binding_mismatch')
                    steps_rows = {r[0]: r for r in db.execute(
                        'SELECT step_id,plan_revision,status,dependencies FROM scheduler_steps '
                        'WHERE goal_id=?', (goal_id,))}
                    if set(steps_rows) != set(expected_ids):
                        problems.append('scheduler_steps_set_mismatch')
                    else:
                        for step_id in expected_ids:
                            row_ss = steps_rows[step_id]
                            if type(row_ss[1]) is not int or row_ss[1] != int(revision):
                                problems.append('scheduler_step_revision_mismatch')
                                break
                            if status_by_id[step_id] not in STATUS_MAP:
                                problems.append('snapshot_step_status_unknown')
                                break
                            mapped = STATUS_MAP[status_by_id[step_id]]
                            if row_ss[2] != mapped:
                                problems.append('scheduler_step_status_mismatch')
                                break
                            try:
                                deps = _json.loads(row_ss[3])
                            except Exception:
                                problems.append('scheduler_step_dependencies_corrupt')
                                break
                            if not isinstance(deps, list):
                                problems.append('scheduler_step_dependencies_invalid')
                                break
                            step = {s.get('id'): s for s in
                                    steps_from_plan(plan, expected_ids)}[step_id]
                            if list(deps or []) != list(step.get('depends_on') or []):
                                problems.append('scheduler_step_dependencies_mismatch')
                                break
            except Exception as error:
                problems.append('scheduler_evidence_error:%s' % type(error).__name__)
    ok, commit_problems = verify_commit(db, goal_id, run_id, generation, expected_ids,
                                        revision=revision, call_id=call_id)
    problems.extend(commit_problems)
    if problems:
        return None, problems
    return parsed, []


def self_steps(row):
    """从意图持久化的 plan_json 取预期步骤 ID（核对/恢复共用）。"""
    import json as _json
    try:
        plan = _json.loads(row['plan_json'] or '{}')
    except Exception:
        return []
    return [step.get('id') for step in plan.get('steps') or []]


def reconcile(console, run_id, job_id):
    """重开补账入口：解析出**唯一**持久候选版本后，复用 `_commit_verified_intent`。"""
    history = console.history
    with history.db() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='adoption_intents'").fetchone()
        if not exists:
            return {'outcome': 'needs_review', 'reason': 'intent_table_absent'}
        _ensure_intent_columns(db)
        versions = [r[0] for r in db.execute(
            'SELECT candidate_version FROM adoption_intents WHERE run_id=? AND job_id=?',
            (run_id, job_id))]
    if not versions:
        return {'outcome': 'needs_review', 'reason': 'intent_missing'}
    if len(set(versions)) > 1:
        return {'outcome': 'needs_review', 'reason': 'intent_version_ambiguous',
                'versions': sorted(set(versions))}
    return _commit_verified_intent(history, run_id, job_id, int(versions[0]))
