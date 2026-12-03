"""SAMG-4：用户补充（权威写）与候选采纳的**线性化边界**。

单一进程内 RLock，两个写侧共用：
- `EventRuntime.amend`（`console.submit(supplement=True)` 与 `route_message` 转发都走它）；
- `adoption.adopt_into_run`（决定 + 意图登记 + 内部 create_plan 调用）。

锁顺序（唯一合法方向）：bridge.lock → write_gate → history 短事务。`ToolBridge.call`
持有 `self.lock` 后可能经 route_message → amend 再取 write_gate，因此采纳侧必须
先取 bridge.lock 再取闸门，否则 ABBA。
反向获取（例如持 history 写锁再调 ToolBridge）会死锁，禁止。
闸门只包"决定 + 调用"，不包任何网络/等待。
"""
import threading

GATE = threading.RLock()


class write_gate:
    def __enter__(self):
        GATE.acquire()
        return GATE

    def __exit__(self, *exc):
        GATE.release()
        return False
