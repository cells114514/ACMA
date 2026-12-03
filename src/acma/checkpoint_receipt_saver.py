"""SAMG-4b 第 1 项（可信版）的隔离接线原型：**只有提交成功才产生回执**。

组合而不是修改：`ReceiptedFencedSaver` 包住真实的 `FencedSqliteSaver`，
`put()` 成功返回后才去核对 Checkpoint 行并写回执；fencing 拒绝/写失败时
一个回执都不会产生（因此也不可能被绑定）。

未接线：不被任何生产模块导入，不改变调度执行路径，不参与模型循环。
"""
from __future__ import annotations

from .checkpoint_receipt import (CommitEvidence, emit_committed_receipt,
                                 read_commit_evidence)
from .fenced_checkpoint import FencedSqliteSaver


class ReceiptMismatch(Exception):
    """提交与上下文不一致：拒绝产生回执（宁可 fail-closed）。"""


class ReceiptedFencedSaver(FencedSqliteSaver):
    """继承 fenced saver（仍是合法 checkpointer，父类一行不改）。

    `put()` 在父类**提交成功返回之后**才产生回执；父类抛 `Fenced` 时一个回执都不会有。
    """

    def __init__(self, conn, lease_path, token, history, context, bind=None, timeout=0.5):
        super().__init__(conn, lease_path, token, timeout=timeout)
        self.history = history
        # context 既可以是固定的 RunContext，也可以是**在提交时**求值的 callable：
        # 生产执行入口在 run 开始时还拿不到 step/revision，只有把解析放到提交那一刻
        # 才不会猜。callable 返回 None 表示“无可信步骤归属”——Checkpoint 照常提交，
        # 但不产生回执、也不绑定（fail-closed）。
        self.context = context
        self.bind = bind          # 可选回调：bind(proof) -> StepStore.bind_checkpoint(...)
        self.last_proof = None
        self.last_mismatch = None   # 提交前后上下文不一致时记录“提交后看到的值”，便于审计

    def _context(self):
        context = self.context() if callable(self.context) else self.context
        return context or None

    def put(self, config, checkpoint, metadata, new_versions):
        # 1) **写前**固定权威上下文：这一步的快照决定"这次 Checkpoint 属于哪个步骤"。
        before = self._context()
        result = super().put(config, checkpoint, metadata, new_versions)      # 失败即抛，无回执
        self.last_proof = None
        if before is None:
            return result                      # 无步骤归属：提交保留，回执与绑定都不发生
        # 2) **提交后**重新解析，必须与写前一致；不一致说明期间发生了步骤切换/修订前进，
        #    此刻不允许把"属于步骤 A 的写"绑给 B —— 宁可没有回执。
        after = self._context()
        if after is None or after != before:
            self.last_mismatch = after
            return result
        self.last_proof = self.receipt_for(config, checkpoint, before)
        if self.bind is not None:
            self.bind(self.last_proof)
        return result

    def put_writes(self, *args, **kwargs):
        # 写写包不是 Checkpoint 提交，不产生回执。
        return super().put_writes(*args, **kwargs)

    def receipt_for(self, config, checkpoint, context=None):
        """用本次写入的参数构造证据：id 来自图的写入器，不接受调用方给的字符串。

        `context` 由 `put()` 传入**写前**固定的那一份，避免提交后再解析导致步骤漂移。
        """
        context = context or self._context()
        if context is None:
            raise ReceiptMismatch('receipt_context_unavailable')
        configurable = (config or {}).get('configurable') or {}
        thread_id = configurable.get('thread_id')
        checkpoint_ns = configurable.get('checkpoint_ns') or ''
        checkpoint_id = (checkpoint or {}).get('id')
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise ReceiptMismatch('receipt_field_required:thread_id')
        if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
            raise ReceiptMismatch('receipt_field_required:checkpoint_id')
        if thread_id != context.thread_id:
            raise ReceiptMismatch('receipt_context_mismatch:thread_id')
        evidence = read_commit_evidence(self.history, thread_id, checkpoint_ns, checkpoint_id)
        if not isinstance(evidence, CommitEvidence):
            raise ReceiptMismatch('receipt_source_unverified')
        return emit_committed_receipt(self.history, context, evidence)
