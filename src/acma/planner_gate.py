"""SAMG-4b 规划准入（进程内最小共享闸门）。

问题：适配器"调用前二次 guard"仍允许 arm 发生在 guard 与 SDK invoke 之间，不能称互斥。

做法（最小、可验证）：
- 进程内**单槽登记**：planner 在真正发起前 `try_enter()` 原子登记"在途"，`finally` 释放；
- **正式 arm 路径**（`Console.start_acceptance` / `Console.acceptance_resume`）在同一闸门检查：
  已有在途规划 ⇒ **明确拒绝本次 arm**（返回 refused），不等待、不排队、不重放；
- 网络等待期间**不持有** Console/GUI 锁：闸门只包裹"发起 → 返回"的调用点，
  不进入 `Console.lock`/`maintenance_lock`；
- 关闭 / 异常 / 未知结果：`leave()` 在 finally 执行；未知结果按既有作业栅栏处理
  （`abandoned/outcome_unknown`，不重放）。
"""
from __future__ import annotations

import threading


class PlannerGate:
    """单把短锁保护两个登记项：planner 在途 + arm 预留。

    语义：
    - `begin_arm()` 在**没有 planner 在途、且没有其它 arm 预留**时成功，持有直到
      `end_arm()`（arm 成功落账或失败回滚都在 finally 释放）；
    - `try_enter()` 在**没有任何 arm 预留**时成功；两者互斥 ⇒ 不会同时准入；
    - 登记本身不跨网络持锁：`begin_arm` 只占位，真正 open 在锁外执行。
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._inflight = None          # token（例如 worker_id）
        self._arm = None               # arm 预留 token
        self._refusals = 0

    def begin_arm(self, token):
        with self._lock:
            if self._arm is not None or self._inflight is not None:
                self._refusals += 1
                return False
            self._arm = token
            return True

    def end_arm(self, token=None):
        with self._lock:
            if token is None or self._arm == token:
                self._arm = None

    def arm_held(self):
        with self._lock:
            return self._arm

    def try_enter(self, token):
        with self._lock:
            if self._inflight is not None or self._arm is not None:
                return False
            self._inflight = token
            return True

    def leave(self, token=None):
        with self._lock:
            if token is None or self._inflight == token:
                self._inflight = None

    def inflight(self):
        with self._lock:
            return self._inflight

    def busy(self):
        return self.inflight() is not None

    def refuse(self):
        with self._lock:
            self._refusals += 1

    def state(self):
        with self._lock:
            return {'inflight': self._inflight, 'arm': self._arm,
                    'refusals': self._refusals}


GATE = PlannerGate()


def planner_inflight():
    return GATE.busy()


def refuse_arm_if_planner_busy():
    """arm 前调用：在途规划存在则拒绝本次 arm（返回原因字符串，否则 None）。"""
    if GATE.busy():
        GATE.refuse()
        return 'planner_inflight'
    return None


class ArmReservation:
    """arm 路径的上下文管理器：拿不到预留就抛错；finally 必释放。"""

    def __init__(self, token):
        self.token = token
        self.ok = False

    def __enter__(self):
        self.ok = GATE.begin_arm(self.token)
        if not self.ok:
            raise RuntimeError('planner_inflight_or_arm_in_progress')
        return self

    def __exit__(self, *exc):
        GATE.end_arm(self.token)
        return False


def arm_reservation(token):
    return ArmReservation(token)
