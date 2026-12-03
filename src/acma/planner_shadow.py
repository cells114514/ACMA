"""SAMG-4b 影子模式（默认关闭、单槽、仅 stub adapter）。

边界：
- **默认 off**：`Console.start()` 只有在设置 `candidate_planner_shadow` 为真时才创建；
- **单槽**：一个后台线程、一个在途任务，慢 planner 只会占满槽位，不会堆积；
- **无注入不派发**：没有 adapter 时 `tick()` 直接返回 `no_adapter`（零 planner 调用）；
- **不排序、不 GUI**：只把候选与可重排信号写进 `candidate_*` 表；
- `stop()` 会置停止位并等在途结束；停止后不再发布迟到候选（由 claim 栅栏 + `_publish` 守卫保证）；
- `state()` 只报脱敏计数与状态，不暴露目标正文。
"""
from __future__ import annotations

import threading
import time

SHADOW_SETTING = 'candidate_planner_shadow'
ADAPTER_SETTING = 'candidate_planner_adapter'
SHADOW_INTERVAL = 0.5


class ShadowPlanner:
    def __init__(self, history, planner=None, interval=SHADOW_INTERVAL, worker_id=None,
                 guard=None):
        from .candidate_planner import CandidatePlanner
        self.history = history
        self.enabled = False
        self.adapter = planner                      # 没有注入 ⇒ 永不调用
        self.interval = float(interval)
        self.worker = CandidatePlanner(history, self._call_adapter,
                                       worker_id=worker_id or 'shadow',
                                       lease_seconds=30.0)
        self._stop = threading.Event()
        self._thread = None
        self.guard = guard            # 返回 True ⇒ 本轮不发起（例如验收 active）
        self.blocked = 0
        self.ticks = 0
        self.published = 0
        self.last = None

    # ---- 适配器 ----
    def _call_adapter(self, context):
        if self.adapter is None:
            raise RuntimeError('shadow_no_adapter')
        return self.adapter(context)

    # ---- 生命周期 ----
    def start(self):
        if self._thread is not None:
            return False
        self.enabled = True
        self.worker.active = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name='acma-shadow-planner',
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=5.0):
        self.enabled = False
        self._stop.set()
        self.worker.active = False          # 停止后不再领取新作业
        # 停止后在途作业一律作废：迟到的候选不允许落库
        try:
            self.worker.cancel_running(self.worker.worker_id)
        except Exception:
            pass
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as error:
                self.last = 'error:%s' % type(error).__name__
            self._stop.wait(self.interval)

    # ---- 一次影子 tick ----
    def tick(self):
        self.ticks += 1
        if self.guard is not None:
            try:
                blocked = bool(self.guard())
            except Exception:
                blocked = True
            if blocked:
                self.blocked += 1
                self.last = 'blocked'
                return {'status': 'blocked'}
        self.worker.scan_new_goals()
        self.worker.scan_rerank()
        if self.adapter is None:
            self.last = 'no_adapter'
            return {'status': 'no_adapter'}
        result = self.worker.run_once()
        if result.get('status') == 'done' and result.get('applied'):
            self.published += 1
        self.last = result.get('status')
        return result

    # ---- 脱敏状态 ----
    def state(self):
        worker_state = self.worker.state()
        return {'enabled': self.enabled,
                'running': bool(self._thread and self._thread.is_alive()),
                'adapter': 'stub' if self.adapter is not None else None,
                'ticks': self.ticks,
                'blocked': self.blocked,
                'published': self.published,
                'last': self.last,
                'jobs': worker_state['jobs'],
                'plans': worker_state['plans'],
                'failures': len(worker_state['failures'])}


def _adapter_enabled(history):
    try:
        value = history.setting(ADAPTER_SETTING)
    except Exception:
        return False
    if isinstance(value, dict):
        value = value.get('value')
    return bool(value)


def shadow_enabled(history):
    try:
        value = history.setting(SHADOW_SETTING)
    except Exception:
        return False
    if isinstance(value, dict):
        value = value.get('value')
    return bool(value)


def attach_shadow(console, planner=None, factory=None):
    """Console 生命周期钩子：默认 off 时**什么都不创建**。"""
    if not shadow_enabled(console.history):
        return None
    if planner is None:
        # 未显式注入时按设置决定是否用**真实 provider 入口**构建次级模型
        if _adapter_enabled(console.history):
            from .planner_adapter import build_model_adapter
            planner = build_model_adapter(console.history, factory=factory)
    def guard():
        acceptance = getattr(console, 'acceptance', None)
        if acceptance is None:
            return False
        try:
            return bool(acceptance.status().get('active'))
        except Exception:
            return True
    shadow = ShadowPlanner(console.history, planner, guard=guard)
    shadow.start()
    console.shadow_planner = shadow
    return shadow


def detach_shadow(console):
    shadow = getattr(console, 'shadow_planner', None)
    if shadow is None:
        return True
    stopped = shadow.stop()
    console.shadow_planner = None
    return stopped


__all__ = ['ShadowPlanner', 'attach_shadow', 'detach_shadow', 'shadow_enabled',
           'SHADOW_SETTING']
