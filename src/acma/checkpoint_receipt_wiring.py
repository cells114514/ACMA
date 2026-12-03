"""SAMG-4b 第 1 项的生产接线（最小、可回退）。

生产执行入口（`console_service._run_task`）在 run 开始时创建 fenced saver，此时
**计划还没生成**，没有可证的 `step_id/plan_revision`。因此这里不在构造时猜步骤，
而是把解析推迟到 `put()` **提交成功之后**：

1. `StepStore.resolve_active_step(goal_id, run_id)` 只读解析“本 run 恰好一条 running 步骤”，
   并校验 `scheduler_goals.run_id == run_id`（旧 run / 未投影 → 无）；
2. 有解析结果才产生回执（`emit_committed_receipt`），否则不产生；
3. 绑定走真实 `StepStore.bind_checkpoint`（CAS + 回执校验），`version_conflict`
   等拒绝一律**不重试**，只记录一条 `checkpoint_binding_rejected` 事件；
4. 回执失败（`ReceiptMismatch`/`ValueError`）同样不改写既有归档/结算，只记录
   `checkpoint_receipt_failed` 事件，Checkpoint 提交本身保持原样。

刻意不做：异步 `aput`（fencing 无 async 事务，见设计文档 §4）、任何 `dirty_seq`
或候选规划（属后续切片）。
"""
from __future__ import annotations

from .checkpoint_receipt import context_for
from .checkpoint_receipt_saver import ReceiptMismatch, ReceiptedFencedSaver


def make_run_context(history, store, goal_id, run_id, fencing_token):
    """返回一个**在提交时求值**的上下文工厂；解析不到活动步骤时返回 None。"""
    def resolve():
        try:
            step = store.resolve_active_step(goal_id, run_id)
        except Exception:
            return None
        if not step:
            return None
        return context_for(history, goal_id, run_id, step['step_id'],
                           step['plan_revision'], fencing_token)
    return resolve


def bind_once(history, store, goal_id, run_id):
    """构造绑定回调：CAS 用**解析时**的 version；任何拒绝都不重试。"""
    def bind(proof):
        step = None
        try:
            step = store.resolve_active_step(goal_id, run_id)
        except Exception:
            step = None
        if not step:
            _event(history, goal_id, run_id, {'kind': 'checkpoint_binding_rejected',
                                              'reason': 'active_step_unavailable',
                                              'checkpoint_id': proof.get('checkpoint_id'),
                                              'retried': False})
            return None
        try:
            result = store.bind_checkpoint(goal_id, step['step_id'], proof['checkpoint_id'],
                                           expected_version=step['version'], run_id=run_id,
                                           proof=proof)
        except (KeyError, ValueError) as error:
            _event(history, goal_id, run_id, {'kind': 'checkpoint_binding_rejected',
                                              'reason': str(error),
                                              'step_id': step['step_id'],
                                              'checkpoint_id': proof.get('checkpoint_id'),
                                              'retried': False,
                                              'receipt_preserved': True})
            return None
        _event(history, goal_id, run_id, {'kind': 'checkpoint_bound',
                                          'step_id': step['step_id'],
                                          'checkpoint_id': proof['checkpoint_id'],
                                          'status': (result or {}).get('status')})
        return result
    return bind


def _event(history, goal_id, run_id, payload):
    try:
        history.event(goal_id, {'run_id': run_id, **payload})
    except Exception:
        pass


def receipted_checkpointer(saver, history, store, goal_id, run_id, fencing_token,
                           lease_path, bind=True):
    """把已建好的 fenced saver 升级为回执版；失败则原样返回，不影响提交路径。"""
    if not store or not goal_id or not run_id:
        return saver
    context = make_run_context(history, store, goal_id, run_id, fencing_token)
    binder = bind_once(history, store, goal_id, run_id) if bind else None
    wired = ReceiptedFencedSaver(saver.conn, lease_path, fencing_token, history, context,
                                 bind=binder)
    wired.jsonplus_serde = getattr(saver, 'jsonplus_serde', None)
    return wired


def guarded_receipted_checkpointer(saver, history, store, goal_id, run_id, fencing_token,
                                   lease_path, bind=True):
    """生产入口用：任何构造异常都不改变既有 saver（Checkpoint 归档/结算不受影响）。"""
    try:
        return receipted_checkpointer(saver, history, store, goal_id, run_id, fencing_token,
                                      lease_path, bind=bind)
    except (ReceiptMismatch, OSError, ValueError) as error:
        _event(history, goal_id, run_id, {'kind': 'checkpoint_receipt_wiring_skipped',
                                          'reason': str(error)[:200]})
        return saver
