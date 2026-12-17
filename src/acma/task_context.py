"""任务级执行上下文：预算、取消、输出队列、GUI 观察版本都归任务所有。

阶段 2A-2a 只定义归属并登记，不改动 Console 的执行路径；等 2A-2b 才把
Console 的全局字段搬进来。先定型是为了避免后续反复改 Console 的接口。
"""
from __future__ import annotations

import queue
import threading
import time


def format_task_thread_id(conversation_id, task_id):
    """统一推理线程键的编码。执行入口和回执签发分别按各自契约校验必填字段。"""
    return f'{conversation_id}:{task_id}'


class TaskExecutionContext:
    def __init__(self, task_id: str, run_id: str | None = None, budget_seconds: int = 300):
        self.task_id = task_id
        self.run_id = run_id
        self.cancel = threading.Event()
        self.output: queue.Queue = queue.Queue()
        self.budget_seconds = budget_seconds
        self.started = time.monotonic()
        self.gui_epoch_seen: int | None = None
        # 四种结束原因分别记录：completed / budget_exhausted / cancelled / error
        self.finished_reason: str | None = None
        self.finished_at: float | None = None
        self.lock = threading.RLock()

    def remaining(self) -> float:
        return max(0.0, self.budget_seconds - (time.monotonic() - self.started))

    def expired(self) -> bool:
        return self.remaining() <= 0

    def emit(self, item) -> None:
        self.output.put(item)

    def drain(self, limit: int = 100) -> list:
        items = []
        while len(items) < limit:
            try:
                items.append(self.output.get_nowait())
            except queue.Empty:
                break
        return items

    def finish(self, reason: str) -> None:
        if reason not in {'completed', 'budget_exhausted', 'cancelled', 'error'}:
            raise ValueError('未知结束原因：' + str(reason))
        self.finished_reason = reason
        self.finished_at = time.monotonic()

    def snapshot(self) -> dict:
        return {'task_id': self.task_id, 'run_id': self.run_id,
                'remaining': round(self.remaining(), 1), 'cancelled': self.cancel.is_set(),
                'queued_output': self.output.qsize(), 'gui_epoch_seen': self.gui_epoch_seen,
                'finished_reason': self.finished_reason}


SCHEMA = '''
CREATE TABLE IF NOT EXISTS task_contexts(
  task_id TEXT NOT NULL,run_id TEXT NOT NULL,status TEXT NOT NULL,reason TEXT,
  error TEXT,budget_seconds REAL NOT NULL DEFAULT 0,used_seconds REAL NOT NULL DEFAULT 0,
  started TEXT,finished TEXT,updated TEXT NOT NULL,PRIMARY KEY(task_id,run_id));
'''


class ContextRegistry:
    def __init__(self, history=None):
        self.history = history
        self._lock = threading.RLock()
        self._contexts: dict[str, TaskExecutionContext] = {}
        if history is not None:
            with history.db() as db:
                db.executescript(SCHEMA)

    def for_task(self, task_id: str, run_id: str | None = None, budget_seconds: int = 300) -> TaskExecutionContext:
        with self._lock:
            context = self._contexts.get(task_id)
            if context is None:
                context = TaskExecutionContext(task_id, run_id, budget_seconds)
                self._contexts[task_id] = context
                self._persist(context, 'running')
            elif run_id and context.run_id != run_id:
                context.run_id = run_id
                context.started = time.monotonic()
                context.cancel.clear()
            return context

    def get(self, task_id: str) -> TaskExecutionContext | None:
        with self._lock:
            return self._contexts.get(task_id)

    def finish(self, task_id: str, reason: str = 'completed', error: str | None = None) -> None:
        """结束摘要：Context 保留（含最终原因），并把最小状态落库。"""
        with self._lock:
            context = self._contexts.get(task_id)
            if context is None:
                return
            if context.finished_reason == 'error' and reason == 'completed':
                return
            context.finish(reason)
            self._persist(context, reason, error)

    def _persist(self, context, status: str, error: str | None = None) -> None:
        """只持久化定位与生命周期字段；取消对象、输出队列、租约都不落库。"""
        if self.history is None:
            return
        from .control import now
        with self.history.db() as db:
            db.execute(
                'INSERT INTO task_contexts(task_id,run_id,status,reason,error,budget_seconds,used_seconds,'
                'started,finished,updated) VALUES(?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(task_id,run_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,'
                'error=excluded.error,used_seconds=excluded.used_seconds,finished=excluded.finished,'
                'updated=excluded.updated',
                (context.task_id, context.run_id or '', status,
                 context.finished_reason, error, float(context.budget_seconds),
                 round(context.budget_seconds - context.remaining(), 1),
                 now(), now() if context.finished_at else None, now()))

    def persisted(self, task_id: str | None = None) -> list[dict]:
        if self.history is None:
            return []
        sql = 'SELECT * FROM task_contexts'
        params = ()
        if task_id:
            sql += ' WHERE task_id=?'
            params = (task_id,)
        with self.history.db() as db:
            return [dict(row) for row in db.execute(sql + ' ORDER BY updated DESC LIMIT 50', params)]

    def drop(self, task_id: str) -> None:
        with self._lock:
            self._contexts.pop(task_id, None)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [context.snapshot() for context in self._contexts.values()]
