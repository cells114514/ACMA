"""SAMG-4c 高强度排序原型（纯建议，不提交、不派发、不调模型）。

契约（本轮修正后）：
- 输入是 `ready_snapshot.snapshot()` 的冻结结果，带 `digest`/`generation`/`stale_generation`、
  每目标 `plan_revision`/`dirty_seq`/`route_version`、每步骤 `version`，以及**已验证的完成证据**
  （`completed_steps`，目标内按当前修订完成的步骤 id）；
- **权威快照与交给 ranker 的输入副本分离**：ranker 拿到深拷贝，改动不会影响校验；
- ranker 只能引用快照内 `(goal_id, step_id)`；依赖必须是**目标内已完成**步骤或**同一目标**内本次
  已排在前面的步骤（跨目标同名步骤不互相满足）；
- 输出必须是 `(goal_id, step_id)` 两元素序列（list/tuple）或带这两个键的 dict；其它形状、
  非字符串 id、重复、未知、超出 `limit` 一律拒绝并触发**有界的确定性回退**；
- 任何拒绝/异常/覆盖不足 ⇒ `partial=True`，不宣称全局完整；
- 只返回建议顺序，`advisory_only=True`，不保存、不执行。
"""
from __future__ import annotations

import copy

MAX_PROPOSAL = 200


def frozen(result):
    """把快照整理成冻结集合（权威副本）：用于校验，不交给外部。"""
    steps = []
    completed = {}
    for candidate in result.get('candidates') or []:
        goal_id = candidate.get('goal_id')
        done = set()
        for step_id in candidate.get('completed_steps') or []:
            if isinstance(step_id, str):
                done.add(step_id)
        completed[goal_id] = done
        for step in candidate.get('ready_steps') or []:
            steps.append({'goal_id': goal_id, 'step_id': step['step_id'],
                          'plan_revision': candidate.get('plan_revision'),
                          'dirty_seq': candidate.get('dirty_seq'),
                          'route_version': candidate.get('route_version'),
                          'step_version': step.get('version'),
                          'estimated_cost': step.get('estimated_cost'),
                          'dependencies': [d for d in (step.get('dependencies') or [])
                                           if isinstance(d, str)]})
    from .ready_snapshot import digest as _digest
    return {'digest': result.get('digest') or _digest(result),
            'generation': result.get('generation'),
            'stale_generation': bool(result.get('stale_generation')),
            'partial': bool(result.get('truncated') or result.get('scan_truncated')
                            or result.get('steps_truncated')),
            'steps': steps,
            'completed': completed,
            'known': {(s['goal_id'], s['step_id']) for s in steps}}


def _deterministic(result, limit):
    order = []
    for candidate in result.get('candidates') or []:
        for step in candidate.get('ready_steps') or []:
            order.append({'goal_id': candidate['goal_id'], 'step_id': step['step_id'],
                          'reason': 'deterministic_snapshot_order'})
            if len(order) >= int(limit):
                return order
    return order


def _pair(item):
    if isinstance(item, (list, tuple)) and len(item) == 2:
        goal_id, step_id = item
    elif isinstance(item, dict):
        goal_id, step_id = item.get('goal_id'), item.get('step_id')
    else:
        return None
    if not isinstance(goal_id, str) or not isinstance(step_id, str):
        return None
    return goal_id, step_id


def rank(result, ranker, limit=MAX_PROPOSAL):
    """调用 fake ranker，严格校验后返回**建议**顺序（含拒绝理由与 partial 标记）。"""
    limit = max(0, int(limit))
    frame = frozen(result)                       # 权威副本，永不外传
    reasons, rejected, accepted = [], [], []
    fallback = False
    proposal = []
    if ranker is not None:
        try:
            proposal = ranker(copy.deepcopy({k: v for k, v in frame.items() if k != 'known'}))
        except Exception as error:
            reasons.append('ranker_error:%s' % type(error).__name__)
            fallback = True
    if proposal is None:
        proposal = []
    if not isinstance(proposal, list):
        reasons.append('proposal_not_list')
        fallback = True
        proposal = []
    if len(proposal) > limit:
        reasons.append('proposal_over_limit')
        proposal = proposal[:limit]
        fallback = True
    scheduled = set()                            # (goal_id, step_id)
    for item in proposal:
        pair = _pair(item)
        if pair is None:
            rejected.append({'item': repr(item)[:80], 'reason': 'invalid_item_shape'})
            continue
        goal_id, step_id = pair
        if pair not in frame['known']:
            rejected.append({'goal_id': goal_id, 'step_id': step_id,
                             'reason': 'not_in_snapshot'})
            continue
        if pair in scheduled:
            rejected.append({'goal_id': goal_id, 'step_id': step_id, 'reason': 'duplicate'})
            continue
        step = next(s for s in frame['steps']
                    if s['goal_id'] == goal_id and s['step_id'] == step_id)
        done = frame['completed'].get(goal_id) or set()
        unmet = [d for d in step['dependencies']
                 if d not in done and (goal_id, d) not in scheduled]
        if unmet:
            rejected.append({'goal_id': goal_id, 'step_id': step_id,
                             'reason': 'dependency_not_satisfied',
                             'detail': ','.join(unmet)[:120]})
            continue
        scheduled.add(pair)
        accepted.append({'goal_id': goal_id, 'step_id': step_id})
        if len(accepted) >= limit:
            break
    if rejected:
        fallback = True
    if fallback or not accepted:
        order = _deterministic(result, limit)    # 回退也受 limit 约束
        status = 'fallback'
    else:
        order = accepted
        status = 'proposed'
    available = len(frame['steps'])
    coverage = (len(accepted) / float(available)) if available else 1.0
    return {'digest': frame['digest'], 'generation': frame['generation'],
            'status': status, 'order': order, 'accepted': accepted, 'rejected': rejected,
            'reasons': reasons,
            'partial': frame['partial'] or bool(rejected) or coverage < 1.0,
            'coverage': {'proposed': len(accepted), 'available': available},
            'advisory_only': True}
