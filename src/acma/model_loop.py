"""SAMG-1b：唯一决策权租约（SQLite + fencing token）。

设计要点：
- 租约身份（owner_id / fencing_token）与当前目标（active_goal_id）分离：
  模型切换目标时不换主人，也不递增 token。
- 过期不等于可以抢占：过期只进入 stale，需确认旧主体已退出后才能重新授权。
- 释放/续租/改目标都必须携带有效 token；旧 token 不能操作新持有者的租约。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

LEASE_TTL = 90.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_loop_lease(
  id INTEGER PRIMARY KEY CHECK(id=1),
  instance_id TEXT, owner_id TEXT, fencing_token INTEGER NOT NULL DEFAULT 0,
  process_id INTEGER, acquired_at TEXT, heartbeat_at TEXT, expires_at REAL,
  active_goal_id TEXT, state TEXT NOT NULL DEFAULT 'free', note TEXT,
  process_started_at REAL);
INSERT OR IGNORE INTO model_loop_lease(id,fencing_token,state) VALUES(1,0,'free');
CREATE TABLE IF NOT EXISTS model_loop_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL, kind TEXT NOT NULL, data TEXT);
"""


def now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def process_alive(pid) -> bool:
    """进程存活检测。

    注意：Windows 上 os.kill(pid, 0) 会 TerminateProcess，不能用它做探活。
    这里复用 event_runtime 的实现（Windows 用 OpenProcess + GetExitCodeProcess）。
    """
    from .event_runtime import process_alive as shared
    try:
        return bool(shared(pid))
    except Exception:
        return False


def process_started_at(pid=None):
    """进程创建时间（纪元秒）。取不到时返回 None —— 不能伪造。"""
    pid = pid or os.getpid()
    try:
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([filetime_ptr] * 4)]
            kernel.GetProcessTimes.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_t = wintypes.FILETIME()
                kt = wintypes.FILETIME()
                ut = wintypes.FILETIME()
                if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t),
                                              ctypes.byref(kt), ctypes.byref(ut)):
                    return None
                stamp = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                return (stamp / 1e7) - 11644473600.0
            finally:
                kernel.CloseHandle(handle)
        stat = Path('/proc/%d/stat' % int(pid))
        if stat.exists():
            fields = stat.read_text().split()
            ticks = float(fields[21]) / os.sysconf('SC_CLK_TCK')
            return time.time() - ticks
    except Exception:
        return None
    return None


def same_process(pid, started_at):
    """pid + 创建时间都匹配才算同一进程；缺创建时间时保守处理。"""
    if not pid:
        return False
    if not process_alive(pid):
        return False
    if started_at is None:
        return None  # 未知：既不能判定同一进程，也不能判定被复用
    current = process_started_at(pid)
    if current is None:
        return None
    return abs(current - float(started_at)) < 2.0


def exited_process_evidence(pid, kernel_factory=None):
    """严格判定"该 PID 的进程已退出"。返回 'exited' / 'alive' / 'unknown'。

    仅 'exited' 可作为启动恢复依据；访问拒绝、Win32 调用失败、PID 非法一律 'unknown'。
    Windows 不使用 os.kill（会 TerminateProcess）。
    """
    if isinstance(pid, bool) or not isinstance(pid, int):
        return 'unknown'
    if pid <= 0 or pid > 0xFFFFFFFF:
        return 'unknown'
    import os as _os
    if pid == _os.getpid():
        return 'alive'
    if _os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel = (kernel_factory or (lambda: ctypes.WinDLL('kernel32',
                                                           use_last_error=True)))()
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                              ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        try:
            handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        except Exception:
            return 'unknown'
        if not handle:
            error = ctypes.get_last_error()
            return 'exited' if error == 87 else 'unknown'
        try:
            code = wintypes.DWORD()
            try:
                ok = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            except Exception:
                return 'unknown'
            if not ok:
                return 'unknown'
            return 'alive' if code.value == STILL_ACTIVE else 'exited'
        finally:
            try:
                kernel.CloseHandle(handle)
            except Exception:
                pass
    try:
        _os.kill(pid, 0)
    except ProcessLookupError:
        return 'exited'
    except Exception:
        return 'unknown'
    return 'alive'


class ModelLoopLease:
    def __init__(self, history, instance_id=None, ttl=LEASE_TTL):
        self.history = history
        self.instance_id = instance_id or ('acma-' + str(os.getpid()))
        self.ttl = ttl
        with history.db() as db:
            db.executescript(SCHEMA)
            columns = [row[1] for row in db.execute('PRAGMA table_info(model_loop_lease)')]
            if 'process_started_at' not in columns:
                db.execute('ALTER TABLE model_loop_lease ADD COLUMN process_started_at REAL')

    # ---- internal ----
    def _log(self, db, kind, data):
        db.execute('INSERT INTO model_loop_events(time,kind,data) VALUES(?,?,?)',
                   (now(), kind, json.dumps(data, ensure_ascii=False)))

    def _row(self, db):
        return dict(db.execute('SELECT * FROM model_loop_lease WHERE id=1').fetchone())

    # ---- public ----
    def status(self) -> dict:
        with self.history.db() as db:
            row = self._row(db)
        row = dict(row)
        try:
            row['expired'] = bool(row.get('expires_at')
                                  and float(row['expires_at']) <= time.time())
        except (TypeError, ValueError):
            row['expired'] = False   # 不可解析的期限一律视为"未证明过期
        row['holder_alive'] = process_alive(row.get('process_id')) if row.get('owner_id') else False
        row['fencing_token'] = int(row.get('fencing_token') or 0)
        return row

    def check(self, token) -> bool:
        """该 token 是否仍是当前有效持有者。"""
        row = self.status()
        return bool(row.get('owner_id')) and int(token or 0) == row['fencing_token'] and not row['expired']

    def acquire(self, owner_id, goal_id=None, reclaim=False) -> dict:
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db)
            alive = bool(row['owner_id']) and process_alive(row['process_id'])
            expired = bool(row['expires_at'] and row['expires_at'] <= time.time())
            if row['owner_id'] and not expired:
                db.execute('COMMIT')
                return {'acquired': False, 'reason': 'busy', 'owner_id': row['owner_id'],
                        'fencing_token': row['fencing_token']}
            if row['owner_id'] and expired:
                # 过期不自动抢占：先标 stale，等确认旧主体退出后由 reclaim 重新授权。
                if not reclaim:
                    db.execute("UPDATE model_loop_lease SET state='stale' WHERE id=1")
                    self._log(db, 'stale', {'owner_id': row['owner_id'],
                                            'fencing_token': row['fencing_token'],
                                            'process_alive': alive})
                    db.execute('COMMIT')
                    return {'acquired': False, 'reason': 'stale_requires_recovery',
                            'owner_id': row['owner_id'], 'fencing_token': row['fencing_token'],
                            'process_alive': alive}
                if alive and process_alive(row['process_id']):
                    db.execute('COMMIT')
                    return {'acquired': False, 'reason': 'old_owner_alive',
                            'owner_id': row['owner_id'], 'fencing_token': row['fencing_token']}
            token = int(row['fencing_token'] or 0) + 1
            deadline = time.time() + self.ttl
            db.execute('UPDATE model_loop_lease SET instance_id=?,owner_id=?,fencing_token=?,process_id=?,'
                       'acquired_at=?,heartbeat_at=?,expires_at=?,active_goal_id=?,state=?,note=NULL,'
                       'process_started_at=? WHERE id=1',
                       (self.instance_id, owner_id, token, os.getpid(), now(), now(), deadline,
                        goal_id, 'held', process_started_at()))
            self._log(db, 'acquired', {'owner_id': owner_id, 'fencing_token': token,
                                       'goal_id': goal_id, 'reclaimed': bool(reclaim)})
            db.execute('COMMIT')
            return {'acquired': True, 'owner_id': owner_id, 'fencing_token': token, 'expires_at': deadline}

    def heartbeat(self, token) -> dict:
        with self.history.db() as db:
            row = self._row(db)
            if int(token or 0) != int(row['fencing_token'] or 0) or not row['owner_id']:
                return {'ok': False, 'reason': 'superseded'}
            deadline = time.time() + self.ttl
            db.execute("UPDATE model_loop_lease SET heartbeat_at=?,expires_at=?,state='held' WHERE id=1",
                       (now(), deadline))
            return {'ok': True, 'expires_at': deadline}

    def set_goal(self, token, goal_id) -> dict:
        """切换目标不换主人、不递增 token。"""
        with self.history.db() as db:
            row = self._row(db)
            if int(token or 0) != int(row['fencing_token'] or 0) or not row['owner_id']:
                return {'ok': False, 'reason': 'superseded'}
            db.execute('UPDATE model_loop_lease SET active_goal_id=? WHERE id=1', (goal_id,))
            return {'ok': True, 'active_goal_id': goal_id, 'fencing_token': row['fencing_token']}

    def release(self, token) -> dict:
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db)
            if int(token or 0) != int(row['fencing_token'] or 0) or not row['owner_id']:
                self._log(db, 'release_refused', {'token': token, 'current': row['fencing_token']})
                db.execute('COMMIT')
                return {'released': False, 'reason': 'superseded'}
            db.execute("UPDATE model_loop_lease SET owner_id=NULL,process_id=NULL,expires_at=NULL,"
                       "active_goal_id=NULL,state='free',heartbeat_at=? WHERE id=1", (now(),))
            self._log(db, 'released', {'owner_id': row['owner_id'], 'fencing_token': row['fencing_token']})
            db.execute('COMMIT')
            return {'released': True}

    def recover_stale(self, runtime_probe=None, unknown_actions=0, token=None):
        """stale 安全恢复。

        判定只看证据，不看时长：
        - 旧进程已不存在，或 pid 已被别的进程复用 → 可恢复
        - 旧进程仍在，但调用方用 runtime_probe 证明旧循环已结束 → 可恢复
        - 身份或执行状态无法确认 → 保持 stale

        runtime_probe 返回 {'same_process': bool|None, 'loop_alive': bool|None, 'pending_actions': int}
        """
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db)
            if row['state'] != 'stale' or not row['owner_id']:
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'not_stale'}
            if token is not None and int(token) != int(row['fencing_token'] or 0):
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'token_mismatch'}
            if unknown_actions:
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'unknown_actions_require_reconciliation'}

            probe = runtime_probe() if callable(runtime_probe) else {}
            same = probe.get('same_process')
            if same is None and not probe:
                same = same_process(row.get('process_id'), row.get('process_started_at'))
            pid = row.get('process_id')
            alive = process_alive(pid)
            started = row.get('process_started_at')

            if alive and same is None and started is None:
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'holder_identity_unverified'}
            if alive and same:
                loop_alive = probe.get('loop_alive')
                if loop_alive is None:
                    db.execute('COMMIT')
                    return {'recovered': False, 'reason': 'same_process_loop_state_unknown'}
                if loop_alive:
                    db.execute('COMMIT')
                    return {'recovered': False, 'reason': 'loop_still_alive'}
                if probe.get('pending_actions'):
                    db.execute('COMMIT')
                    return {'recovered': False, 'reason': 'pending_actions'}
            db.execute("UPDATE model_loop_lease SET owner_id=NULL,process_id=NULL,expires_at=NULL,"
                       "active_goal_id=NULL,state='free',process_started_at=NULL WHERE id=1")
            self._log(db, 'stale_recovered', {'owner_id': row['owner_id'],
                                              'fencing_token': row['fencing_token'],
                                              'same_process': same, 'holder_alive': alive})
            db.execute('COMMIT')
            return {'recovered': True, 'previous_token': row['fencing_token']}

    def recover_on_startup(self, unknown_actions=0):
        """服务启动时的恢复入口：只处理“上一代进程”留下的 stale。

        同一进程内的循环不在这里自动回收 —— 进程还活着就必须由运行时给出证据。
        """
        if isinstance(unknown_actions, bool) or not isinstance(unknown_actions, int):
            return {'recovered': False, 'reason': 'unknown_actions_unavailable'}
        if unknown_actions != 0:
            return {'recovered': False,
                    'reason': 'unknown_actions_require_reconciliation'}
        row = self.status()
        state = row.get('state')
        if state == 'held':
            return self._recover_exited_held(unknown_actions=unknown_actions)
        if state != 'stale' or not row.get('owner_id'):
            return {'recovered': False, 'reason': 'not_stale'}
        same = same_process(row.get('process_id'), row.get('process_started_at'))
        if same is True:
            return {'recovered': False, 'reason': 'same_process_requires_runtime_proof'}
        return self.recover_stale(unknown_actions=unknown_actions)

    def _recover_exited_held(self, unknown_actions=0):
        """held 且旧世代进程已确认退出、已过期、无未知动作：单事务清为 free 并留审计。"""
        if isinstance(unknown_actions, bool) or not isinstance(unknown_actions, int):
            return {'recovered': False, 'reason': 'unknown_actions_unavailable'}
        if unknown_actions != 0:
            return {'recovered': False,
                    'reason': 'unknown_actions_require_reconciliation'}
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._row(db)
            owner = row['owner_id']
            token = row['fencing_token']
            pid = row['process_id']
            expires = row['expires_at']
            if (row['state'] != 'held' or not owner or token is None
                    or not pid or expires is None):
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'held_not_eligible'}
            import math as _math
            try:
                deadline = float(expires)
            except (TypeError, ValueError):
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'held_expiry_invalid'}
            if not _math.isfinite(deadline):
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'held_expiry_invalid'}
            if deadline > time.time():
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'held_not_expired'}
            evidence = exited_process_evidence(pid)
            if evidence != 'exited':
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'holder_%s' % evidence}
            moved = db.execute(
                "UPDATE model_loop_lease SET state='free', owner_id=NULL, process_id=NULL, "
                "process_started_at=NULL, active_goal_id=NULL, expires_at=NULL, "
                "note='recovered_exited_held' "
                "WHERE id=1 AND state='held' AND owner_id=? AND fencing_token IS ? "
                "AND process_id IS ? AND expires_at IS ?",
                (owner, token, pid, expires)).rowcount
            if moved != 1:
                db.execute('COMMIT')
                return {'recovered': False, 'reason': 'cas_conflict'}
            from datetime import datetime as _dt, timezone as _tz
            db.execute("INSERT INTO model_loop_events(time, kind, data) "
                       "VALUES(?, 'recovered_held', ?)",
                       (_dt.now(_tz.utc).isoformat(),
                        '{"pid": %s, "fencing_token": %s}' % (int(pid), int(token))))
            db.execute('COMMIT')
        return {'recovered': True, 'previous_token': int(token), 'evidence': evidence}

    def events(self, limit=20) -> list:
        """租约审计事件（原名 history 与 self.history 存储属性同名，永远取不到）。"""
        with self.history.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT time,kind,data FROM model_loop_events ORDER BY seq DESC LIMIT ?', (limit,))]


class LeaseKeeper:
    """长跑期间续租决策权；续租失败立即标记丢失，让写入 fail-closed。

    为什么需要它：租约 TTL 只有 90 秒，而一次真实任务（模型推理 + 客户机动作）
    远超这个时间。没有续租时，`FencedSqliteSaver` 会在任务中途开始拒绝写入，
    表现为"任务跑到一半 Checkpoint 全部失败"——那不是 fencing 该有的行为，
    fencing 该拒绝的是**失去决策权**的写入，不是"跑得久"的写入。

    约束：
    - 只续租，不换 token、不改 active_goal_id：执行代际只能由切换提交推进；
    - 续租失败（被接管/被释放）只记录 `lost` 原因，不尝试夺回；
    - `stop()` 幂等，且不吞掉最后一次续租结果。
    """

    def __init__(self, lease, token, interval=None, on_lost=None):
        self.lease = lease
        self.token = token
        self.interval = float(interval or max(5.0, float(getattr(lease, 'ttl', 90.0)) / 3.0))
        self.on_lost = on_lost
        self.lost = None
        self.renewals = 0
        self.last = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self.token is None:
            self.lost = 'no_authority'
            return self
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name='acma-lease-keeper')
        self._thread.start()
        return self

    def _loop(self):
        while not self._stop.wait(self.interval):
            if self.lost:
                return
            self.renew()

    def renew(self):
        try:
            verdict = self.lease.heartbeat(self.token)
        except Exception as error:
            self.lost = 'renewal_error:%s' % type(error).__name__
            self._notify()
            return {'ok': False, 'reason': self.lost}
        self.last = verdict
        if not verdict.get('ok'):
            self.lost = verdict.get('reason') or 'superseded'
            self._notify()
        else:
            self.renewals += 1
        return verdict

    def _notify(self):
        if self.on_lost is not None:
            try:
                self.on_lost(self.lost)
            except Exception:
                pass

    def alive(self):
        return self.lost is None

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        return {'renewals': self.renewals, 'lost': self.lost}

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False
