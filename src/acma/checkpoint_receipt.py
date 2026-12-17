"""SAMG-4b 第 1 项（可信版）：只有**本次已提交**的 Checkpoint 才产生回执。

上一版的缺陷（e26 复核）：`emit_checkpoint_write` 接受调用方字段，"账本里有五元组"
并不能证明本次 saver 真的提交了当前 run 的 Checkpoint。本版把证据来源改成两段：

1. **提交事实**来自 saver 的这次写入本身：`put()` 返回后，用 `config.configurable`
   的 `thread_id`/`checkpoint_ns` 与 `checkpoint['id']`（图写入器生成的 id，不是调用方
   给的字符串）去 Checkpoint 库里**只读**核对那一行确实存在 —— `CommitEvidence`。
2. **运行上下文**（goal/run/step/计划代次/fencing token）来自 `RunContext`，在 run 开始时
   绑定；回执不接受逐次传入的 goal/run/step。

其余边界不变：
- 只写 `events` 一行；不碰 `scheduler_*`、`task_runs`，无 `UPDATE/DELETE`；
- 两个库（`checkpoints.sqlite3` 与账本）**不是一个事务**：顺序固定为"先提交 Checkpoint，
  再写回执"，回执失败就**不绑定**（fail-closed），重试按 `receipt_key` 幂等；
- 未被任何生产模块导入；不参与调度执行路径。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .task_context import format_task_thread_id

CHECKPOINT_WRITE_KIND = 'checkpoint_write'
FIELDS = ('goal_id', 'step_id', 'checkpoint_id', 'run_id', 'thread_id')


def now():
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RunContext:
    """run 开始时就确定的上下文；回执不得逐次接受这些值。"""
    goal_id: str
    run_id: str
    step_id: str
    plan_revision: int
    fencing_token: int
    thread_id: str


@dataclass(frozen=True)
class CommitEvidence:
    """一次**已提交**写的证据：线程/namespace/Checkpoint id + 核对方式。"""
    thread_id: str
    checkpoint_ns: str
    checkpoint_id: str
    verified_via: str


def context_for(history, goal_id, run_id, step_id, plan_revision, fencing_token):
    return RunContext(goal_id=goal_id, run_id=run_id, step_id=step_id,
                      plan_revision=int(plan_revision), fencing_token=int(fencing_token),
                      thread_id=format_task_thread_id(history.conversation_id, goal_id))


def checkpoint_store_path(history):
    directory = getattr(history, 'directory', None)
    return str(Path(directory) / 'checkpoints.sqlite3') if directory else None


def read_commit_evidence(history, thread_id, checkpoint_ns, checkpoint_id):
    """只读核对 Checkpoint 库里**确实有**这一行；读不到就拒绝，绝不猜。"""
    path = checkpoint_store_path(history)
    if not path or not Path(path).exists():
        raise ValueError('receipt_source_unavailable:checkpoint_store')
    conn = None
    try:
        conn = sqlite3.connect('file:%s?mode=ro' % str(path).replace('\\', '/'), uri=True, timeout=1.0)
        row = conn.execute(
            'SELECT 1 FROM checkpoints WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?',
            (thread_id, checkpoint_ns or '', checkpoint_id)).fetchone()
    except sqlite3.Error as error:
        if 'no such table' in str(error).lower():
            raise ValueError('receipt_source_unverified:checkpoint_row_missing')
        raise ValueError('receipt_source_unavailable:%s' % type(error).__name__)
    finally:
        if conn is not None:
            conn.close()
    if not row:
        raise ValueError('receipt_source_unverified:checkpoint_row_missing')
    return CommitEvidence(thread_id=thread_id, checkpoint_ns=checkpoint_ns or '',
                          checkpoint_id=checkpoint_id,
                          verified_via='checkpoints.sqlite3:row')


def receipt_key(context, evidence):
    return (context.goal_id, context.run_id, context.step_id,
            evidence.checkpoint_id, evidence.checkpoint_ns)


def _payload(context, evidence):
    return {'goal_id': context.goal_id, 'step_id': context.step_id,
            'checkpoint_id': evidence.checkpoint_id, 'run_id': context.run_id,
            'thread_id': evidence.thread_id, 'checkpoint_ns': evidence.checkpoint_ns,
            'plan_revision': int(context.plan_revision),
            'fencing_token': int(context.fencing_token)}


def _existing_receipt(history, context, evidence):
    """幂等：同一 (goal,run,step,checkpoint,ns) 已有回执就复用，不写第二行。"""
    wanted = _payload(context, evidence)
    with history.db() as db:
        rows = db.execute("SELECT seq,task_id,kind,data FROM events WHERE kind=? AND task_id=? "
                          "ORDER BY seq", (CHECKPOINT_WRITE_KIND, context.goal_id)).fetchall()
    for row in rows:
        try:
            stored = json.loads(row['data'] or '{}')
        except ValueError:
            continue
        if all(stored.get(key) == value for key, value in wanted.items()):
            return {**wanted, 'event_seq': int(row['seq']), 'reused': True}
    return None


def emit_committed_receipt(history, context, evidence):
    """为一次**已提交**的写产生回执；重复调用幂等，返回可直接作为 `proof` 的字典。"""
    if not isinstance(evidence, CommitEvidence):
        raise ValueError('receipt_field_required:commit_evidence')
    if evidence.verified_via != 'checkpoints.sqlite3:row':
        raise ValueError('receipt_source_unverified:unverified_evidence')
    if evidence.thread_id != context.thread_id:
        raise ValueError('receipt_context_mismatch:thread_id')
    for name in FIELDS:
        value = _payload(context, evidence).get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError('receipt_field_required:%s' % name)
    existing = _existing_receipt(history, context, evidence)
    if existing:
        return existing
    payload = _payload(context, evidence)
    with history.db() as db:
        sequence = db.execute(
            'INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
            (context.goal_id, now(), CHECKPOINT_WRITE_KIND,
             json.dumps(payload, ensure_ascii=False))).lastrowid
    return {**payload, 'event_seq': int(sequence), 'reused': False}


def verify_receipt(history, proof, goal_id, step_id, checkpoint_id, run_id, thread_id=None):
    """只读核对一张回执（供诊断与测试；与 `StepStore._binding_proof_problem` 同语义）。"""
    if not isinstance(proof, dict):
        return 'checkpoint_binding_source_unavailable'
    try:
        sequence = int(proof.get('event_seq'))
    except (TypeError, ValueError):
        return 'checkpoint_binding_source_unavailable'
    expected = {'goal_id': goal_id, 'step_id': step_id, 'checkpoint_id': checkpoint_id,
                'run_id': run_id,
                'thread_id': thread_id or format_task_thread_id(history.conversation_id, goal_id)}
    for key, value in expected.items():
        if proof.get(key) != value:
            return 'checkpoint_binding_proof_mismatch:%s' % key
    with history.db() as db:
        row = db.execute('SELECT task_id,kind,data FROM events WHERE seq=?', (sequence,)).fetchone()
    if not row:
        return 'checkpoint_binding_receipt_missing'
    if row['task_id'] != goal_id or row['kind'] != CHECKPOINT_WRITE_KIND:
        return 'checkpoint_binding_receipt_invalid'
    try:
        payload = json.loads(row['data'] or '{}')
    except ValueError:
        return 'checkpoint_binding_receipt_invalid'
    for key, value in expected.items():
        if payload.get(key) != value:
            return 'checkpoint_binding_receipt_mismatch:%s' % key
    return None
