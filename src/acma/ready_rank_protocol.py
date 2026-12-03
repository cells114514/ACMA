from __future__ import annotations

import copy as _copy

from .ready_rank import _deterministic, _pair, frozen

# ---------------- 受控排序协议（fake adapter，离线） ----------------

MAX_INPUT_STEPS = 12
MAX_REASONS = 5
MAX_EVIDENCE = 8

RESPONSE_KEYS = {'input_digest', 'order', 'reasons', 'evidence', 'usage'}


def canonical_input(result, limit=MAX_INPUT_STEPS):
    """有界 canonical 输入：只含快照可核对字段，目标内容仅有界数据。"""
    frame = frozen(result)
    steps = frame['steps'][:int(limit)]
    candidates = []
    for candidate in (result.get('candidates') or [])[:int(limit)]:
        candidates.append({'goal_id': candidate['goal_id'],
                           'plan_revision': candidate.get('plan_revision'),
                           'dirty_seq': candidate.get('dirty_seq'),
                           'route_version': candidate.get('route_version'),
                           'priority': (candidate.get('declared_priority') or '')[:40],
                           'deadline': str(candidate.get('deadline') or '')[:40],
                           'steps': [{'step_id': s['step_id'], 'version': s.get('step_version'),
                                      'cost': s.get('estimated_cost'),
                                      'dependencies': s['dependencies'][:8]}
                                     for s in steps if s['goal_id'] == candidate['goal_id']]})
    return {'input_digest': frame['digest'],
            'generation': frame['generation'],
            'stale_generation': frame['stale_generation'],
            'partial_input': frame['partial'],
            'candidates': candidates,
            'evidence_ids': sorted('step:%s:%s' % (s['goal_id'], s['step_id'])
                                   for s in steps)[:MAX_EVIDENCE * 4],
            'limits': {'steps': limit, 'reasons': MAX_REASONS, 'evidence': MAX_EVIDENCE}}


def _parse_response(raw, frame, limit):
    """严格解析 JSON 响应；返回 (order, reasons, rejected, problem)。"""
    import json as _json
    if isinstance(raw, (bytes, str)):
        try:
            raw = _json.loads(raw)
        except ValueError:
            return [], [], [], 'response_not_json'
    if not isinstance(raw, dict):
        return [], [], [], 'response_not_object'
    if set(raw) - RESPONSE_KEYS:
        return [], [{'reason': 'unexpected_fields'}], [], 'response_extra_fields'
    digest = raw.get('input_digest')
    if digest != frame['digest']:
        return [], [], [], 'digest_mismatch'
    order = raw.get('order')
    if not isinstance(order, list):
        return [], [], [], 'order_not_list'
    reasons = raw.get('reasons') or []
    if not isinstance(reasons, list) or any(not isinstance(r, str) for r in reasons):
        return [], [], [], 'reasons_invalid'
    reasons = [r[:120] for r in reasons[:MAX_REASONS]]
    evidence = raw.get('evidence') or []
    if not isinstance(evidence, list) or any(not isinstance(e, str) for e in evidence):
        return [], [], [], 'evidence_invalid'
    allowed = set('step:%s:%s' % (s['goal_id'], s['step_id']) for s in frame['steps'])
    rejected = [{'evidence': e[:80], 'reason': 'evidence_unreferenced'}
                for e in evidence[:MAX_EVIDENCE] if e not in allowed]
    parsed = []
    for item in order[:int(limit)]:
        pair = _pair(item)
        if pair is None:
            rejected.append({'item': repr(item)[:60], 'reason': 'invalid_item_shape'})
            continue
        parsed.append(pair)
    return parsed, reasons, rejected, None


def controlled_rank(result, adapter, limit=MAX_INPUT_STEPS):
    """受控排序：canonical 输入 → fake adapter → 严格校验 → 建议或确定性回退（含审计）。"""
    copy = _copy
    frame = frozen(result)
    payload = canonical_input(result, limit=limit)
    usage = {}
    raw, calls, error = None, 0, None
    if adapter is not None:
        calls = 1
        try:
            raw = adapter(copy.deepcopy(payload))
            if isinstance(raw, dict) and isinstance(raw.get('usage'), dict):
                usage = raw['usage']
        except TimeoutError:
            error = 'timeout'
        except Exception as exc:
            error = 'adapter_error:%s' % type(exc).__name__
    order, reasons, rejected, problem = ([], [], [], 'no_output')
    if raw is not None and error is None:
        order, reasons, rejected, problem = _parse_response(raw, frame, limit)
    scheduled, accepted = set(), []
    for goal_id, step_id in order:
        pair = (goal_id, step_id)
        if pair not in frame['known']:
            rejected.append({'goal_id': goal_id, 'step_id': step_id, 'reason': 'not_in_snapshot'})
            continue
        if pair in scheduled:
            rejected.append({'goal_id': goal_id, 'step_id': step_id, 'reason': 'duplicate'})
            continue
        step = next(s for s in frame['steps']
                    if s['goal_id'] == goal_id and s['step_id'] == step_id)
        done = frame['completed'].get(goal_id) or set()
        unmet = [d for d in step['dependencies'] if d not in done and (goal_id, d) not in scheduled]
        if unmet:
            rejected.append({'goal_id': goal_id, 'step_id': step_id,
                             'reason': 'dependency_not_satisfied',
                             'detail': ','.join(unmet)[:120]})
            continue
        scheduled.add(pair)
        accepted.append({'goal_id': goal_id, 'step_id': step_id})
    fallback_reason = error or problem
    if rejected and not fallback_reason:
        fallback_reason = 'rejected_items'
    if accepted and not fallback_reason:
        status, ordered = 'proposed', accepted
    else:
        status = 'fallback'
        ordered = _deterministic(result, limit)
    available = len(frame['steps'])
    full = (len(accepted) == available) and available > 0
    partial = (frame['partial'] or bool(rejected) or status == 'fallback'
               or not full or bool(fallback_reason))
    return {'input_digest': frame['digest'], 'generation': frame['generation'],
            'stale_generation': frame['stale_generation'],
            'status': status, 'order': ordered, 'accepted': accepted,
            'rejected': rejected[:MAX_REASONS * 2], 'reasons': reasons,
            'fallback_reason': fallback_reason, 'partial': partial,
            'coverage': {'accepted': len(accepted), 'available': available},
            'source_snapshot_digest': frame['digest'],
            'usage': usage, 'adapter_calls': calls,
            'limits': payload['limits'], 'advisory_only': True,
            'wrote': False, 'dispatched': False}


def audit_record(audit):
    """脱敏审计（可复现）：不含模型原始回复、不含目标正文。"""
    return {'input_digest': audit.get('input_digest'),
            'generation': audit.get('generation'),
            'status': audit.get('status'),
            'partial': audit.get('partial'),
            'fallback_reason': audit.get('fallback_reason'),
            'order_count': len(audit.get('order') or []),
            'accepted_count': len(audit.get('accepted') or []),
            'rejected_count': len(audit.get('rejected') or []),
            'reasons': list(audit.get('reasons') or [])[:MAX_REASONS],
            'usage': dict(audit.get('usage') or {}),
            'adapter_calls': audit.get('adapter_calls'),
            'limits': dict(audit.get('limits') or {}),
            'advisory_only': True, 'wrote': False, 'dispatched': False}
