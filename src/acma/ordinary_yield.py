"""B 首版：普通任务“是否满足安全让出边界”的服务端确定性判定（默认关闭）。

本模块只做**判定**，不执行切换、不写候选、不提交建议；调用方（`Console`）在开关开启时
才使用它，并且只有在判定为 `allowed` 时才允许把建议交给既有 advisory ledger/handoff。

输入都是已经存在的权威数据（由调用方从账本/桥/快照读取），这里不访问数据库、
不调用模型、不做任何 IO —— 便于用纯函数测试。
"""
from __future__ import annotations

SOURCE_SETTLED = frozenset({'answered', 'needs_review', 'verified'})
TARGET_CONTINUABLE = frozenset({'yielded', 'waiting_continue', 'needs_review'})


def evaluate(*, enabled=False, generation=None, source=None, bridge=None,
             pending_writes=0, unknown_actions=0, vm_pending=0, user_paused=False,
             ready_goal_ids=(), target=None):
    """返回 `{'allowed': bool, 'reason': str}`；`reason` 稳定可用于测试与诊断。"""
    if not enabled:
        return {'allowed': False, 'reason': 'disabled'}
    if not isinstance(source, dict) or not source.get('id'):
        return {'allowed': False, 'reason': 'source_missing'}
    if str(source.get('generation') or '') != str(generation or ''):
        return {'allowed': False, 'reason': 'source_generation_mismatch'}
    if source.get('state') not in SOURCE_SETTLED:
        return {'allowed': False, 'reason': 'source_not_settled'}
    if not isinstance(bridge, dict) or not bridge.get('lease_token'):
        return {'allowed': False, 'reason': 'bridge_not_held'}
    if str(bridge.get('task_id')) != str(source['id']):
        return {'allowed': False, 'reason': 'bridge_task_mismatch'}
    if user_paused:
        return {'allowed': False, 'reason': 'user_paused'}
    if pending_writes or unknown_actions or vm_pending:
        return {'allowed': False, 'reason': 'unsafe_pending'}
    if not isinstance(target, dict) or not target.get('id'):
        return {'allowed': False, 'reason': 'target_missing'}
    if str(target['id']) == str(source['id']):
        return {'allowed': False, 'reason': 'target_is_source'}
    if str(target.get('generation') or '') != str(generation or ''):
        return {'allowed': False, 'reason': 'target_generation_mismatch'}
    if target.get('state') not in TARGET_CONTINUABLE:
        return {'allowed': False, 'reason': 'target_not_continuable'}
    if not target.get('recovery_point'):
        return {'allowed': False, 'reason': 'target_recovery_missing'}
    if target['id'] not in set(ready_goal_ids or ()):
        return {'allowed': False, 'reason': 'target_not_in_ready_snapshot'}
    return {'allowed': True, 'reason': 'allowed'}
