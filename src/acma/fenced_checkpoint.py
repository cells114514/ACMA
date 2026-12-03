"""SAMG-1c1：事务级 Checkpoint fencing（方案 A：ATTACH + BEGIN IMMEDIATE）。

本轮（SAMG-3e 前置修正）修掉的三个真实缺口：

1. **冷初始化会结束受保护事务**：上游 `SqliteSaver.cursor()` 在每次写入前调用
   `self.setup()`，而 `setup()` 用 `executescript()` 建表——Python 的 `executescript`
   会先隐式 COMMIT。于是"BEGIN IMMEDIATE → 校验租约 → 写入"变成
   "BEGIN → 建表(隐式提交) → 无事务写入"，fencing 窗口在原样敞开。
   修法：建表只在事务外做（构造期 + 每次 BEGIN 之前），`cursor()` 不再调用 setup，
   也不再由上游 `cursor()` 提交我们的写事务。
2. **提交前不再核对**：旧实现校验一次就交给上游，写入后再也看不出代际变化。
   修法：写入成功后在同一事务内用 `lease_db`（已被本事务持写锁）复核一次，
   然后由 fencing 自己 COMMIT；任何一步失败都 ROLLBACK。
3. **模糊的"租约读不到"**：旧实现把读不到租约当成"token 不匹配"，语义上不可区分。
   修法：显式区分 `lease_unreadable`（库/表缺失、ATTACH 失败）与 `lease_superseded`
   / `lease_expired`，前者同样拒绝写入，但证据不同。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager

from langgraph.checkpoint.sqlite import SqliteSaver

LEASE_TABLE = 'model_loop_lease'


def _enter_write_transaction(conn, attempts=5):
    """进入 BEGIN IMMEDIATE（不在事务中时才开；失败重试）。

    与旧实现的差别：发现残留事务时 **回滚** 而不是提交——残留事务可能正是上一次
    fencing 的中断产物，提交它等于替一个未复核的写入背书。
    """
    for attempt in range(attempts):
        try:
            if conn.in_transaction:
                conn.rollback()
        except Exception:
            pass
        try:
            conn.isolation_level = None
            conn.execute('BEGIN IMMEDIATE')
            return True
        except Exception:
            try:
                conn.execute('ROLLBACK')
            except Exception:
                pass
            time.sleep(0.005 * (attempt + 1))
    return False


def _read_lease_row(lease_path, rounds=3):
    """用独立连接读取租约行（每次短连接，读完立即关闭）。

    为什么不复用写连接：写连接的事务快照可能早于租约写入，实测约 2% 概率读到空行
    （scripts/diagnose_fenced_read.py 有证据）。独立连接每次都是新快照，读到的一定是
    已提交状态；写连接仍然持 BEGIN IMMEDIATE，负责挡住"校验后被换租约"的窗口。
    """
    row = None
    for _ in range(max(1, rounds)):
        conn = None
        try:
            conn = sqlite3.connect(str(lease_path), timeout=1.0)
            row = conn.execute(
                'SELECT owner_id,fencing_token,state,expires_at FROM ' + LEASE_TABLE).fetchone()
        except Exception:
            row = None
        finally:
            if conn is not None:
                conn.close()
        if row is not None:
            return row
    return row


class Fenced(Exception):
    """决策权失效或无法证明决策权，Checkpoint 写入被拒绝。

    `reason` 是机器可读分类：lease_unreadable / lease_superseded / lease_expired /
    transaction_lost / storage_unprepared / no_authority。
    """

    def __init__(self, message, reason='lease_superseded'):
        super().__init__(message)
        self.reason = reason


class FencedSqliteSaver(SqliteSaver):
    def __init__(self, conn, lease_path, token, timeout=0.5):
        conn.isolation_level = None  # 需要显式 BEGIN IMMEDIATE
        super().__init__(conn)
        self.lease_path = str(lease_path)
        self.fencing_token = token
        try:
            conn.execute('ATTACH DATABASE ? AS lease_db', (self.lease_path,))
        except sqlite3.OperationalError as error:
            if 'already' not in str(error).lower():
                raise
        self.conn.execute('PRAGMA lease_db.busy_timeout = %d' % int(timeout * 1000))
        # 同一连接上的并发写入必须串行：SQLite 的连接级事务是全局的，
        # 两个线程同时 BEGIN 会让后一个把前一个回滚掉（复核时就表现为"事务不见了"）。
        self._fence_lock = threading.RLock()
        self._prepare_storage()

    # ---- 存储准备（必须在事务外） ----
    def _prepare_storage(self):
        """建表 + 迁移只在事务外执行；事务内建表等于放掉写锁。"""
        if self.is_setup:
            return
        if self.conn.in_transaction:
            self._safe_rollback()
        SqliteSaver.setup(self)

    def setup(self):
        """公开入口的 setup 同样不能落在事务里。"""
        if self.conn.in_transaction:
            raise Fenced('setup 会在事务内隐式提交，拒绝执行', 'storage_unprepared')
        return self._prepare_storage()

    def delete_thread(self, thread_id):
        """删除线程历史是破坏性写入，同样要有效决策权（且要真正提交）。"""
        return self._fenced(lambda: SqliteSaver.delete_thread(self, thread_id))

    @contextmanager
    def cursor(self, transaction: bool = True):
        """替代上游 cursor：不建表、不提交。

        上游实现的两个副作用都会破坏 fencing：`setup()` 的 executescript 隐式提交，
        以及 `finally: conn.commit()` 替调用方提交。这里把提交权收回给 `_fenced`。
        """
        with self.lock:
            if not self.is_setup:
                if self.conn.in_transaction:
                    raise Fenced('冷初始化会隐式提交并放掉写事务，拒绝在 fencing 窗口内建表',
                                 'storage_unprepared')
                self._prepare_storage()
            cur = self.conn.cursor()
            try:
                yield cur
            finally:
                cur.close()

    # ---- fencing ----
    def _lease_problem(self):
        """事务内复核租约（lease_db 已被本事务持写锁，读到即最终状态）。"""
        try:
            row = self.conn.execute(
                'SELECT owner_id,fencing_token,state,expires_at FROM lease_db.' + LEASE_TABLE
            ).fetchone()
        except sqlite3.Error as error:
            return ('租约库不可读：%s' % error, 'lease_unreadable')
        if row is None:
            return ('租约行缺失，无法证明决策权', 'lease_unreadable')
        owner, token, _state, expires = row[0], row[1], row[2], row[3]
        if not owner:
            return ('租约无持有者 owner=%s token=%s' % (owner, token), 'lease_superseded')
        if int(token or 0) != int(self.fencing_token or 0):
            return ('决策权已失效：owner=%s token=%s' % (owner, token), 'lease_superseded')
        if expires is not None and float(expires) <= time.time():
            return ('租约已过期：owner=%s token=%s' % (owner, token), 'lease_expired')
        return None

    def _begin_and_verify(self):
        if self.fencing_token is None:
            raise Fenced('缺少决策权 token，拒绝写入 Checkpoint', 'no_authority')
        self._prepare_storage()          # 建表在 BEGIN 之前
        if not _enter_write_transaction(self.conn):
            raise Fenced('无法获得写入事务', 'transaction_lost')
        if not self.conn.in_transaction:
            raise Fenced('BEGIN IMMEDIATE 后事务不存在', 'transaction_lost')
        problem = self._lease_problem()
        if problem:
            self._safe_rollback()
            raise Fenced(problem[0], problem[1])

    def _safe_rollback(self):
        try:
            self.conn.execute('ROLLBACK')
        except Exception:
            pass  # 事务可能已被关闭；拒绝语义不变

    def _fenced(self, write):
        with self._fence_lock:
            self._begin_and_verify()
            try:
                result = write()
                if not self.conn.in_transaction:
                    # 事务在写入期间被隐式结束：这次写入没有 fencing 保护，不能承认。
                    raise Fenced('写入期间事务被隐式提交，写入不可信', 'transaction_lost')
                problem = self._lease_problem()
                if problem:
                    raise Fenced(problem[0], problem[1])
                self.conn.execute('COMMIT')
            except Fenced:
                self._safe_rollback()
                raise
            except Exception:
                self._safe_rollback()
                raise
            return result

    # ---- checkpoint API ----
    def put(self, config, checkpoint, metadata, new_versions):
        return self._fenced(lambda: SqliteSaver.put(self, config, checkpoint, metadata,
                                                    new_versions))

    def put_writes(self, config, writes, task_id, task_path=''):
        return self._fenced(lambda: SqliteSaver.put_writes(self, config, writes, task_id,
                                                            task_path))

    # ---- 异步变体：当前执行路径不使用，显式拒绝比静默放行安全 ----
    async def aput(self, *args, **kwargs):
        raise Fenced('异步 Checkpoint 写入未启用 fencing，拒绝执行', 'no_authority')

    async def aput_writes(self, *args, **kwargs):
        raise Fenced('异步 Checkpoint 写入未启用 fencing，拒绝执行', 'no_authority')


def fence_existing(saver, lease_path, token, timeout=0.5):
    """把任意 SqliteSaver 换成共享同一连接的 fencing saver，并返回它。

    调用方必须使用返回值：只改 `saver` 上的方法而不换对象，会漏掉
    `cursor()`/`setup()` 这两处（冷初始化与隐式提交）。
    """
    if isinstance(saver, FencedSqliteSaver):
        saver.fencing_token = token
        return saver
    fenced = FencedSqliteSaver(saver.conn, lease_path, token, timeout=timeout)
    fenced.jsonplus_serde = saver.jsonplus_serde
    return fenced
