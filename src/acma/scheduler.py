"""多任务执行骨架：每任务独立执行体 + 共享调度 + 并发认领 + GUI 仲裁。

边界（阶段 2A）：
- 只负责“谁来跑、能不能跑、跑到哪一步”，不改变 deep_agent 的推理逻辑；
- 认领仍走 event_runtime.claim() 的 SQLite 事务，一次只交出唯一事件；
- GUI 使用权由 ResourceManager 单独仲裁，执行体在到达操作边界时才申请；
- 控制器 paused 是全局门：可以入队，不启动新的真实执行。
"""
from __future__ import annotations

import threading
import time
import uuid

# SAMG：默认只允许一个 Agent 决策循环；后台确定性任务不受此限制。
DEFAULT_MAX_PARALLEL = 1
HARD_CAP = 3


def parallel_limit(store, default: int = DEFAULT_MAX_PARALLEL) -> int:
    """并行上限是配置项，不写死在代码里。"""
    try:
        with store.db() as db:
            row = db.execute("SELECT value FROM settings WHERE key='max_parallel'").fetchone()
        value = int(row[0]) if row else default
    except Exception:
        value = default
    return max(1, min(HARD_CAP, value))


class Slot:
    def __init__(self, task_id: str, event_id: str, owner: str):
        self.task_id = task_id
        self.event_id = event_id
        self.owner = owner
        self.thread: threading.Thread | None = None
        self.state = 'starting'
        self.started = time.time()
        self.error = None
        self.cancelled = threading.Event()

    def snapshot(self) -> dict:
        return {'task_id': self.task_id, 'event_id': self.event_id, 'owner': self.owner,
                'state': self.state, 'started': self.started, 'error': self.error}


class ParallelPool:
    """共享调度器：最多 max_parallel 个执行体，各自持有独立任务上下文。"""

    def __init__(self, runtime, control_mode, runner, store=None, max_parallel: int | None = None):
        self.runtime = runtime
        self.control = control_mode
        self.runner = runner
        self.store = store
        self.max_parallel = max_parallel or (parallel_limit(store) if store is not None else DEFAULT_MAX_PARALLEL)
        self.owner = 'pool-' + uuid.uuid4().hex[:12]
        self._lock = threading.RLock()
        self._slots: dict[str, Slot] = {}

    # ---- 观察 ----
    def running(self) -> list[dict]:
        with self._lock:
            return [slot.snapshot() for slot in self._slots.values()]

    def capacity(self) -> int:
        with self._lock:
            return max(0, self.max_parallel - len(self._slots))

    # ---- 调度 ----
    def tick(self) -> list[dict]:
        """认领并启动，直到满员；认领与占位在同一个锁内完成，避免并发超额。"""
        started = []
        if self.control.mode() != 'running':
            return started
        while True:
            with self._lock:
                if len(self._slots) >= self.max_parallel:
                    break
                event = self.runtime.claim(self.owner)
                if not event:
                    break
                slot = Slot(event['task_id'], event['id'], self.owner)
                slot.state = 'running'
                self._slots[slot.task_id] = slot
            thread = threading.Thread(target=self._run, args=(slot, event), daemon=True,
                                      name='acma-pool-' + slot.task_id[-8:])
            slot.thread = thread
            started.append(slot.snapshot())
            thread.start()
        return started

    def _run(self, slot: Slot, event: dict) -> None:
        try:
            result = self.runner(slot, event)
            slot.state = 'done'
            if isinstance(result, dict) and result.get('error'):
                slot.error = str(result['error'])[:400]
        except Exception as error:  # 一个任务失败不能带走其他任务
            slot.state = 'failed'
            slot.error = f'{error.__class__.__name__}: {error}'[:400]
        finally:
            with self._lock:
                self._slots.pop(slot.task_id, None)

    # ---- 取消 ----
    def cancel(self, task_id: str) -> bool:
        with self._lock:
            slot = self._slots.get(task_id)
        if not slot:
            return False
        slot.cancelled.set()
        slot.state = 'cancelling'
        return True

    def shutdown(self) -> None:
        with self._lock:
            slots = list(self._slots.values())
        for slot in slots:
            slot.cancelled.set()
