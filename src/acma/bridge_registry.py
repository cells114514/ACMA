"""多 Bridge 注册表：谁在运行、谁被预留、旧接口能否无歧义定位。

设计约束（阶段 2A-2a）：
- 先预留槽位再认领事件，避免同一任务被并发启动两次，也避免启动失败后永久占位；
- `sole()` 只在恰好一个运行任务时返回 Bridge，0 个返回 None，2 个及以上返回 None 并由
  `ambiguous()` 让调用方显式报 ambiguous_task，而不是把“多个任务”误判成“没有任务”；
- 注册表只做路由，不持有模型会话、预算或输出队列（那些属于 TaskExecutionContext）。
"""
from __future__ import annotations

import threading


class BridgeRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._bridges: dict[str, object] = {}
        self._reserved: dict[str, str] = {}

    # ---- 预留 ----
    def reserve(self, task_id: str, event_id: str = '') -> bool:
        """占用一个任务槽位；已被预留或已有 Bridge 时返回 False。"""
        with self._lock:
            if task_id in self._reserved or task_id in self._bridges:
                return False
            self._reserved[task_id] = event_id
            return True

    def release(self, task_id: str) -> bool:
        with self._lock:
            return self._reserved.pop(task_id, None) is not None

    def reservations(self) -> list[str]:
        with self._lock:
            return sorted(self._reserved)

    # ---- 注册 ----
    def adopt(self, bridge) -> None:
        with self._lock:
            # 旧接口可能塞入任意“忙碌”哨兵对象；没有 task_id 时用合成键登记，
            # 仍然计为一个任务，从而让 active / ambiguous 的语义保持一致。
            task_id = getattr(bridge, 'task_id', None) or 'legacy:' + str(id(bridge))
            existing = self._bridges.get(task_id)
            if existing is not None and existing is not bridge:
                raise ValueError('同一任务不能注册两个 Bridge：' + str(task_id))
            self._bridges[task_id] = bridge
            self._reserved.pop(task_id, None)

    def discard(self, bridge) -> bool:
        with self._lock:
            task_id = getattr(bridge, 'task_id', None)
            if task_id and self._bridges.get(task_id) is bridge:
                del self._bridges[task_id]
                return True
            return False

    def remove(self, task_id: str) -> bool:
        with self._lock:
            return self._bridges.pop(task_id, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._bridges.clear()

    # ---- 查询 ----
    def get(self, task_id: str):
        with self._lock:
            return self._bridges.get(task_id)

    def count(self) -> int:
        with self._lock:
            return len(self._bridges)

    def tasks(self) -> list[str]:
        with self._lock:
            return sorted(self._bridges)

    def sole(self):
        """0 个 → None；1 个 → 该 Bridge；2 个及以上 → None（调用方须用 ambiguous 判定）。"""
        with self._lock:
            if len(self._bridges) != 1:
                return None
            return next(iter(self._bridges.values()))

    def ambiguous(self) -> bool:
        with self._lock:
            return len(self._bridges) > 1

    def snapshot(self) -> list[dict]:
        with self._lock:
            items = []
            for task_id, bridge in self._bridges.items():
                items.append({'task_id': task_id,
                              'run_id': getattr(bridge, 'run_id', None),
                              'finished': bool(getattr(bridge, 'finished', False)),
                              'reserved': task_id in self._reserved})
            return items
