"""SAMG-3d：目标级 Checkpoint 恢复检查与环境重新观察。

原则（已裁决）：
- 最新有效 Checkpoint 优先；恢复指针只用于验证进度，不强制回滚；
- 环境 Epoch 变化 → 必须重新观察；Epoch 未变也不等于画面未变，GUI 目标仍需验证；
- Checkpoint 缺失/损坏、存在未决或 unknown 动作 → 进入复核，不自动继续；
- 目标已取消/终态 → 丢弃恢复意图；
- 恢复不等于重放未完成的工具调用。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

READY = 'ready'
NEEDS_OBSERVATION = 'needs_observation'
NEEDS_REVIEW = 'needs_review'
DISCARDED = 'discarded'

RESUMABLE_ROUTES = {'queued', 'running', 'waiting_event', 'waiting_continue', 'paused_by_user'}
# 会产生环境副作用的动作才需要"当前 Epoch 的观察"；只读观察不受门控。
GUI_KINDS = {'desktop', 'browser'}
GUI_TOOLS = {'bring_to_front', 'click', 'double_click', 'right_click', 'type_text',
             'set_value', 'press_key', 'hotkey', 'drag', 'scroll', 'move_cursor', 'launch_app'}


def _now():
    return datetime.now(timezone.utc).isoformat()


class ResumeCheck:
    def __init__(self, history, control, lease, checkpoints_path):
        self.history = history
        self.control = control
        self.lease = lease
        self.checkpoints = str(checkpoints_path)
        with history.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS goal_observations(
                  goal_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL, observed_at TEXT NOT NULL,
                  source TEXT);
            """)

    # ---- 外部接口 ----
    def evaluate(self, goal_id, token, thread_id, pointer=None):
        """判断该目标现在能否安全恢复；只读，不修改任何状态。"""
        result = {'goal_id': goal_id, 'thread_id': thread_id, 'evidence': {}}
        goal = self._goal(goal_id)
        if not goal:
            return {**result, 'state': DISCARDED, 'reason': 'goal_not_found'}
        if goal['route_state'] not in RESUMABLE_ROUTES:
            return {**result, 'state': DISCARDED, 'reason': 'goal_state:' + str(goal['route_state'])}

        lease = self.lease.status()
        if not lease.get('owner_id') or int(lease.get('fencing_token') or 0) != int(token or 0):
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'lease_invalid'}
        if lease.get('active_goal_id') not in (None, goal_id):
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'lease_holds_other_goal'}

        unknown = self._actions(goal_id, ('unknown',))
        if unknown:
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'unknown_actions_require_reconciliation',
                    'evidence': {'unknown_actions': unknown}}
        pending = self._actions(goal_id, ('queued', 'running'))
        if pending:
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'pending_actions_must_be_confirmed',
                    'evidence': {'pending_actions': pending}}

        info = self._checkpoint_info(thread_id)
        if info is None:
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'checkpoint_unavailable'}
        if info['error']:
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'checkpoint_unreadable',
                    'evidence': info}
        if not info['checkpoint_id']:
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'checkpoint_missing'}
        if info['pending_writes']:
            return {**result, 'state': NEEDS_REVIEW, 'reason': 'checkpoint_has_unfinished_writes',
                    'evidence': info}

        stale_pointer = bool(pointer and pointer.get('checkpoint_id')
                             and pointer['checkpoint_id'] != info['checkpoint_id'])
        epoch_now = self._epoch()
        pointer_epoch = (pointer or {}).get('env_epoch_at_yield')
        epoch_changed = pointer_epoch is not None and int(pointer_epoch) != int(epoch_now)
        gui_history = self._has_gui_history(goal_id)
        observed = self._observation(goal_id)

        evidence = {'checkpoint_id': info['checkpoint_id'], 'env_epoch': epoch_now,
                    'pointer_epoch': pointer_epoch, 'epoch_changed': epoch_changed,
                    'stale_pointer': stale_pointer, 'gui_history': gui_history,
                    'observed_epoch': (observed or {}).get('epoch')}
        # 已经在当前 epoch 观察过，就不再要求重复观察；否则"重新观察后可继续"永远不成立。
        observed_now = observed is not None and int(observed['epoch']) == int(epoch_now)
        evidence['observed_now'] = observed_now
        if epoch_changed and not observed_now:
            return {**result, 'state': NEEDS_OBSERVATION, 'reason': 'environment_epoch_changed',
                    'evidence': evidence,
                    'note': '使用最新 Checkpoint 继续，但必须先重新观察环境'}
        if gui_history and not observed_now:
            return {**result, 'state': NEEDS_OBSERVATION,
                    'reason': 'gui_observation_required', 'evidence': evidence,
                    'note': 'Epoch 未变也不等于画面未变；恢复前需重新确认关键界面'}
        return {**result, 'state': READY, 'reason': None, 'evidence': evidence}

    def mark_observed(self, goal_id, source='recovery'):
        """记录一次新的环境观察；这是 needs_observation 的唯一解除方式。"""
        epoch = self._epoch()
        with self.history.db() as db:
            db.execute('INSERT OR REPLACE INTO goal_observations(goal_id,epoch,observed_at,source) '
                       'VALUES(?,?,?,?)', (goal_id, epoch, _now(), source))
        return {'goal_id': goal_id, 'epoch': epoch}

    def allow_action(self, goal_id, spec):
        """执行层动作门：GUI 类动作必须建立在当前 Epoch 的观察之上。"""
        spec = spec or {}
        if spec.get('kind') not in GUI_KINDS and spec.get('tool') not in GUI_TOOLS:
            return {'ok': True}
        observed = self._observation(goal_id)
        epoch = self._epoch()
        # 只有"曾经让出/被恢复过"的目标才需要观察门：全新目标没有过期认知可言。
        pointer = self._pointer(goal_id)
        if pointer is None and observed is None:
            return {'ok': True}
        if not observed:
            return {'ok': False, 'reason': 'needs_observation'}
        if int(observed['epoch']) != int(epoch):
            return {'ok': False, 'reason': 'stale_observation',
                    'observed_epoch': observed['epoch'], 'epoch': epoch}
        return {'ok': True}

    # ---- 内部 ----
    def _goal(self, goal_id):
        with self.history.db() as db:
            row = db.execute('SELECT t.id, t.workspace, r.state AS route_state FROM tasks t '
                             'LEFT JOIN task_routes r ON r.task_id=t.id WHERE t.id=?',
                             (goal_id,)).fetchone()
        return dict(row) if row else None

    def _actions(self, goal_id, states):
        if self.control is None:
            return 0
        marks = ','.join('?' for _ in states)
        try:
            with self.control.db() as db:
                return db.execute(f'SELECT COUNT(*) FROM actions WHERE task_id=? AND state IN ({marks})',
                                  (goal_id, *states)).fetchone()[0]
        except Exception:
            return 0

    def _has_gui_history(self, goal_id):
        if self.control is None:
            return False
        try:
            with self.control.db() as db:
                row = db.execute("SELECT COUNT(*) FROM actions WHERE task_id=? AND state='succeeded'",
                                 (goal_id,)).fetchone()[0]
            return row > 0
        except Exception:
            return False

    def _pointer(self, goal_id):
        try:
            with self.history.db() as db:
                row = db.execute('SELECT payload FROM orchestration_state WHERE id=1').fetchone()
            pointers = json.loads(row['payload']).get('resume_pointers') or {}
            return pointers.get(goal_id)
        except Exception:
            return None

    def _observation(self, goal_id):
        with self.history.db() as db:
            row = db.execute('SELECT epoch,observed_at FROM goal_observations WHERE goal_id=?',
                             (goal_id,)).fetchone()
        return dict(row) if row else None

    def _epoch(self):
        try:
            with self.history.db() as db:
                row = db.execute('SELECT payload FROM orchestration_state WHERE id=1').fetchone()
            return int(json.loads(row['payload']).get('environment_epoch') or 0)
        except Exception:
            return 0

    def _checkpoint_info(self, thread_id):
        """读取该线程最新 Checkpoint 与其未完成写入（只读）。"""
        if not thread_id:
            return None
        if not os.path.exists(self.checkpoints):
            return {'checkpoint_id': None, 'pending_writes': 0, 'error': None}
        try:
            conn = sqlite3.connect(self.checkpoints, timeout=1.0)
        except Exception as error:
            return {'checkpoint_id': None, 'pending_writes': 0, 'error': str(error)}
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute('SELECT checkpoint_id FROM checkpoints WHERE thread_id=? '
                               'ORDER BY rowid DESC LIMIT 1', (thread_id,)).fetchone()
            pending = 0
            if row:
                pending = conn.execute('SELECT COUNT(*) FROM writes WHERE thread_id=? AND checkpoint_id=?',
                                        (thread_id, row['checkpoint_id'])).fetchone()[0]
            return {'checkpoint_id': row['checkpoint_id'] if row else None,
                    'pending_writes': pending, 'error': None}
        except Exception as error:
            message = str(error).lower()
            if 'no such table' in message:
                return {'checkpoint_id': None, 'pending_writes': 0, 'error': None}
            return {'checkpoint_id': None, 'pending_writes': 0, 'error': str(error)}
        finally:
            conn.close()
