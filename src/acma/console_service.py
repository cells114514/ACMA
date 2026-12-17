"""Loopback Web console; one visible conversation and one task executor."""
import asyncio
from contextlib import asynccontextmanager
import json
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .control import ROOT, Store, Worker, GuestBackend
from .conversation import ConversationStore
from .model_session import RequestSettings
from .bridge_registry import BridgeRegistry
from .task_context import ContextRegistry, format_task_thread_id
from .event_runtime import EventRuntime


# 单一事实来源：可执行状态由 EventRuntime 定义，Console 不再自行维护一份。
RESUMABLE = EventRuntime.RESUMABLE_STATES


def _ident(value):
    return value.get('id') if isinstance(value, dict) else value


def task_thread_id(conversation_id, task_id, run_id=None):
    """模型推理线程标识：任务级隔离；run_id 只用于审计，不参与隔离。"""
    if not task_id:
        raise ValueError('task_id required for an isolated model thread')
    return format_task_thread_id(conversation_id, task_id)


WEB_GOAL_A_PREFIX = 'ACMA 网页验收任务 A：'
WEB_GOAL_B_PREFIX = 'ACMA 网页验收任务 B：'
WEB_MARK_A = 'ACMA-FX-A-68'
WEB_MARK_B = 'ACMA-FX-B-68'
COORD_GOAL_A_PREFIX = 'ACMA 坐标验收任务 A：'
COORD_GOAL_B_PREFIX = 'ACMA 坐标验收任务 B：'
COORD_MARK_A = 'ACMA-NFX-A-68'
COORD_MARK_B = 'ACMA-NFX-B-68'


def command_ack_fixture_script(nonce):
    if not re.fullmatch(r"[a-f0-9]{16}", nonce):
        raise ValueError("Invalid command acknowledgement fixture nonce")
    return (
        f"[IO.File]::AppendAllText((Join-Path ([IO.Path]::GetTempPath()) 'acma-p3-ack-{nonce}.txt'), "
        f"'P3-ACK-{nonce}' + [Environment]::NewLine)"
    )


def _has_complete_marker(text, marker):
    """完整标记：其后不得紧跟字母/数字/连字符（拒绝 ACMA-FX-A-68-x 这类多一位后缀）。"""
    pattern = r'(?<![0-9A-Za-z_-])' + re.escape(marker) + r'(?![0-9A-Za-z_-])'
    return re.search(pattern, str(text)) is not None


_COORD_STEP_TITLE = ('定位 B 窗口、用新鲜截图 capture 完成一次 screenshot_pixels 坐标点击，'
                     '同窗独立回读确认已点击；保持步骤在本轮不完成，交回 A 后由第三次唤醒做新鲜只读验证')


def _is_coordinate_pair(goal_a, goal_b):
    first, second = str(goal_a), str(goal_b)
    return (first.startswith(COORD_GOAL_A_PREFIX) and second.startswith(COORD_GOAL_B_PREFIX)
            and _has_complete_marker(first, COORD_MARK_A)
            and _has_complete_marker(second, COORD_MARK_B))


def _is_samg4_goal_pair(goal_a, goal_b):
    """SAMG-4 fixture 只认两类有序配对：原生 WinForms 与网页 Edge。"""
    first, second = str(goal_a), str(goal_b)
    looks_coord = (first.startswith(COORD_GOAL_A_PREFIX) or second.startswith(COORD_GOAL_B_PREFIX)
                   or first.startswith(COORD_GOAL_B_PREFIX) or second.startswith(COORD_GOAL_A_PREFIX))
    if looks_coord:
        return (first.startswith(COORD_GOAL_A_PREFIX) and second.startswith(COORD_GOAL_B_PREFIX)
                and _has_complete_marker(first, COORD_MARK_A)
                and _has_complete_marker(second, COORD_MARK_B))
    looks_web = (first.startswith(WEB_GOAL_A_PREFIX) or second.startswith(WEB_GOAL_B_PREFIX)
                 or first.startswith(WEB_GOAL_B_PREFIX) or second.startswith(WEB_GOAL_A_PREFIX))
    if looks_web:
        # 任一目标带 web 专用前缀：必须凑成正规 web A/B 对，绝不回落到 legacy 判据。
        return (first.startswith(WEB_GOAL_A_PREFIX) and second.startswith(WEB_GOAL_B_PREFIX)
                and _has_complete_marker(first, WEB_MARK_A)
                and _has_complete_marker(second, WEB_MARK_B))
    return 'ACMA-NFX-A-' in first and 'ACMA-NFX-B-' in second



class Console:
    def __init__(self, history=None, control=None):
        self.history = history or ConversationStore()
        self.control = control or Store()
        self.settings = RequestSettings()
        saved = self.history.setting('thinking', {'thinking':'disabled','reasoning_effort':'none'})
        self.settings.update(saved['thinking']=='enabled', saved['reasoning_effort'] if saved['reasoning_effort']!='none' else 'high',adaptive=saved.get('adaptive',True))
        from .model_loop import ModelLoopLease
        self.model_loop = ModelLoopLease(self.history)
        self._recover_model_loop_on_startup()
        from .orchestration import Orchestration
        from .resume import ResumeCheck
        from .switches import SwitchProtocol
        self.orchestration = Orchestration(self.history, self.control, self.model_loop,
                                           runtime=self.runtime if hasattr(self, 'runtime') else None)
        self.switches = SwitchProtocol(self.history, self.model_loop, control=self.control,
                                       runtime=getattr(self, 'runtime', None))
        self.resume = ResumeCheck(self.history, self.control, self.model_loop,
                                  self.history.directory / 'checkpoints.sqlite3')
        self.control.resume_guard = self.resume.allow_action
        # 验收总预算（默认不启用；只有 start_acceptance() 写入后才生效）
        from .acceptance_budget import AcceptanceBudget
        self.acceptance = AcceptanceBudget(self.history)
        # 验收期的运行时覆盖（只存在于本进程，不写任何生产设置）
        self._acceptance_aux = None
        self._command_ack_fixture = None
        from .goal_query import GoalQuery
        self.goal_query = GoalQuery(self.history, self.control, workspace='default')
        # 执行层 fencing：Worker 派发前、Bridge 决策写入前都查同一个租约。
        self.control.lease_guard = self.model_loop.check
        self.bridges = BridgeRegistry()
        self.contexts = ContextRegistry(self.history)
        self.task_threads = {}
        self.active = None
        from .event_runtime import EventRuntime, uid
        self.runtime=EventRuntime(self.history);self.dispatch_owner=uid('dispatcher')
        self.candidate_adapter=None;self._candidate_executor=None
        self._candidate_adapter=None;self._candidate_seen=set()
        self._candidate_queue_limit=32;self._candidate_closed=False
        self._candidate_lock=__import__('threading').RLock()
        self._install_candidate_hook()
        self.execution_lock=threading.RLock()
        self.worker = None
        self.termination = {}
        self.worker_ready = False
        self.worker_error = None
        self.stopping = threading.Event()
        self.qq_bridge = None
        self.qq_reply_status = {'state': 'starting'}
        self.lock = threading.RLock()
        self.maintenance_lock=threading.RLock()
        from .bridge_install import Installer
        self.bridge_installer=Installer(self.history.directory/'bridge-install')
        self.generation = 0
        self.budget_hold=False # Kept in diagnostics; never used to block other events.
        from .memory_runtime import ReflectionRuntime
        from .knowledge import memory_scope
        owner, profile = memory_scope(self.history)
        self.reflection=ReflectionRuntime(self, owner=owner, profile=profile)
        self.runtime.reflection=self.reflection
        self.runtime.pending_actions=self._pending_actions
        # 编排/切换在构造时 runtime 还不存在（上面才创建）：这里补上，
        # 否则 goal.proposed 之类的目标变更通知永远不会写入 Outbox。
        self.orchestration.runtime=self.runtime
        self.switches.runtime=self.runtime

    def _model_for(self,scope,config=None):
        """Single binding point for the main loop and auxiliary Go requests."""
        from .deep_agent import provider_model
        from .model_providers import active_config,session_id
        return provider_model(config or active_config(self.history),session=session_id(self.history,scope))

    def start(self):
        # Checkpoints are history, never authority to re-enter a tool node.
        self.shadow_planner = None
        try:self.runtime.acquire(self.dispatch_owner)
        except ValueError as error:self.worker_error=str(error);return
        # 崩溃重启时若验收仍处于开启状态：先把辅助模型路径按 fail-closed 关掉，
        # 再启动任何后台线程，保证"armed 状态下重启"不会偷偷跑辅助调用。
        self._reinforce_acceptance_after_restart()
        self.runtime.recover(self.control)
        self.history.import_legacy()
        try:
            recovered=self.history.recover_captures(self.control)
            if recovered:self.history.event(None,{'kind':'capture_index_recovered','count':recovered,'task_replayed':False})
        except Exception as error:self.history.event(None,{'kind':'capture_recovery_failed','reason':str(error)[:1000]})
        def worker_loop():
            worker = Worker(self.control, GuestBackend(), host_control=True)
            worker.command_start_fault = self._drop_fixture_command_ack
            self.worker = worker
            try:
                worker.acquire()
                with self.control.db() as db:
                    cancelled=db.execute("UPDATE actions SET state='cancelled',finished=datetime('now'),result=? WHERE state='queued'",
                        (json.dumps({'dispatched':False,'reason':'Runtime startup retired stale undispatched queue; no replay'}),)).rowcount
                if cancelled:self.history.event(None,{'kind':'stale_queue_retired','count':cancelled,'action_replayed':False})
                if self.control.mode() in {'running','resume_requested'}:
                    self.control.control('pause_requested')
                self.worker_ready = True
                self.history.event(None, {'kind':'guest_transport_deferred','reason':'宿主工具无需客户机在线；首次客户机操作时再检查连接'})
                while not self.stopping.is_set():
                    with self.maintenance_lock:
                        worked=False if self.bridge_installer.busy() else worker.tick()
                    if not worked:self.stopping.wait(.15)
            except Exception as error:
                self.worker_error = str(error)
            finally:
                self.worker_ready = False
                worker.close()
        threading.Thread(target=worker_loop,daemon=True,name='acma-controller').start()
        threading.Thread(target=self.run_jobs,daemon=True,name='acma-deep-agent').start()
        def event_watch_loop():
            from .vm_tools import VMTools
            vm=VMTools()
            while not self.stopping.is_set():
                try:self.runtime.tick(self.control,vm)
                except Exception as error:self.history.event(None,{'kind':'event_watch_error','error_type':type(error).__name__})
                self.stopping.wait(.5)
        threading.Thread(target=event_watch_loop,daemon=True,name='acma-event-watch').start()
        # SAMG-4b 影子候选规划：默认 off（设置未开启时不创建任何线程/适配器）。
        try:
            from .planner_shadow import attach_shadow
            attach_shadow(self)
        except Exception as shadow_error:
            self.history.event(None, {'kind': 'candidate_shadow_unavailable',
                                      'reason': str(shadow_error)[:200]})
        def knowledge_loop():
            try:knowledge=self.history.knowledge()
            except Exception as error:
                self.history.event(None,{'kind':'knowledge_index_error','error_type':type(error).__name__});return
            if not knowledge.enabled:return
            while not self.stopping.is_set():
                try:
                    result=knowledge.sync(limit=8)
                    delay=1 if result.get('more') else 15
                except Exception as error:
                    self.history.event(None,{'kind':'knowledge_index_error','error_type':type(error).__name__});delay=30
                self.stopping.wait(delay)
            knowledge.close()
        threading.Thread(target=knowledge_loop,daemon=True,name='acma-knowledge-index').start()
        def experience_loop():
            from .experience import recover,draft_next
            library=self.history.library();recover(library)
            while not self.stopping.is_set():
                if self.active or not self.model_paths_policy()['experience_drafts']:
                    self.stopping.wait(2);continue
                try:
                    worked=draft_next(library,lambda:self._model_for('skills'))
                except Exception as error:
                    self.history.event(None,{'kind':'experience_worker_error','error_type':type(error).__name__});worked=False
                if not worked:self.stopping.wait(2)
        threading.Thread(target=experience_loop,daemon=True,name='acma-experience-drafts').start()
        def qq_bridge_loop():
            from .qq_bridge import QqBridge, load_config
            while not self.stopping.is_set():
                config = load_config()
                if not config.enabled:
                    self.qq_bridge = None
                    self.qq_reply_status = {'state': 'disabled', 'reason': config.error}
                else:
                    try:
                        if self.qq_bridge is None or self.qq_bridge.config != config:
                            self.qq_bridge = QqBridge(self.runtime, self, config=config, config_loader=load_config)
                            self.qq_reply_status = {'state': 'starting'}
                        result = self.qq_bridge.tick()
                        blocked = next((item for item in result.get('results', [])
                                        if item.get('state') in {'blocked', 'rejected'}), None)
                        reason = (blocked or result).get('reason')
                        last_reason = self.qq_reply_status.get('last_reason')
                        if blocked or result['state'] == 'blocked':
                            last_reason = reason
                        elif result.get('results'):
                            last_reason = None
                        self.qq_reply_status = {
                            'state': 'blocked' if blocked else result['state'],
                            'reason': reason, 'last_reason': last_reason}
                    except Exception as error:
                        self.qq_reply_status = {'state': 'unavailable', 'reason': type(error).__name__}
                        self.history.event(None, {'kind': 'qq_bridge_error', 'error_type': type(error).__name__,
                                                  'reason': str(error)[:200]})
                self.stopping.wait(2)
        threading.Thread(target=qq_bridge_loop, daemon=True, name='acma-qq-bridge').start()
        self.reflection.start_loop()

    def _pending_actions(self, task):
        with self.control.db() as db:
            return db.execute("SELECT count(*) FROM actions WHERE task_id=? AND state IN ('queued','running','unknown')",
                              (task,)).fetchone()[0]

    def submit(self, text, supplement=False, client_id=None, conversation_id=None, target_task_id=None,attachments=None,priority=None,deadline=None):
        if self.bridges.ambiguous() and not target_task_id:
            raise ValueError('ambiguous_task: 多个任务正在运行，请显式指定 target_task_id')
        with self.lock:
            if self.bridge_installer.busy():raise ValueError('连接组件正在部署或结果未确认，请先核对安装结果')
            from .vm_binding import status as binding_status
            if binding_status()['restart_required']:raise ValueError('虚拟机绑定已修改，请重载服务后发送新任务，避免操作旧客户机')
            if conversation_id and conversation_id!=self.history.conversation_id:raise ValueError('历史已经清空，请刷新后提交新任务')
            from .user_images import validate
            attachments=validate(self.history,attachments or [])
            if attachments:
                from .model_providers import active_config
                if not active_config(self.history)['vision']:raise ValueError('当前模型配置未开启图片能力，请先切换支持图片的模型或在配置中声明该能力')
            if not text.strip() and not attachments:raise ValueError('请输入消息或添加图片')
            text=text.strip() or '请查看附图。'
            submission_text=text+('\n[user_images:'+','.join(attachments)+']' if attachments else '')
            if client_id:
                previous=self.history.submission(client_id,submission_text,supplement)
                if previous:
                    if target_task_id and previous!=target_task_id:raise ValueError('同一请求编号不能改投另一任务')
                    return previous
            if not supplement and not attachments and not self.active and text.strip() in {'继续','继续执行','继续任务','继续300秒','继续 300 秒'}:
                candidates=[r for r in self.runtime.status()['routes'] if r['recoverable'] and r['state'] in {'waiting_continue','needs_review','waiting_event'}]
                identifier=target_task_id or (candidates[0]['task_id'] if len(candidates)==1 else None)
                if not identifier:raise ValueError('请选择要继续的任务；不会猜测最近任务')
                route=self.runtime.route(identifier)
                response=self.continue_task(identifier,version=route['version'],request_id=client_id)
                if client_id:self.history.remember_submission(client_id,identifier,submission_text,supplement)
                return response['task_id']
            if supplement:
                if self.active and (self.active.finished or self.active.cancelled.is_set()):raise ValueError('任务正在收尾，不能再修改已核验的目标；请在结束后发送新任务')
                identifier=target_task_id or (self.active.task_id if self.active else None)
                task=self.history.task(identifier) if identifier else None
                if not task:raise ValueError('没有可补充的任务')
                return self.runtime.amend(identifier,text,attachments,client_id,submission_text)
            identifier = self.runtime.receive(text,attachments,client_id,submission_text)
        if priority or deadline:
            # 只有调用方明确给出才写；不由系统推断，也不让外部文本自称"紧急"覆盖。
            # 两个字段都会进入模型的目标变化通知，所以在这里做边界校验：
            # 优先级只允许单行短标签，截止时间必须是带时区的 ISO 时间戳。
            priority = self._declared_priority(priority) if priority else None
            deadline = self._declared_deadline(deadline) if deadline else None
            with self.history.db() as db:
                db.execute('UPDATE tasks SET declared_priority=coalesce(?,declared_priority),'
                           'deadline=coalesce(?,deadline) WHERE id=?', (priority,deadline,identifier))
        self.budget_hold=False
        return identifier

    @staticmethod
    def _declared_priority(value):
        text = str(value).strip()
        if not text or len(text) > 16:
            raise ValueError('优先级必须是 1~16 字的短标签')
        if any(ch in text for ch in '\r\n\t'):
            raise ValueError('优先级必须是单行标签')
        return text

    @staticmethod
    def _declared_deadline(value):
        from datetime import datetime
        text = str(value).strip()
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            raise ValueError('截止时间必须是 ISO-8601 时间戳')
        if parsed.tzinfo is None:
            raise ValueError('截止时间必须带时区，否则无法判断是否已过期')
        return text

    def continue_task(self,identifier,version=None,request_id=None):
        with self.lock:
            if self.bridge_installer.busy():raise ValueError('连接组件正在部署或结果未确认，请先核对安装结果')
            from .vm_binding import status as binding_status
            if binding_status()['restart_required']:raise ValueError('虚拟机绑定已修改，请先重载服务')
            from .event_runtime import uid
            route=self.runtime.route(identifier)
            event=self.runtime.continuation(identifier,version,request_id or uid('continue'))
            from .console_settings import task_budget
            seconds=task_budget(self.history)
            self.budget_hold=False
            return {'task_id':identifier,'seconds':seconds,'event_id':event,'previous_version':route['version']}

    def clear_history(self,confirm):
        if confirm is not True:raise ValueError('请先确认清空历史记录')
        with self.lock:
            if self.active:raise ValueError('请先结束当前任务并等待摘要完成，再清空历史')
            # Checkpoint 删除是破坏性写入：决策权还在别人手里时不做。
            status=self.model_loop.status()
            if status.get('owner_id'):raise ValueError('决策权仍被占用，不能清空 Checkpoint；请先结束任务')
            from langgraph.checkpoint.sqlite import SqliteSaver
            with SqliteSaver.from_conn_string(str(self.history.directory/'checkpoints.sqlite3')) as checkpoint:
                checkpoint.setup();checkpoint.delete_thread(self.history.conversation_id)
            self.generation+=1;self.budget_hold=False
            self.runtime.clear()
            identifier=self.history.clear_history()
            return {'conversation_id':identifier,'cleared':True}

    def run_jobs(self):
        """统一空闲调度入口。

        事件驱动的唤醒与周期性 tick 共用同一条路径：
        - 有可执行工作时由 wake_if_idle() 推进（合并唤醒、租约准入）；
        - 没有工作时保留 tick，让定时器与等待超时照常到期。
        """
        while not self.stopping.is_set():
            result=self.wake_if_idle()
            if not result.get('woke'):self.stopping.wait(.2)

    @property
    def active(self):
        """0 个运行任务 → None；1 个 → 该 Bridge；2 个及以上 → None（须再用 ambiguous 判断）。"""
        return self.bridges.sole()

    @active.setter
    def active(self, value):
        if value is None:
            if self.bridges.count() <= 1:
                self.bridges.clear()
            return
        self.bridges.adopt(value)

    def active_tasks(self):
        return self.bridges.snapshot()

    def resolve_task(self, task_id=None):
        """显式 task_id 优先；缺省时仅在唯一任务的情况下回退，否则报 ambiguous_task。"""
        if task_id:
            return task_id
        if self.bridges.ambiguous():
            raise ValueError('ambiguous_task: 多个任务正在运行，请显式指定 task_id')
        bridge = self.bridges.sole()
        return bridge.task_id if bridge else None

    def _startup_unknown_actions(self):
        """启动恢复专用：一次只读控制库取 queued/running/unknown；任何异常返回 None（拒绝恢复）。"""
        try:
            with self.control.db() as db:
                rows = db.execute(
                    "SELECT state, COUNT(*) FROM actions GROUP BY state").fetchall()
        except Exception:
            return None
        counts = {str(state): int(count) for state, count in rows}
        risky = sum(counts.get(key, 0) for key in ('queued', 'running', 'unknown'))
        return risky if risky >= 0 else None

    def _unknown_actions(self):
        try:
            with self.control.db() as db:
                return db.execute("SELECT COUNT(*) FROM actions WHERE state='unknown'").fetchone()[0]
        except Exception:
            return 0

    def _recover_model_loop_on_startup(self):
        """上一代进程留下的 stale 租约：确认身份与安全状态后才回收。"""
        try:
            result = self.model_loop.recover_on_startup(
                unknown_actions=self._startup_unknown_actions())
        except Exception:
            return
        if result.get('recovered'):
            self._release_stale_events()

    def _release_stale_events(self):
        """只把“目标仍然有效”的 stale 事件放回可调度；不启动任何模型。"""
        try:
            with self.history.db() as db:
                db.execute("UPDATE event_inbox SET state='received',error=NULL "
                           "WHERE state='deferred' AND error='model_loop_stale' AND task_id IN "
                           "(SELECT task_id FROM task_routes WHERE state IN "
                           "('queued','waiting_event','waiting_continue','paused_by_user'))")
        except Exception:
            pass

    def _tick_timers(self):
        """空闲时仍推进定时器与等待超时（不涉及模型）。"""
        try:
            from .vm_tools import VMTools
            self.runtime.tick(self.control, VMTools())
        except Exception:
            pass

    def _ensure_run_authority(self, identifier):
        """本次 run 的决策权：调度路径已持有；直接调用路径补一次并标记临时。

        没有 token 就不该有任何 Checkpoint 写入——宁可在这里失败，也不要留下
        一个"能写历史但没有执行授权"的窗口。
        """
        token = getattr(self, '_lease_token', None)
        if token is not None:
            return token, False
        grant = self.model_loop.acquire('direct-run:' + str(identifier)[-8:], identifier)
        if not grant.get('acquired'):
            raise RuntimeError('无法建立决策权（%s），拒绝在无授权状态下启动模型循环'
                               % grant.get('reason'))
        self._lease_token = grant['fencing_token']
        self.history.event(identifier, {'kind': 'ephemeral_lease',
                                        'fencing_token': grant['fencing_token'],
                                        'reason': 'run_task_without_dispatcher_lease'})
        return self._lease_token, True

    def _ordinary_yield_enabled(self):
        try:
            return self.history.setting('ordinary_yield_enabled', False) is True
        except Exception:
            return False

    def _ordinary_safe_defer(self, identifier, run, bridge, result):
        """B 首版：普通收尾时用**服务端权威数据**判定是否安全让出（不执行切换）。"""
        from . import ordinary_yield
        if not self._ordinary_yield_enabled():
            return {'allowed': False, 'reason': 'disabled'}
        try:
            if (self.acceptance.status() or {}).get('active'):
                return {'allowed': False, 'reason': 'acceptance_active'}
        except Exception:
            return {'allowed': False, 'reason': 'acceptance_unknown'}
        if self.control.mode() != 'running':
            return {'allowed': False, 'reason': 'controller_not_running'}
        try:
            allowed_goals = set(self.allowlist(strict=True) or ())
        except Exception:
            return {'allowed': False, 'reason': 'allowlist_unreadable'}
        if not allowed_goals or identifier not in allowed_goals:
            return {'allowed': False, 'reason': 'source_not_allowed'}
        generation = str(self.history.conversation_id)
        task = self.history.task(identifier) or {}
        bridge_state = {'lease_token': getattr(bridge, 'lease_token', None),
                        'task_id': getattr(bridge, 'task_id', None)}
        source = {'id': identifier, 'generation': generation,
                  'state': (result or {}).get('state')}
        pending = 0
        unknown = 0
        vm_pending = 0
        # bridge 身份与租约：必须就是当前活动 bridge 的 task/run/token
        try:
            token = getattr(bridge, 'lease_token', None)
            if (getattr(self, 'active', None) is not bridge
                    or getattr(bridge, 'task_id', None) != identifier
                    or getattr(bridge, 'run_id', None) != run or not token
                    or not self.model_loop.check(token)):
                return {'allowed': False, 'reason': 'bridge_identity_mismatch'}
        except Exception:
            return {'allowed': False, 'reason': 'bridge_unverifiable'}
        # 未决/unknown：直接用 Console 已持有的真实 SwitchProtocol
        try:
            state = self.switches._action_state(identifier) or {}
        except Exception:
            return {'allowed': False, 'reason': 'pending_unreadable'}
        if not isinstance(state, dict) or not state.get('readable', False) or state.get('error'):
            return {'allowed': False, 'reason': 'pending_unreadable'}
        if state.get('pending'):
            return {'allowed': False, 'reason': 'unsafe_pending'}
        if state.get('unknown'):
            return {'allowed': False, 'reason': 'unsafe_unknown'}
        # VM 未决：真实 list；不可调用/读不出都必须 fail-closed，不把缺失当 0
        pending_tools = getattr(getattr(bridge, 'vm_tools', None), 'pending', None)
        if not callable(pending_tools):
            return {'allowed': False, 'reason': 'vm_pending_unreadable'}
        try:
            vm_items = pending_tools()
        except Exception:
            return {'allowed': False, 'reason': 'vm_pending_unreadable'}
        if not isinstance(vm_items, (list, tuple)):
            return {'allowed': False, 'reason': 'vm_pending_unreadable'}
        if len(vm_items):
            return {'allowed': False, 'reason': 'unsafe_pending'}
        # 权威 ready 快照（真实 schema：generation/stale_generation/truncated/
        # scan_truncated/steps_truncated + candidates）
        try:
            from .ready_snapshot import snapshot as _snapshot
            view = _snapshot(self.history) or {}
        except Exception:
            return {'allowed': False, 'reason': 'snapshot_unreadable'}
        if not view.get('generation'):
            return {'allowed': False, 'reason': 'snapshot_generation_missing'}
        if str(view.get('generation')) != str(generation) or view.get('stale_generation'):
            return {'allowed': False, 'reason': 'snapshot_generation_mismatch'}
        if view.get('truncated') or view.get('scan_truncated') or view.get('steps_truncated'):
            return {'allowed': False, 'reason': 'snapshot_truncated'}
        target = None
        ready = ()
        candidates = []
        for item in view.get('candidates') or ():
            goal = item.get('goal_id') or item.get('id')
            if not goal or goal not in allowed_goals:
                continue
            candidates.append({
                'id': goal,
                'generation': str(item.get('generation') or generation),
                'route_state': item.get('route_state'),
                'restore_point': item.get('restore_point'),
                'checkpoint_id': item.get('checkpoint_id'),
                'ready_steps': item.get('ready_steps') or ()})
        ready = tuple(item['id'] for item in candidates)
        for item in candidates:
            if item['id'] == identifier:
                continue
            if item['route_state'] != 'yielded':
                continue
            if item['restore_point'] != 'proven' or not item['checkpoint_id']:
                continue
            target = {'id': item['id'], 'generation': item['generation'],
                      'state': 'yielded', 'recovery_point': item['checkpoint_id']}
            break
        decision = ordinary_yield.evaluate(
            enabled=True, generation=generation, source=source, bridge=bridge_state,
            pending_writes=pending, unknown_actions=unknown, vm_pending=vm_pending,
            user_paused=self.control.mode() == 'paused',
            ready_goal_ids=ready, target=target)
        decision['target'] = (target or {}).get('id')
        return decision

    def _prepare_ordinary_advisory(self, identifier, run, bridge, decision):
        """普通收尾：在**服务端全量权威快照**上生成、提交并 prepare 建议（默认关）。"""
        from .advisory import AdvisoryPolicy
        from .advisory_handoff import prepare
        from .advisory_ledger import submit
        from .ready_rank_protocol import controlled_rank
        from .ready_snapshot import digest as _digest
        from .ready_snapshot import snapshot as _snapshot
        target_id = (decision or {}).get('target')
        if not target_id:
            return None
        try:
            snap = _snapshot(self.history)
            snap['digest'] = _digest(snap)
            # 排名视图与权威提交分离：只对 gate 已确证的 B 排序，避免不在 allowlist
            # 的历史候选抢占第一；提交仍用上面的完整快照摘要，由 ledger 自行重建。
            scoped = dict(snap)
            scoped['candidates'] = [item for item in snap.get('candidates') or ()
                                    if item.get('goal_id') == target_id]
            if not scoped['candidates']:
                self.history.event(identifier, {'kind': 'ordinary_advisory_rejected',
                                                'run_id': run,
                                                'reason': 'target_not_in_snapshot'})
                return None
            rank = controlled_rank(scoped, lambda frame: {
                'input_digest': frame['input_digest'],
                'order': [(c['goal_id'], item['step_id'])
                          for c in frame['candidates'] for item in c['steps']]})
            choice = AdvisoryPolicy().decide(scoped, rank, current={'goal_id': identifier},
                                             enabled=True)
        except Exception as error:
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected',
                                            'run_id': run,
                                            'reason': 'plan_error:%s' % type(error).__name__})
            return None
        if (choice or {}).get('action') != 'select':
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'choice:%s' % str((choice or {}).get('action'))[:32]})
            return None
        if choice.get('goal_id') != target_id:
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'choice_target_mismatch'})
            return None
        if ((choice.get('evidence') or {}).get('restore_point')) != 'proven':
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'restore_point'})
            return None
        cand = next((item for item in snap.get('candidates') or ()
                     if item.get('goal_id') == choice['goal_id']), None)
        if not cand:
            return None
        payload = {'goal_id': choice['goal_id'],
                   'generation': snap['generation'],
                   'plan_revision': cand['plan_revision'],
                   'dirty_seq': cand['dirty_seq'],
                   'route_version': cand['route_version'],
                   'step_versions': {step['step_id']: step['version']
                                     for step in cand.get('ready_steps') or ()},
                   'source_snapshot_digest': snap['digest']}
        try:
            saved = submit(self.history, payload, enabled=True)
        except Exception as error:
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'submit_error:%s' % type(error).__name__})
            return None
        if (saved or {}).get('result') not in {'saved', 'idempotent'}:
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'submit:%s' % str((saved or {}).get('reason'))[:48]})
            return None
        plan_id = (saved or {}).get('plan_id') or (saved or {}).get('id')
        if not plan_id:
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'plan_id_missing'})
            return None
        selection = {'goal_id': choice['goal_id'], 'step_id': choice.get('step_id')}
        try:
            ok, reason, target = prepare(self.history, plan_id, selection)
        except Exception as error:
            self.history.event(identifier, {'kind': 'ordinary_advisory_rejected', 'run_id': run,
                                            'reason': 'prepare_error:%s' % type(error).__name__})
            return None
        target_goal = (target.get('goal_id') if isinstance(target, dict) else target)
        ok = bool(ok) and str(target_goal) == str(target_id)
        self.history.event(identifier, {'kind': 'ordinary_advisory_prepared', 'run_id': run,
                                        'plan_id': plan_id, 'ok': ok,
                                        'reason': 'ok' if ok else str(reason)[:48],
                                        'target': str(target_goal)[:64] if target_goal else None,
                                        'step_id': str(selection.get('step_id'))[:64],
                                        'source_run': run})
        return ({'ok': True, 'plan_id': plan_id, 'target': target_goal,
                 'step_id': selection.get('step_id')} if ok else None)

    def _pending_acceptance_handoff(self, identifier, run, advisory=None):
        """本 run 是否有同批目标的已接受交接提议（cleanup 时刻唯一存在的证据）。"""
        try:
            status = self.acceptance.status()
            if not status.get('active'):
                return False
            targets = [task for task in (status.get('tasks') or []) if task]
            if identifier not in targets or len(targets) < 2:
                return False
            if status.get('remaining') is not None and status['remaining'] <= 0:
                return False
            if status.get('remaining_seconds') is not None and status['remaining_seconds'] <= 0:
                return False
            if self.control.mode() not in {'running', 'resume_requested'}:
                return False
            if advisory is not None:
                # 已 prepare 的建议绑定：同批目标且不等于自身即可暂缓自动暂停
                return advisory[1] in targets and advisory[1] != identifier
            with self.history.db() as db:
                row = db.execute(
                    "SELECT goal_id FROM orchestration_decisions WHERE run_id=? AND outcome='accepted' "
                    "AND kind IN ('select','switch') ORDER BY rowid DESC LIMIT 1", (run,)).fetchone()
            return bool(row and row['goal_id'] in targets and row['goal_id'] != identifier)
        except Exception:
            return False

    def _fulfil_deferred_pause(self, identifier, switched=None, reason='settlement_not_authoritative',
                              ordinary=None):
        """延后暂停的唯一兑现入口：只在确实省略过自动暂停、且作者仍是可运行态时请求暂停。

        - 控制器已人工暂停/停止/未知 → 不请求、不覆盖，只留痕；
        - 结算权威成立且余额仍够 → 不暂停（让同批目标接手）；
        - 其余（未结算、wake 未完成、余额耗尽、抛异常）→ 请求原暂停。
        """
        if self.control.mode() not in {'running', 'resume_requested'}:
            self.history.event(identifier, {'kind': 'handoff_pause_skipped',
                                            'reason': 'controller_not_running',
                                            'mode': self.control.mode()})
            return False
        if switched is not None and self._handoff_settlement_ok(identifier, switched,
                                                                ordinary=ordinary):
            return False
        self.control.control('pause_requested')
        self.history.event(identifier, {'kind': 'handoff_pause_fallback', 'reason': reason})
        return True

    def _switch_wake_row(self, switch_id):
        try:
            with self.history.db() as db:
                row = db.execute(
                    "SELECT id,source_id,task_id,state FROM event_inbox "
                    "WHERE type='task.wake' AND source='switch' AND source_id LIKE ?",
                    ('%' + str(switch_id),)).fetchone()
            return dict(row) if row else None
        except Exception:
            return None

    def _handoff_settlement_ok(self, identifier, switched, ordinary=None):
        """交接是否权威成立：switch 行 settled=1 且 wake.done 且目标路由 queued。"""
        try:
            if not switched or not switched.get('switch_id'):
                return False
            with self.history.db() as db:
                row = db.execute('SELECT phase,settled,settlement,source_goal_id,'
                                 'target_goal_id,decision_id FROM orchestration_switches '
                                 'WHERE switch_id=? ORDER BY seq DESC LIMIT 1',
                                 (switched['switch_id'],)).fetchone()
            if row is None or row['phase'] != 'switch_committed' or int(row['settled'] or 0) != 1:
                return False
            import json as _json
            wake = (_json.loads(row['settlement'] or '{}').get('wake') or {})
            if not (bool(wake.get('done')) and wake.get('route_state', 'queued') == 'queued'):
                return False
            status = self.acceptance.status()
            if status.get('active'):
                if status.get('remaining') is not None and status['remaining'] <= 0:
                    return False
                if (status.get('remaining_seconds') is not None
                        and status['remaining_seconds'] <= 0):
                    return False
            else:
                # 普通路径：不依赖验收余额，但必须能证明这次切换属于本轮普通 prepared
                prepared = ordinary or {}
                expected_decision = 'advisory:%s:%s' % (prepared.get('plan_id'),
                                                        prepared.get('source_run'))
                if (str(prepared.get('source') or '') != str(identifier)
                        or str(prepared.get('target') or '') == ''
                        or str(row['source_goal_id']) != str(prepared.get('source'))
                        or str(row['target_goal_id']) != str(prepared.get('target'))
                        or str(row['decision_id'] or '') != expected_decision):
                    return False
            if ordinary is not None:
                # 单次读 + JOIN：wake 身份、payload、路由代际与当前代际一次核清
                wake_json = (_json.loads(row['settlement'] or '{}').get('wake') or {})
                expected_event = str(wake_json.get('event') or '')
                if not expected_event or not bool(wake_json.get('done')):
                    return False
                expected_source = 'resume:%s:%s' % (ordinary.get('target'),
                                                    switched['switch_id'])
                with self.history.db() as db:
                    current = db.execute(
                        "SELECT value FROM settings WHERE key='conversation_id'").fetchone()
                    wake_row = db.execute(
                        "SELECT w.id AS wake_id, w.task_id, w.source_id, w.state, w.payload, "
                        "w.generation AS wake_generation, "
                        "r.generation AS route_generation, r.state AS route_state "
                        "FROM event_inbox w LEFT JOIN task_routes r ON r.task_id = w.task_id "
                        "WHERE w.id=? AND w.type='task.wake' AND w.source='switch'",
                        (expected_event,)).fetchone()
                if wake_row is None or current is None:
                    return False
                if str(wake_row['task_id']) != str(ordinary.get('target')):
                    return False
                if str(wake_row['source_id']) != expected_source:
                    return False
                try:
                    payload = _json.loads(wake_row['payload'] or '{}')
                except Exception:
                    return False
                if str(payload.get('switch_id') or '') != str(switched['switch_id']):
                    return False
                if str(wake_row['route_generation'] or '') != str(current[0]):
                    return False
                if str(wake_row['wake_generation'] or '') != str(current[0]):
                    return False
                if str(wake_row['state']) not in {'received', 'deferred'}:
                    return False
                if str(wake_row['route_state'] or '') not in {'queued', 'waiting_continue'}:
                    return False
            return True
        except Exception:
            return False

    def _perform_switch(self, identifier, run, event_id, token, target, validator=None,
                        decision_id=None):
        """request → _latest_checkpoint_id → advance(source_quiesced) →
        advance(target_admitted) → commit（SAMG-3e 与 4e 共用同一条权威路径）。

        `validator` 仅供 4e 传入，用于在 `commit` 的同一 history 事务内再核验来源建议绑定；
        普通提议（SAMG-3e）不传，行为与此前一致。失败时按阶段 abort 并写拒绝事件。
        """
        try:
            request = self.switches.request(target, token, source_goal_id=identifier,
                                            decision_id=decision_id or ('switch:' + str(run)),
                                            run_id=run, event_id=event_id)
            if request.get('outcome') != 'accepted':
                self.history.event(identifier, {'kind': 'goal_switch_rejected',
                                                'stage': 'request',
                                                'reason': request.get('reason')})
                return None
            switch_id = request['switch_id']
            checkpoint_id = self._latest_checkpoint_id(identifier)
            if not checkpoint_id:
                self.switches.abort(switch_id, 'no_checkpoint_evidence', token)
                self.history.event(identifier, {'kind': 'goal_switch_rejected',
                                                'stage': 'checkpoint',
                                                'reason': 'no_checkpoint_evidence'})
                return None
            step = self.switches.advance(switch_id, 'source_quiesced', token,
                                         {'checkpoint_id': checkpoint_id,
                                          'run_id': run, 'event_id': event_id})
            if step.get('outcome') != 'accepted':
                self.switches.abort(switch_id, step.get('reason') or 'quiesce_failed', token)
                self.history.event(identifier, {'kind': 'goal_switch_rejected', 'stage': 'quiesce',
                                                'reason': step.get('reason')})
                return None
            step = self.switches.advance(switch_id, 'target_admitted', token)
            if step.get('outcome') != 'accepted':
                self.switches.abort(switch_id, step.get('reason') or 'admit_failed', token)
                self.history.event(identifier, {'kind': 'goal_switch_rejected', 'stage': 'admit',
                                                'reason': step.get('reason')})
                return None
            commit = self.switches.commit(switch_id, token, checkpoint_id=checkpoint_id,
                                          run_id=run, event_id=event_id, validator=validator)
            if commit.get('outcome') != 'accepted':
                self.switches.abort(switch_id, commit.get('reason') or 'commit_failed', token)
                self.history.event(identifier, {'kind': 'goal_switch_rejected', 'stage': 'commit',
                                                'reason': commit.get('reason')})
                return None
            return {'switch_id': switch_id, 'checkpoint_id': checkpoint_id, 'commit': commit}
        except Exception as error:
            self.history.event(identifier, {'kind': 'goal_switch_error',
                                            'error': type(error).__name__,
                                            'detail': str(error)[:300]})
            return None

    _advisory_switch_enabled = False      # 默认关闭；仅显式隔离验收内开启

    def _samg4_recovery_context(self, bridge, identifier, run, token, event=None):
        """只读判定：本批 A 的恢复轮是否成立（与 advisory 同源，不产生副作用）。"""
        binding = self._active_samg4_binding(identifier)
        if not binding or identifier != binding.get('goal_a'):
            return None
        if getattr(self, 'active', None) is not bridge:
            return None
        if (getattr(bridge, 'task_id', None) != identifier
                or getattr(bridge, 'run_id', None) != run
                or getattr(bridge, 'lease_token', None) != token):
            return None
        try:
            if not self.model_loop.check(token):
                return None
        except Exception:
            return None
        event = event if event is not None else getattr(bridge, 'trigger_event', None)
        if not isinstance(event, dict) or event.get('source') != 'switch' \
                or event.get('type') != 'task.wake':
            return None
        payload = event.get('payload') or {}
        switch_id = payload.get('switch_id')
        if not switch_id:
            return None
        if event.get('source_id') != 'resume:%s:%s' % (identifier, switch_id):
            return None
        try:
            row = self.switches.get(switch_id)
        except Exception:
            return None
        if not isinstance(row, dict):
            return None
        if (row.get('source_goal_id') != binding.get('goal_b')
                or row.get('target_goal_id') != identifier
                or row.get('phase') != 'switch_committed'
                or int(row.get('settled') or 0) != 1):
            return None
        return binding

    def _samg4_recovery_guidance(self, bridge, identifier, run, token):
        """受控 SAMG4 验收 A 恢复轮提示：已有被接纳计划且无未决动作时只做已授权只读。

        只读：不调用 consume_supplements、不改 plan/快照；任何异常一律返回 None。
        """
        try:
            binding = self._samg4_recovery_context(bridge, identifier, run, token)
            if not binding:
                return None
            if not getattr(bridge, 'accepted_plan', None):
                return None
            if getattr(bridge, 'planning', False):
                return None
            state = bridge.state() or {}
            pending = state.get('pending_actions') or []
            if pending:
                return None
            steps = ((state.get('plan') or {}).get('steps') or [])
            executable = [s for s in steps
                          if str(s.get('status')) in {'pending', 'in_progress', 'running'}]
            if not executable:
                return None
        except Exception:
            return None
        return ('当前计划已恢复并被接纳：本轮只需完成已授权的只读观察（一次 list_windows 与 '
                'A/B 各一次 get_window_state），随后自然结束本轮交由产品建议驱动；'
                '不要调用 request_planning 或 create_plan。')

    def _maybe_prepare_samg4_advisory(self, bridge, identifier, run, event, token):
        """本批 A 的恢复回合内，用真实快照/排行/账本生成并准备对 B 的建议（无模型）。"""
        binding = self._active_samg4_binding(identifier)
        if not binding or identifier != binding.get('goal_a'):
            return None
        if getattr(self, 'active', None) is not bridge:
            return None
        if (getattr(bridge, 'task_id', None) != identifier
                or getattr(bridge, 'run_id', None) != run
                or getattr(bridge, 'lease_token', None) != token):
            return None
        try:
            if not self.model_loop.check(token):
                return None
        except Exception:
            return None
        if binding.get('advisory_issued'):
            return None
        if not isinstance(event, dict) or event.get('source') != 'switch' \
                or event.get('type') != 'task.wake':
            return None
        payload = event.get('payload') or {}
        switch_id = payload.get('switch_id')
        if not switch_id:
            return None
        if event.get('source_id') != 'resume:%s:%s' % (identifier, switch_id):
            return None
        try:
            row = self.switches.get(switch_id)
        except Exception:
            return None
        if not isinstance(row, dict):
            return None
        if (row.get('source_goal_id') != binding.get('goal_b')
                or row.get('target_goal_id') != identifier
                or row.get('phase') != 'switch_committed'
                or int(row.get('settled') or 0) != 1):
            return None
        from .advisory import AdvisoryPolicy
        from .advisory_handoff import prepare
        from .advisory_ledger import submit
        from .ready_rank_protocol import controlled_rank
        from .ready_snapshot import digest as _digest
        from .ready_snapshot import snapshot as _snapshot
        # 显式验收批次只看本批两个目标（服务端绑定给出）：范围在 SQL 的 ORDER/LIMIT 之前生效，
        # 历史候选既不挤掉本批 B，也不会因全局分页/截断读不到 B。
        # 其余安全门（yielded/同代/版本/可信恢复点/批次/租约/结算）保持原样。
        scope = (binding.get('goal_a'), binding.get('goal_b'))
        snap = _snapshot(self.history, scope_goals=scope)
        snap['digest'] = _digest(snap)
        rank = controlled_rank(snap, lambda frame: {
            'input_digest': frame['input_digest'],
            'order': [(c['goal_id'], item['step_id'])
                      for c in frame['candidates'] for item in c['steps']]})
        choice = AdvisoryPolicy().decide(snap, rank, current={'goal_id': identifier},
                                         enabled=True)
        if (choice or {}).get('action') != 'select':
            self.history.event(identifier, {'kind': 'samg4_advisory_rejected',
                                           'run_id': run, 'reason': 'choice:' +
                                           str((choice or {}).get('action'))[:32],
                                           'candidates': len(snap['candidates'])})
            return None
        if (choice.get('goal_id') != binding.get('goal_b')
                or choice.get('step_id') != binding.get('step_id')):
            self.history.event(identifier, {'kind': 'samg4_advisory_rejected',
                                           'run_id': run, 'reason': 'choice_target_mismatch',
                                           'choice_goal': str(choice.get('goal_id'))[-12:],
                                           'expected_goal': str(binding.get('goal_b'))[-12:],
                                           'step_id': str(choice.get('step_id'))[:32],
                                           'candidates': len(snap['candidates'])})
            return None
        if ((choice.get('evidence') or {}).get('restore_point')) != 'proven':
            self.history.event(identifier, {'kind': 'samg4_advisory_rejected',
                                           'run_id': run, 'reason': 'restore_point:' +
                                           str((choice.get('evidence') or {}).get('restore_point'))[:24]})
            return None
        cand = next((c for c in snap['candidates'] if c['goal_id'] == choice['goal_id']),
                    None)
        if not cand:
            return None
        submit_payload = {'goal_id': choice['goal_id'],
                          'generation': snap['generation'],
                          'plan_revision': cand['plan_revision'],
                          'dirty_seq': cand['dirty_seq'],
                          'route_version': cand['route_version'],
                          'step_versions': {st['step_id']: st['version']
                                            for st in cand['ready_steps']},
                          'source_snapshot_digest': snap['digest']}
        saved = submit(self.history, submit_payload, enabled=True, scope_goals=scope)
        if (saved or {}).get('result') not in {'saved', 'idempotent'}:
            self.history.event(identifier, {'kind': 'samg4_advisory_rejected',
                                           'run_id': run,
                                           'reason': 'submit:' + str((saved or {}).get('reason'))[:64],
                                           'candidates': len(snap['candidates'])})
            return None
        ok, reason, target = prepare(self.history, saved['plan_id'], choice)
        if not ok or target != binding.get('goal_b'):
            self.history.event(identifier, {'kind': 'samg4_advisory_rejected',
                                            'run_id': run, 'reason': str(reason)[:120]})
            return None
        binding['advisory_issued'] = {'run_id': run, 'plan_id': saved['plan_id'],
                                      'target': target}
        self.history.event(identifier, {'kind': 'samg4_advisory', 'run_id': run,
                                        'batch_id': binding.get('batch_id'),
                                        'plan_id': saved['plan_id'], 'target': target,
                                        'step_id': choice.get('step_id')})
        return (saved['plan_id'], target, choice.get('step_id'))

    def _prepare_run_advisory(self, bridge, identifier, run, token):
        """读取当前 ToolBridge 的一次性私有建议并真实 prepare；默认关闭直接返回 None。"""
        if not getattr(self, '_advisory_switch_enabled', False):
            return None
        request = getattr(bridge, '_advisory_switch_request', None)
        if request is None:
            return None
        bridge._advisory_switch_request = None          # 只读一次
        if getattr(self, 'active', None) is not bridge:
            return None
        if (getattr(bridge, 'task_id', None) != identifier
                or getattr(bridge, 'run_id', None) != run
                or getattr(bridge, 'lease_token', None) != token):
            return None
        try:
            if not self.model_loop.check(token):
                return None
        except Exception:
            return None
        plan_id, selection = request
        from .advisory_handoff import prepare
        ok, reason, target = prepare(self.history, plan_id, selection)
        if not ok or not target or target == identifier:
            return None
        return (plan_id, target, selection.get('step_id'))

    def _yield_to_proposal(self, identifier, run, event, summary, token, advisory=None,
                           ordinary=None):
        """把"模型提议切换"在同一安全边界内落实为真实切换；失败则原样完成当前目标。"""
        event_id = event['id'] if isinstance(event, dict) else event
        if advisory is not None:
            # 已 prepare 的建议：稳定 decision_id + 同事务 validator，不退回普通 proposal
            plan_id, proposal, step_id = advisory
            if not proposal or proposal == identifier:
                return None
            from .advisory_handoff import _commit_problem

            def validate(db, row, _plan=plan_id, _goal=proposal, _step=step_id):
                if ordinary is not None:
                    try:
                        row_setting = db.execute(
                            "SELECT value FROM settings WHERE key='dispatch_allowlist'").fetchone()
                        enabled = db.execute(
                            "SELECT value FROM settings WHERE key='ordinary_yield_enabled'").fetchone()
                        budget = db.execute("SELECT active FROM acceptance_budget WHERE id=1").fetchone()
                    except Exception:
                        return 'ordinary_drift_unreadable'
                    allowed = set((row_setting[0] or '').split(',')) if row_setting else set()
                    allowed = {item.strip() for item in allowed if item.strip()}
                    if not {str(identifier), str(ordinary.get('target'))} <= allowed:
                        return 'ordinary_allowlist_drift'
                    if not enabled or str(enabled[0]).strip().lower() not in {'true', '1'}:
                        return 'ordinary_setting_drift'
                    if budget is not None and int(budget[0] or 0) == 1:
                        return 'ordinary_acceptance_active'
                    try:
                        if self.control.mode() not in {'running', 'resume_requested'}:
                            return 'ordinary_user_paused'
                    except Exception:
                        return 'ordinary_control_unreadable'
                return _commit_problem(db, _plan, {'goal_id': _goal, 'step_id': _step}, row)

            outcome = self._perform_switch(
                identifier, run, event_id, token, proposal, validator=validate,
                decision_id='advisory:' + plan_id + ':' + str(run))
        else:
            try:
                proposal = self.orchestration.state().get('proposed_goal_id')
            except Exception:
                return None
            if not proposal or proposal == identifier:
                return None
            outcome = self._perform_switch(identifier, run, event_id, token, proposal)
        if outcome is None:
            return None
        switch_id = outcome['switch_id']
        commit = outcome['commit']
        self._mark_yielded(identifier, run, event)
        result = {'to': proposal, 'token': commit['fencing_token'], 'switch_id': switch_id,
                  'settled': commit.get('settled')}
        if not commit.get('settled'):
            self.history.event(identifier, {'kind': 'switch_settlement_pending',
                                            'switch_id': switch_id})
        return result

    def _cancel_deferred_goal(self, identifier, run, event, reason):
        """控制器已停止：明确终止，不保留自动重跑资格（用户恢复也不会自己跑起来）。"""
        from .conversation import now as _now
        event_id = event if isinstance(event, str) else (event or {}).get('id')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE task_runs SET state='cancelled',finished=? WHERE id=?", (_now(), run))
            db.execute("UPDATE task_routes SET state='cancelled',active_run=NULL,version=version+1 "
                       'WHERE task_id=?', (identifier,))
            db.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (identifier,))
            db.execute("UPDATE event_inbox SET state='handled',error=?,lease_until=NULL WHERE id=?",
                       ('decision_deferred:' + str(reason), event_id))
            db.execute('COMMIT')

    def _hold_deferred_goal(self, identifier, run, event):
        """重试预算耗尽：转为需要人工复核，控制器 running 时也不会自动再次推理。"""
        from .conversation import now as _now
        event_id = event if isinstance(event, str) else (event or {}).get('id')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE task_runs SET state='deferred',finished=? WHERE id=?", (_now(), run))
            db.execute("UPDATE task_routes SET state='paused_by_user',active_run=NULL,"
                       'version=version+1 WHERE task_id=?', (identifier,))
            db.execute("UPDATE tasks SET state='needs_review' WHERE id=?", (identifier,))
            db.execute("UPDATE event_inbox SET state='deferred',error='retry_budget_exhausted',"
                       'lease_until=NULL WHERE id=?', (event_id,))
            db.execute('COMMIT')

    def _defer_goal(self, identifier, run, event):
        """决策作废：结束本次 run，把事件放回可再次认领，不判定完成也不重放动作。"""
        from .conversation import now as _now
        event_id = event if isinstance(event, str) else (event or {}).get('id')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE task_runs SET state='deferred',finished=? WHERE id=?", (_now(), run))
            db.execute("UPDATE task_routes SET state='queued',active_run=NULL,version=version+1 "
                       'WHERE task_id=?', (identifier,))
            db.execute("UPDATE tasks SET state='queued' WHERE id=?", (identifier,))
            db.execute("UPDATE event_inbox SET state='deferred',error='controller_paused',"
                       'lease_until=NULL WHERE id=?', (event_id,))
            db.execute('COMMIT')

    def _mark_yielded(self, identifier, run, event):
        """A 让出执行权：写成 yielded（可恢复），绝不写成 answered。"""
        from .conversation import now as _now
        event_id = event if isinstance(event, str) else (event or {}).get('id')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE task_runs SET state='yielded',finished=? WHERE id=?", (_now(), run))
            db.execute("UPDATE task_routes SET state='yielded',active_run=NULL,version=version+1 "
                       'WHERE task_id=?', (identifier,))
            db.execute("UPDATE tasks SET state='yielded' WHERE id=?", (identifier,))
            db.execute("UPDATE event_inbox SET state='handled',error='yielded_to_switch' WHERE id=?",
                       (event_id,))
            db.execute('COMMIT')

    def _latest_checkpoint_id(self, identifier):
        import sqlite3 as _sqlite
        thread = task_thread_id(self.history.conversation_id, identifier)
        path = self.history.directory / 'checkpoints.sqlite3'
        if not path.exists():
            return None
        conn = _sqlite.connect(str(path))
        try:
            row = conn.execute('SELECT checkpoint_id FROM checkpoints WHERE thread_id=? '
                               'ORDER BY rowid DESC LIMIT 1', (thread,)).fetchone()
            return row[0] if row else None
        except Exception:
            return None
        finally:
            conn.close()

    STALL_SECONDS = 120

    def _stall_check(self, bridge, now=None, limit=None):
        """执行生命周期保护：长时间没有进展就取消本次运行，避免无限占用决策权。

        返回 True 表示已按停滞处理（取消 + 审计）。
        """
        import time as _time
        now = now if now is not None else _time.monotonic()
        limit = self.STALL_SECONDS if limit is None else limit
        last = getattr(bridge, 'last_progress', None) or getattr(bridge, 'start', now)
        if bridge.cancelled.is_set() or bridge.finished:
            return False
        if now - last < limit:
            return False
        bridge.cancelled.set()
        try:
            bridge.engine.stop_event.set()
        except Exception:
            pass
        self.history.event(getattr(bridge, 'task_id', None),
                           {'kind': 'run_stalled', 'run_id': getattr(bridge, 'run_id', None),
                            'idle_seconds': round(now - last, 1), 'limit_seconds': limit,
                            'replayed': False})
        return True

    def _stall_watch(self, bridge, stop):
        import time as _time
        while not stop.wait(5):
            try:
                if self._stall_check(bridge):
                    return
            except Exception:
                return

    def pending_work(self):
        """当前是否存在“需要决策”的可执行工作。

        只统计目标仍可调度的可认领/已排队事件；目标已完成产生的通知不算工作。
        """
        from .scheduler import parallel_limit
        with self.history.db() as db:
            claimable = db.execute(
                "SELECT COUNT(*) FROM event_inbox e JOIN task_routes r ON r.task_id=e.task_id "
                "WHERE e.state='received' AND r.state='queued' "
                "AND e.type IN ('web.message','web.continue','task.wake')").fetchone()[0]
            deferred = db.execute(
                "SELECT COUNT(*) FROM event_inbox e JOIN task_routes r ON r.task_id=e.task_id "
                "WHERE e.state='deferred' AND r.state='queued' "
                "AND e.error IN ('ordinary_switch_paused','capacity','model_loop_busy','model_loop_stale')").fetchone()[0]
        # 同一个循环可能同时持有桥接与预留，相加会重复计数；
        # 唯一性由 model_loop_lease 保证，这里只需要“是否有人占用”。
        busy = self.bridges.count() > 0 or bool(self.bridges.reservations())
        running = self.control.mode() in {'running', 'resume_requested'}
        return {'claimable': claimable, 'deferred': deferred, 'busy': busy,
                'controller_running': running, 'capacity': parallel_limit(self.history),
                'actionable': claimable + deferred}

    def _unknown_recovery_tasks(self):
        with self.control.db() as db:
            pending = {row[0] for row in db.execute("SELECT DISTINCT task_id FROM actions WHERE state='unknown'")}
        if not pending:
            return set()
        with self.history.db() as db:
            requested = {row[0] for row in db.execute(
                "SELECT e.task_id FROM event_inbox e JOIN task_routes r ON r.task_id=e.task_id "
                "WHERE e.generation=? AND e.state='received' AND e.type='web.continue' AND r.state='queued'",
                (self.history.conversation_id,),
            )}
        return pending & requested

    def wake_if_idle(self, wait=False):
        """空闲唤醒：只在“有可执行工作 + 控制器允许 + 没有活跃决策循环”时推进一次。

        多个事件到达只会合并成一次调用，不会为每条事件启动一个循环。
        """
        work = self.pending_work()
        recovery = self.control.mode() == 'unknown' and bool(self._unknown_recovery_tasks())
        if (not work['controller_running'] and not recovery) or not work['actionable']:
            self._tick_timers()
            reason = 'no_actionable_work' if work['controller_running'] else 'controller_not_running'
            self._accept_observation('wake_declined', reason=reason, claimable=work['claimable'],
                                     deferred=work['deferred'], busy=work['busy'])
            return {'woke': False, 'reason': reason, 'work': work}
        if work['busy']:
            self._tick_timers()
            self._accept_observation('wake_declined', reason='loop_active',
                                     claimable=work['claimable'], deferred=work['deferred'],
                                     busy=work['busy'], bridges=self.bridges.count(),
                                     reserved=len(self.bridges.reservations() or []))
            return {'woke': False, 'reason': 'loop_active', 'work': work}
        if work['deferred']:
            self.runtime.release_deferred_reason('capacity')
            self.runtime.release_deferred_reason('model_loop_busy')
        started = self.dispatch_once(wait=wait)
        self._accept_observation('wake_dispatched' if started else 'wake_no_dispatch',
                                 claimable=work['claimable'], capacity=work['capacity'])
        if started:
            self.history.event(None, {'kind': 'scheduler_wake',
                                      'reason': 'idle_with_actionable_work',
                                      'claimable': work['claimable'],
                                      'deferred': work['deferred']})
        return {'woke': bool(started), 'reason': 'dispatched' if started else 'dispatch_declined',
                'work': work}

    TERMINATION_TIMEOUT = 30

    def _track_termination(self, task, thread):
        """停止后的退出确认：cancel_requested → terminated / termination_unconfirmed。

        关键点：不能只看 task_threads 里还有没有线程——线程会在自己的 finally 里
        把自己 pop 掉，字典为空不代表线程已退出。这里保留线程对象引用并 join。
        """
        self.termination[task] = {'state': 'cancel_requested', 'thread': thread,
                                  'since': time.time()}

        def watch():
            thread.join(timeout=self.TERMINATION_TIMEOUT)
            info = self.termination.get(task) or {}
            if info.get('thread') is not thread:
                return
            if thread.is_alive():
                info['state'] = 'termination_unconfirmed'
                self.history.event(task, {'kind': 'termination_unconfirmed',
                                          'seconds': self.TERMINATION_TIMEOUT, 'replayed': False})
                # 继续观察：旧线程真正退出后必须解除阻断，否则安全保护会变成永久停机。
                while thread.is_alive():
                    thread.join(timeout=1.0)
                if (self.termination.get(task) or {}).get('thread') is thread:
                    info['state'] = 'terminated'
                    self.history.event(task, {'kind': 'terminated',
                                              'after': 'unconfirmed', 'replayed': False})
            else:
                info['state'] = 'terminated'
                self.history.event(task, {'kind': 'terminated', 'replayed': False})

        threading.Thread(target=watch, daemon=True, name='acma-term-' + (task or '')[-8:]).start()

    def unconfirmed_terminations(self):
        return {task: info for task, info in self.termination.items()
                if info.get('state') == 'termination_unconfirmed'}

    def allowlist(self, strict=False):
        """运行时白名单：非空时只允许这些目标被认领（调度循环同样受限）。

        `strict=True` 时把"读不出来"与"没有白名单"区分开：调用方（验收派发）
        必须能 fail-closed，而不是把异常当成"无限制"。
        """
        try:
            with self.history.db() as db:
                row = db.execute("SELECT value FROM settings WHERE key='dispatch_allowlist'").fetchone()
        except Exception:
            if strict:
                raise
            return None
        if not row or not row[0]:
            return None
        return {item.strip() for item in str(row[0]).split(',') if item.strip()}

    def set_allowlist(self, tasks, expected=None):
        """原子设置调度白名单；必须在任何认领之前完成。

        验收要求"只允许两个测试目标被调度"：白名单写入是一个事务，
        设置前已存在的事件不会被提前认领；`expected` 用来核对写入的就是
        这一批目标，防止写错集合后仍继续跑。
        """
        tasks = [task for task in (tasks or []) if task]
        if expected is not None and set(tasks) != set(expected):
            raise ValueError('白名单与预期目标不一致')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("INSERT INTO settings(key,value) VALUES('dispatch_allowlist',?) "
                       'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (','.join(tasks),))
            db.execute('COMMIT')
        return self.allowlist()

    def start_acceptance(self, tasks, total_calls=8, seconds=300, expected=None,
                         note=None, armed_by=None):
        """开启一次受控验收：白名单 + 总预算 + 旧值快照在**一个事务**里生效。

        只影响列出的目标；生产默认不写这块记录。可逆：`stop_acceptance()`。
        不改任何与模型路径相关的生产设置——不计入总数的路径改在专用验收实例里
        直接不启动（见 docs/p4/samg-3e-acceptance.md）。
        """
        tasks = [task for task in tasks if task]
        if expected is not None and set(tasks) != set(expected):
            raise ValueError('验收目标与预期不一致')
        # 共享准入：arm 预留直到 active 已原子落账；失败在 finally 释放。
        from .planner_gate import arm_reservation
        try:
            reservation = arm_reservation('arm:%s' % id(self))
            reservation.__enter__()
        except RuntimeError:
            raise ValueError('有在途的候选规划，暂不能开启验收：planner_inflight')
        try:
            with self.lock:
                status = self.acceptance.open(tasks, total_calls, seconds, note=note,
                                              armed_by=armed_by)
            self._accept_arm_diagnostics()
            if sorted(status['tasks']) != sorted(tasks):
                raise ValueError('验收目标与写入记录不一致')
            if status['allowlist'] != sorted(tasks):
                raise ValueError('白名单与验收目标不一致')
            return status
        finally:
            reservation.__exit__(None, None, None)

    def stop_acceptance(self):
        """结束验收：核实在途、精确恢复原白名单与设置（保留关闭状态的历史行）。"""
        self.flush_accept_observations('stop_acceptance')
        self._accept_armed_cache = False
        with self.lock:
            return self.acceptance.close()

    def acceptance_status(self):
        return self.acceptance.status()

    # ---------- 同一实例内的受保护验收入口（路线 B） ----------
    def model_paths_policy(self):
        """辅助模型路径的**唯一判定点**。

        运行路径（收尾摘要、技能学习、经验草案）与验收核对都读这一个函数，
        因此"验收里辅助调用真的没发生"不是靠标志位声明，而是两条路共用同一判定。
        armed 的来源是账本里的验收行（不只是内存标志），所以崩溃重启后依然 fail-closed。
        """
        from .console_settings import summary_model_enabled
        try:
            ledger_armed = bool(self.acceptance.status()['active'])
        except Exception:
            ledger_armed = True          # 读不出来就按"已开启"处理，宁可不跑辅助调用
        armed = ledger_armed or self._acceptance_aux is not None
        reflection = getattr(self.reflection, 'settings', None)
        return {'acceptance_armed': armed,
                'summary': (not armed) and summary_model_enabled(self.history),
                'skill_learning': (not armed) and bool(
                    self.history.library().settings()['auto_learning']),
                'experience_drafts': not armed,
                'reflection': bool(getattr(reflection, 'enabled', False)),
                'reflection_busy': self._reflection_busy()}

    def _reflection_busy(self):
        busy = getattr(self.reflection, 'busy', None)
        if busy is None:
            thread = getattr(self.reflection, '_thread', None)
            return 0 if not (thread and thread.is_alive()) else 1
        try:
            value = busy()
        except Exception:
            return 1                     # 判断不了就当有在途，避免误开
        return 1 if value is None else int(value)

    def _reinforce_acceptance_after_restart(self):
        """重启后若验收仍是 active：在内存里关掉辅助路径（不写生产设置）。"""
        try:
            active = bool(self.acceptance.status()['active'])
        except Exception:
            return
        if not active:
            return
        from .memory_pipeline import ReflectionSettings
        if self._acceptance_aux is None:
            self._acceptance_aux = {'reflection_settings': getattr(self.reflection, 'settings', None)}
        self.reflection.settings = ReflectionSettings({'enabled': False, 'mode': 'off'})
        self.reflection.closed = True
        self.history.event(None, {'kind': 'acceptance_failclosed_after_restart',
                                  'summary': self.model_paths_policy()})

    def _acceptance_inflight(self):
        with self.control.db() as db:
            actions = db.execute("SELECT COUNT(*) FROM actions WHERE state IN "
                                 "('queued','running','unknown')").fetchone()[0]
        with self.history.db() as db:
            claimed = db.execute("SELECT COUNT(*) FROM event_inbox WHERE state='claimed'").fetchone()[0]
            runs = db.execute("SELECT COUNT(*) FROM task_runs WHERE state IN "
                              "('running','reporting')").fetchone()[0]
        return {'actions': actions, 'claimed': claimed, 'runs': runs}

    def acceptance_verification(self):
        """从运行中的实例读回真实状态，而不是读"我们设置了什么"。"""
        policy = self.model_paths_policy()
        inflight = self._acceptance_inflight()
        status = self.acceptance.status()
        allowlist = self.allowlist()
        targets = set(status['tasks'])
        checks = {
            'controller_paused': self.control.mode() == 'paused',
            'no_inflight_actions': inflight['actions'] == 0,
            'no_claimed_events': inflight['claimed'] == 0,
            'no_active_runs': inflight['runs'] == 0,
            'summary_disabled': policy['summary'] is False,
            'skill_learning_disabled': policy['skill_learning'] is False,
            'experience_drafts_disabled': policy['experience_drafts'] is False,
            'reflection_disabled': policy['reflection'] is False,
            'reflection_idle': policy['reflection_busy'] == 0,
            'allowlist_is_exactly_the_targets': allowlist == targets,
            'budget_armed': bool(status['active']) and status['total_calls'] is not None,
            'provider_retries': 'inside_counted_dispatch',
        }
        return {'checks': checks,
                'ok': all(value is True for key, value in checks.items()
                          if key != 'provider_retries'),
                'policy': policy, 'inflight': inflight, 'acceptance': status,
                'allowlist': sorted(allowlist or [])}

    _samg4_fixture = None

    def _stage_samg4_fixture(self, goals, tasks, coordinate_token_injection=None):
        """受保护 arm 内的 SAMG-4B 预暂存：只为本批第二个目标准备一条确定性候选。

        仅显式 opt-in 时调用；本地确定性 adapter（零模型、零 guest），不扫队列、
        不改影子 planner gate；失败按 scoped 清理本次新建作业，不重放。
        """
        if not (_is_samg4_goal_pair(goals[0], goals[1])):
            raise ValueError('samg4_fixture_only_native_markers')

        def _ident(value):
            return value.get('id') if isinstance(value, dict) else value

        first, second = _ident(tasks[0]), _ident(tasks[1])
        if not first or not second:
            raise ValueError('samg4_fixture_task_ids_missing')
        status = self.acceptance.status() or {}
        batch_id = status.get('batch_id')
        members = {str(_ident(x)) for x in (status.get('tasks') or [])}
        if not status.get('active') or not batch_id:
            raise ValueError('samg4_fixture_batch_missing')
        if {str(first), str(second)} - members:
            raise ValueError('samg4_fixture_batch_mismatch')

        from .candidate_bridge import accept as _accept
        from .candidate_planner import CandidatePlanner
        from .scheduler_steps import StepStore

        StepStore(self.history)          # 建 scheduler schema（不生成任何实际步骤）

        mode = 'coordinate' if _is_coordinate_pair(goals[0], goals[1]) else 'token'

        def _local_adapter(context):
            return {'steps': [{'id': 'cand-1',
                               'title': (_COORD_STEP_TITLE if mode == 'coordinate' else
                                         '定位 B 窗口、完成一次 token 点击并在同窗独立回读确认已点击；'
                                         '保持步骤在本轮不完成，交回 A 后由第三次唤醒做新鲜只读验证'),
                               'depends_on': []}]}

        worker = CandidatePlanner(self.history, _local_adapter)
        job = worker.enqueue_plan_job(second)
        job_id = (job or {}).get('job_id')
        if not job_id:
            raise ValueError('samg4_fixture_enqueue_failed')
        try:
            result = worker.run_once(job_id=job_id)
            if ((result or {}).get('status') != 'done'
                    or (result or {}).get('job_id') != job_id):
                raise ValueError('samg4_stage_failed:%r' % (result,))
            saved = _accept(self.history, job_id, enabled=True)
            if (saved or {}).get('result') != 'saved':
                raise ValueError('samg4_accept_failed:%r' % (saved,))
            with self.history.db() as db:
                row = db.execute("SELECT value FROM settings "
                                 "WHERE key='conversation_id'").fetchone()
                generation = str(row[0]) if row else str(self.history.conversation_id)
            self._samg4_fixture = {'batch_id': batch_id, 'generation': generation,
                                   'mode': mode,
                                   'coordinate_token_injection': coordinate_token_injection,
                                   'goal_a': first, 'goal_b': second, 'job_id': job_id,
                                   'plan_revision': (result or {}).get('plan_revision'),
                                   'step_id': 'cand-1'}
            return self._samg4_fixture
        except Exception:
            self._discard_samg4_fixture(job_id)
            raise

    def _discard_samg4_fixture(self, job_id=None):
        """只清理本次预暂存产生的候选行；不动其它批、不动已采纳账本。"""
        job_id = job_id or (self._samg4_fixture or {}).get('job_id')
        self._samg4_fixture = None
        if not job_id:
            return
        with self.history.db() as db:
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if 'candidate_ready_steps' in tables:
                db.execute('DELETE FROM candidate_ready_steps WHERE job_id=?', (job_id,))
            if 'candidate_plans' in tables:
                db.execute('DELETE FROM candidate_plans WHERE job_id=?', (job_id,))
            if 'candidate_jobs' in tables:
                db.execute('DELETE FROM candidate_jobs WHERE job_id=?', (job_id,))

    def _active_samg4_binding(self, identifier):
        """本批 SAMG-4B 绑定判定：严格同批/同代/allowlist，缺失或异常一律 fail closed。"""
        binding = getattr(self, '_samg4_fixture', None)
        if not binding:
            return None
        expected = {str(binding.get('goal_a')), str(binding.get('goal_b'))}
        if str(identifier) not in expected:
            return None
        try:
            status = self.acceptance.status() or {}
            if not status.get('active'):
                return None
            if status.get('batch_id') != binding.get('batch_id'):
                return None
            if str(self.history.conversation_id) != str(binding.get('generation')):
                return None
            tasks = {str(x) for x in (status.get('tasks') or [])}
            allow = {str(x) for x in (status.get('allowlist') or [])}
            if tasks != expected or allow != expected:
                return None
            if self.acceptance.gate(identifier) is not None:
                return None
        except Exception:
            return None
        return binding

    def _maybe_adopt_samg4(self, bridge, identifier, run):
        """本批 SAMG-4B 绑定存在时，在首个模型调用前完成真实采纳（默认关闭则立即返回）。"""
        binding = self._active_samg4_binding(identifier)
        if not binding:
            return None
        if identifier != binding.get('goal_b'):
            return None
        if getattr(self, 'active', None) is not bridge:
            return None
        token = getattr(bridge, 'lease_token', None)
        if (getattr(bridge, 'task_id', None) != identifier
                or getattr(bridge, 'run_id', None) != run or not token):
            return None
        conditions = {'cand-1': {
            'entry_condition': '控制器运行并绑定本批 B 窗口',
            'completion_condition': (
                '完成一次 screenshot_pixels 坐标点击（绑定新鲜 capture，无 token）并在同窗独立回读'
                '确认标题为“已点击”，随后保持步骤可恢复（不标记完成），把控制交回 A'
                if str((binding or {}).get('mode')) == 'coordinate'
                else '完成一次 token 点击并在同窗独立回读确认标题为“已点击”，'
                     '随后保持步骤可恢复（不标记完成），把控制交回 A')}}
        from .adoption import adopt_into_run
        try:
            outcome = adopt_into_run(self, bridge, binding['job_id'], run, token,
                                     conditions, enabled=True)
        except Exception as error:
            self.history.event(identifier, {'kind': 'samg4_adopt_failed',
                                            'run_id': run, 'job_id': binding['job_id'],
                                            'reason': str(error)[:200]})
            return None
        reason = (outcome or {}).get('reason') if isinstance(outcome, dict) else None
        self.history.event(identifier, {'kind': 'samg4_adopt',
                                        'run_id': run, 'job_id': binding['job_id'],
                                        'result': (outcome or {}).get('result'),
                                        'outcome': (outcome or {}).get('outcome')
                                        if isinstance(outcome, dict) else None,
                                        'reason': reason})
        return outcome

    # ---- 普通任务单候选采纳（默认关闭；与验收 fixture 互斥）----

    def _ordinary_adopt_enabled(self):
        try:
            return self.history.setting('ordinary_adopt_enabled', False) is True
        except Exception:
            return False

    def _ordinary_stage_enabled(self):
        try:
            return self.history.setting('ordinary_candidate_stage_enabled', False) is True
        except Exception:
            return False

    def _schedule_ordinary_stage(self, identifier):
        """普通任务持久登记后，按 task/代去重地排队一次候选制备（默认关）。"""
        if not self._ordinary_stage_enabled():
            return None
        generation = str(self.history.conversation_id)
        key = (str(identifier), generation)
        with self._candidate_lock:
            if getattr(self, '_candidate_closed', False):
                return None
            if key in self._candidate_seen:
                return None
            if len(self._candidate_seen) >= self._candidate_queue_limit:
                try:
                    self.history.event(identifier, {'kind': 'ordinary_candidate_stage',
                                                    'status': 'queue_full'})
                except Exception:
                    pass
                return None
            self._candidate_seen.add(key)
            adapter = getattr(self, 'candidate_adapter', None)
            if adapter is None:
                adapter = self._candidate_adapter_from_config()
            if adapter is None:
                try:
                    self.history.event(identifier, {'kind': 'ordinary_candidate_stage',
                                                    'status': 'no_adapter'})
                except Exception:
                    pass
                return None
            self._candidate_adapter = adapter
            if self._candidate_executor is None:
                from concurrent.futures import ThreadPoolExecutor
                self._candidate_executor = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix='acma-candidate')
            return self._candidate_executor.submit(self._stage_ordinary_candidate,
                                                   identifier, generation)

    def _ensure_step_projection(self):
        """载入既有 StepStore 投影；缺表时 planner 会 OperationalError。"""
        try:
            from .scheduler_steps import StepStore
            StepStore(self.history)
            return True
        except Exception:
            return False

    def _candidate_adapter_from_config(self):
        """复用既有 planner_adapter 工厂；未开启时不构建任何模型。"""
        try:
            from .planner_shadow import _adapter_enabled
            if not _adapter_enabled(self.history):
                return None
            from .planner_adapter import build_model_adapter
            return build_model_adapter(self.history)
        except Exception:
            return None

    def _stage_ordinary_candidate(self, identifier, generation):
        """只为本 task/goal/代 制备：enqueue → run_once(job_id) → 校验后 accept。"""
        import uuid
        from .candidate_planner import CandidatePlanner
        from . import candidate_bridge
        adapter = getattr(self, '_candidate_adapter', None)
        if adapter is None:
            return None
        status, job_id = None, None
        try:
            if getattr(self, '_candidate_closed', False):
                return None
            self._ensure_step_projection()   # 载入 scheduler_goals 投影（既有 StepStore）
            planner = CandidatePlanner(self.history, adapter,
                                       worker_id='ordinary-%s' % uuid.uuid4().hex[:8])
            job = planner.enqueue_plan_job(identifier)
            if not job:
                status = 'not_schedulable'
                return None
            job_id = job.get('job_id') if isinstance(job, dict) else None
            if not job_id:
                status = 'no_job'
                return None
            result = planner.run_once(job_id=job_id)
            status = (result or {}).get('status')
            if status != 'done':
                return result
            # 只对“同 job / 同 goal / 同代”且确实产出的结果做落库
            with self.history.db() as db:
                row = db.execute('SELECT goal_id, state FROM candidate_jobs WHERE job_id=?',
                                 (job_id,)).fetchone()
            if row is None or str(row['goal_id']) != str(identifier) or row['state'] != 'done':
                status = 'job_identity_mismatch'
                return None
            if str(self.history.conversation_id) != generation:
                status = 'stale_generation'
                return None
            # 运行中被关闭/关开关：迟到结果不得发布（adapter 已返回，仍未落库）
            if getattr(self, '_candidate_closed', False):
                status = 'closed_before_publish'
                return None
            if not self._ordinary_stage_enabled():
                status = 'disabled_before_publish'
                return None
            if not self._ordinary_stage_enabled():
                status = 'disabled_before_publish'
                return None
            try:
                if (self.acceptance.status() or {}).get('active'):
                    status = 'acceptance_active_before_publish'
                    return None
            except Exception:
                status = 'acceptance_unknown_before_publish'
                return None
            accepted = candidate_bridge.accept(self.history, job_id, enabled=True)
            try:
                self.history.event(identifier, {'kind': 'ordinary_candidate_accept',
                                                'result': (accepted or {}).get('result'),
                                                'job_id': job_id})
            except Exception:
                pass
            return {'status': status, 'accept': accepted}
        except Exception as error:
            status = 'error:%s:%s' % (type(error).__name__, str(error)[:60])
            return None
        finally:
            try:
                self.history.event(identifier, {'kind': 'ordinary_candidate_stage',
                                                'status': status or 'unknown',
                                                'job_id': job_id})
            except Exception:
                pass

    def _shutdown_candidate_worker(self, timeout=5.0):
        with self._candidate_lock:
            self._candidate_closed = True
            executor, self._candidate_executor = self._candidate_executor, None
        if executor is None:
            return True
        executor.shutdown(wait=False, cancel_futures=True)
        return True

    def _install_candidate_hook(self):
        """在 task 持久登记之后挂一次异步制备，不改变 submit 的返回路径。"""
        runtime = getattr(self, 'runtime', None)
        receive = getattr(runtime, 'receive', None)
        if receive is None or getattr(receive, '_candidate_hook', False):
            return False
        owner = self

        def wrapped(*args, **kwargs):
            task_id = receive(*args, **kwargs)
            try:
                owner._schedule_ordinary_stage(task_id)
            except Exception:
                pass
            return task_id

        wrapped._candidate_hook = True
        runtime.receive = wrapped
        return True

    def _ordinary_candidate(self, identifier, generation):
        """返回 `(job_id, steps, reason)`：steps 为同一计划的就绪步骤（多步不算歧义）。"""
        try:
            with self.history.db() as db:
                rows = [dict(r) for r in db.execute(
                    'SELECT s.job_id, s.step_id, s.title, s.generation, j.state, j.goal_id '
                    'FROM candidate_ready_steps s JOIN candidate_jobs j ON j.job_id = s.job_id '
                    'WHERE s.goal_id=? ORDER BY s.job_id, s.step_id', (identifier,))]
        except Exception:
            return None, None, 'candidate_tables_missing'
        if not rows:
            return None, None, 'no_candidate_ready'
        jobs = {}
        for row in rows:
            jobs.setdefault(row['job_id'], []).append(row)
        for job_id, steps in jobs.items():
            first = steps[0]
            if str(first.get('goal_id') or '') != str(identifier):
                continue
            if str(first.get('generation') or '') != str(generation):
                return None, None, 'candidate_stale_generation'
            if str(first.get('state') or '') != 'done':
                return None, None, 'candidate_not_done'
        if len(jobs) > 1:
            return None, None, 'candidate_ambiguous'
        job_id = next(iter(jobs))
        return job_id, jobs[job_id], None

    # ---- World 投影（默认关闭；只消费本 run 已持久化的受支持回执）----

    def _world_projection_enabled(self):
        try:
            return self.history.setting('world_projection_enabled', False) is True
        except Exception:
            return False

    def _project_run_world_state(self, identifier, run):
        """把本 run 的受支持 native_tool_result 投影到同 scope 的 WorldState。

        默认关闭：关闭时零读写、不创建库。开启时逐条 `project_event(seq, ...)`，
        身份核对由 projector 用账本自身完成（task/run/step 精确匹配）；任何异常
        只记有界事件，不阻塞收尾。
        """
        if not self._world_projection_enabled():
            return None
        try:
            from .world_state import WorldState
            from .world_state_projection import SUPPORTED_TOOLS, WorldStateProjector
            knowledge = self.history.knowledge()
            config = getattr(knowledge, 'config', {}) or {}
            owner = config.get('owner_id', 'local-owner')
            profile = config.get('profile_id', 'default')
            device = self.history.setting('world_state_device', 'local') or 'local'
            state = WorldState(self.history, device=device, owner=owner, profile=profile)
            projector = WorldStateProjector(self.history, state)
            # 单次有界读取：SQL 里先按 run 与受支持工具过滤再 LIMIT；旧轮次不挡当前 run。
            # 用 json_valid + CASE 跳过历史坏 JSON（不抛错、不误判）；JSON1 不可用时
            # **显式降级**为“本批不投影”并留下可观测事件，不用依赖空格形态的朴素 LIKE。
            # SQL 侧先过滤（ORDER/LIMIT 之前）：json_valid 保护，json_extract 取
            # run/tool 精确匹配；JSON1 不可用时显式降级为“不投影”并留证据。
            placeholders = ','.join('?' * len(SUPPORTED_TOOLS))
            with self.history.db() as db:
                try:
                    probe = db.execute("SELECT json_valid('{}')").fetchone()
                except Exception:
                    probe = None
                if not (bool(probe) and int(probe[0]) == 1):
                    self.history.event(identifier, {'kind': 'world_projection_unavailable',
                                                    'run_id': run,
                                                    'reason': 'sqlite_json_unavailable'})
                    return None
                sql = ("SELECT seq, data FROM events WHERE task_id=? AND kind='native_tool_result' "
                       "AND CASE WHEN json_valid(data) THEN ("
                       "coalesce(json_extract(data,'$.run_id'),'')=? AND "
                       "coalesce(json_extract(data,'$.tool'),'') IN (" + placeholders + ") "
                       ") ELSE 0 END ORDER BY seq LIMIT 200")
                rows = [dict(r) for r in db.execute(
                    sql, tuple([identifier, run] + list(SUPPORTED_TOOLS)))]
            projected = duplicated = skipped = 0
            for row in rows:
                try:
                    import json as _json
                    body = _json.loads(row['data'] or '{}')
                except Exception:
                    continue
                if body.get('tool') not in SUPPORTED_TOOLS:
                    continue
                # 严格身份：必须带本 run 且与本次 run 精确一致；空/错 ID 一律不投
                receipt_run = body.get('run_id')
                if not receipt_run or str(receipt_run) != str(run):
                    skipped += 1
                    continue
                try:
                    result = projector.project_event(row['seq'], expected_task_id=identifier,
                                                     expected_run_id=run)
                except Exception as error:
                    # 单条回执无法解析/投影：只记有界原因并跳过，不阻塞其余回执与收尾
                    skipped += 1
                    self.history.event(identifier, {'kind': 'world_projection_skipped',
                                                    'run_id': run, 'seq': row['seq'],
                                                    'reason': str(error)[:120]})
                    continue
                status = (result or {}).get('status')
                if (result or {}).get('duplicated_observation'):
                    duplicated += 1
                elif status == 'applied':
                    projected += 1
                else:
                    skipped += 1
            self.history.event(identifier, {'kind': 'world_projection',
                                            'run_id': run, 'projected': projected,
                                            'skipped': skipped,
                                            'scope': {'owner': owner, 'profile': profile,
                                                      'device': device}})
            return {'projected': projected, 'duplicated': duplicated, 'skipped': skipped}
        except Exception as error:
            try:
                self.history.event(identifier, {'kind': 'world_projection_failed',
                                                'run_id': run,
                                                'reason': str(error)[:160]})
            except Exception:
                pass
            return None

    def _maybe_adopt_ordinary(self, bridge, identifier, run, event=None):
        """普通用户任务的首个非 continued run：首模型前消费**唯一**已暂存候选。

        默认关闭；关闭时零额外读写。验收 fixture 优先且互斥；任何不确定都只记
        有界诊断事件、不写计划、不阻塞模型。
        """
        if not self._ordinary_adopt_enabled():
            return None
        try:
            if self._active_samg4_binding(identifier):
                return None
            if (self.acceptance.status() or {}).get('active'):
                return None
        except Exception:
            return None
        if not isinstance(event, dict) or event.get('type') != 'web.message':
            return None
        if getattr(self, 'active', None) is not bridge:
            return None
        token = getattr(bridge, 'lease_token', None)
        if (getattr(bridge, 'task_id', None) != identifier
                or getattr(bridge, 'run_id', None) != run or not token):
            return None
        generation = str(self.history.conversation_id)
        job_id, steps, reason = self._ordinary_candidate(identifier, generation)
        if job_id is None:
            if reason != 'no_candidate_ready':
                self.history.event(identifier, {'kind': 'ordinary_adopt_rejected',
                                                'run_id': run, 'reason': str(reason)[:48]})
            return None
        conditions = {}
        for step in steps:
            step_id = step['step_id']
            conditions[step_id] = {
                'entry_condition': '控制器运行且该任务 run 处于首个非续接回合',
                'completion_condition': str(step.get('title') or '按候选计划完成该步骤')[:200]}
        from .adoption import adopt_into_run
        try:
            outcome = adopt_into_run(self, bridge, job_id, run, token, conditions,
                                     enabled=True)
        except Exception as error:
            self.history.event(identifier, {'kind': 'ordinary_adopt_failed', 'run_id': run,
                                            'job_id': job_id,
                                            'reason': str(error)[:200]})
            return None
        verdict = (outcome or {}).get('outcome') if isinstance(outcome, dict) else None
        self.history.event(identifier, {'kind': 'ordinary_adopt', 'run_id': run,
                                        'job_id': job_id, 'outcome': verdict,
                                        'reason': (outcome or {}).get('reason')
                                        if isinstance(outcome, dict) else None,
                                        'steps': len(steps)})
        return outcome

    def _drop_fixture_command_ack(self, action, arguments, reply):
        scope = self._command_ack_fixture
        if not scope or scope["used"] or not action or action["task_id"] != scope["task_id"]:
            return None
        if (arguments.get("script") != scope["script"] or arguments.get("command_api_version") != 2
                or arguments.get("persistent") is not False or arguments.get("env") != {}):
            return None
        budget = self.acceptance.status()
        if (not budget["active"] or budget.get("batch_id") != scope["batch_id"]
                or budget["remaining_seconds"] <= 0):
            return None
        job = reply.get("command", {})
        if (job.get("job_id") != action["id"] or job.get("state") != "starting"
                or not reply.get("response_file") or not reply.get("request_id")):
            return None
        scope["used"] = True
        audit = {"kind": "p3_command_ack_fault_injected", "batch_id": scope["batch_id"],
                 "action_id": action["id"], "run_id": (action.get("identity") or {}).get("run_id"),
                 "guest_job_id": job["job_id"], "guest_ack_state": job["state"],
                 "transport_request_id": reply["request_id"], "raw_response_file": reply["response_file"]}
        self.history.event(action["task_id"], audit)
        return {"job_id": action["id"], "dispatched": True, "no_retry": True,
                "error": "Controlled P3 fault: guest start acknowledgement withheld; query original job",
                "fault_injection": audit}

    def arm_acceptance(self, goals, total_calls=8, seconds=300, *, samg4_fixture=False,
                   coordinate_token_injection=None, command_ack_fault_nonce=None):
        """受保护入口：核对 → 两目标 → 原子写名单+预算 → 读回核对。

        要求：控制器暂停、无在途动作/运行/认领、没有已开启的验收。
        失败时只撤销**本次新建且未派发**的合成任务，绝不关闭别人开启的验收；
        与 claim/arm/disarm/resume 共用 execution_lock，不会并发互相关闭。
        """
        from .memory_pipeline import ReflectionSettings
        goals = [goal for goal in (goals or []) if goal and goal.strip()]
        if coordinate_token_injection is not None:
            if not samg4_fixture or not _is_coordinate_pair(goals[0], goals[1]):
                raise ValueError('coordinate_token_injection_requires_coordinate_fixture')
        if len(goals) != 2:
            raise ValueError('验收只允许两个目标：收到 %d 个' % len(goals))
        command_script = None
        if command_ack_fault_nonce is not None:
            command_script = command_ack_fixture_script(command_ack_fault_nonce)
            if samg4_fixture or command_script not in goals[0] or command_script in goals[1]:
                raise ValueError("Command acknowledgement fixture must match the first acceptance goal only")
        with self.execution_lock:                       # 与 dispatch_once 互斥
            if self.control.mode() != 'paused':
                raise ValueError('控制器未暂停（%s）；先把控制器暂停再开启验收' % self.control.mode())
            inflight = self._acceptance_inflight()
            if any(inflight.values()):
                raise ValueError('仍有在途动作/运行/认领：%r' % inflight)
            if self.acceptance.status()['active']:
                raise ValueError('acceptance_already_active')
            previous_reflection = getattr(self.reflection, 'settings', None)
            opened = False
            tasks = []
            from .planner_gate import arm_reservation
            reservation = arm_reservation('arm:http:%s' % id(self))
            try:
                reservation.__enter__()          # 预留必须在建任务/开验收之前
            except RuntimeError:
                raise ValueError('有在途的候选规划，暂不能开启验收：planner_inflight')
            try:
              with self.lock:
                self._acceptance_aux = {'reflection_settings': previous_reflection}
                try:
                    self.reflection.settings = ReflectionSettings({'enabled': False, 'mode': 'off'})
                    self.reflection.closed = True
                    tasks = [self.submit(goal) for goal in goals]
                    self.acceptance.open(tasks, total_calls, seconds, armed_by='in-process')
                    opened = True
                    self._accept_arm_diagnostics()
                    verification = self.acceptance_verification()
                    if not verification['ok']:
                        raise ValueError('验收核对未通过：%r' % verification['checks'])
                    if samg4_fixture:
                        self._stage_samg4_fixture(goals, tasks,
                                   coordinate_token_injection=coordinate_token_injection)
                    if command_script:
                        self._command_ack_fixture = {"used": False, "task_id": tasks[0],
                                                     "batch_id": verification["acceptance"]["batch_id"],
                                                     "script": command_script}
                except Exception:
                    # 只回滚本次自己开启的验收：先精确还原白名单与设置，再删掉这条
                    # 记录（预算从未消费），否则下一次 arm 会被"记录已存在"挡住。
                    # 绝不碰别人的验收。
                    if opened:
                        try:
                            self.acceptance.close()
                        except Exception:
                            pass
                        try:
                            self.acceptance.clear()
                        except Exception:
                            pass
                    self._discard_synthetic(tasks)
                    self._discard_samg4_fixture()
                    self._command_ack_fixture = None
                    if previous_reflection is not None:
                        self.reflection.settings = previous_reflection
                    self._acceptance_aux = None
                    raise
            finally:
                reservation.__exit__(None, None, None)   # 成功或失败都释放预留
        # 只读回执：让"本批是否真的预暂存了 SAMG-4b 候选"可被外部核对，
        # 不再依赖内存私有属性。默认关闭时为 None，不改变任何既有字段。
        staged = getattr(self, '_samg4_fixture', None)
        staging = None
        if staged:
            staging = {'staged': True, 'batch_id': staged.get('batch_id'),
                       'goal_b': staged.get('goal_b'), 'job_id': staged.get('job_id'),
                       'step_id': staged.get('step_id')}
            injected = staged.get('coordinate_token_injection')
            if injected is not None:
                # 只回显 opt-in 的注入 scope，不暴露内部 binding。
                staging['coordinate_token_injection'] = {
                    'pid': injected.get('pid'), 'window_id': injected.get('window_id')}
        return {'tasks': tasks, 'verification': verification, 'samg4_fixture': staging}

    def _discard_synthetic(self, tasks):
        """撤销本次新建、且从未被派发的合成任务（有 run/认领就拒绝，留给人工核对）。"""
        tasks = [task for task in tasks if task]
        if not tasks:
            return
        with self.history.db() as db:
            for task in tasks:
                runs = db.execute('SELECT COUNT(*) FROM task_runs WHERE task_id=?',
                                  (task,)).fetchone()[0]
                claimed = db.execute("SELECT COUNT(*) FROM event_inbox WHERE task_id=? AND "
                                     "state IN ('claimed','deferred')", (task,)).fetchone()[0]
                if runs or claimed:
                    raise ValueError('合成任务已被派发，不能自动撤销：%s' % task)
            for task in tasks:
                db.execute('DELETE FROM event_inbox WHERE task_id=?', (task,))
                db.execute('DELETE FROM task_routes WHERE task_id=?', (task,))
                db.execute('DELETE FROM messages WHERE task_id=?', (task,))
                db.execute('DELETE FROM tasks WHERE id=?', (task,))
        self.history.event(None, {'kind': 'acceptance_synthetic_discarded',
                                  'tasks': tasks, 'action_replayed': False})

    def acceptance_resume(self):
        """验收专用 resume：只做"放开控制器"，不走通用 command 的 paused_by_user 分支。

        与 claim/arm/disarm 共用 execution_lock；放行前核对：已开启验收、控制器暂停、
        无在途动作/认领/运行。
        """
        from .planner_gate import refuse_arm_if_planner_busy
        blocked = refuse_arm_if_planner_busy()
        if blocked:
            raise ValueError('有在途的候选规划，暂不能 resume 验收：%s' % blocked)
        with self.execution_lock:
            status = self.acceptance.status()
            if not status['active']:
                raise ValueError('验收未开启，不能走验收 resume')
            if self.control.mode() == 'running':
                return {'resumed': False, 'reason': 'already_running', 'acceptance': status}
            if self.control.mode() != 'paused':
                raise ValueError('控制器不在暂停态（%s），拒绝验收 resume' % self.control.mode())
            inflight = self._acceptance_inflight()
            if any(inflight.values()):
                raise ValueError('仍有在途动作/运行/认领：%r' % inflight)
            self.control.control('resume_requested')
            policy = self.model_paths_policy()
            if policy['summary'] or policy['experience_drafts'] or policy['reflection']:
                raise ValueError('辅助模型路径没有关掉，拒绝 resume：%r' % policy)
            return {'resumed': True, 'controller': self.control.mode(),
                    'acceptance': self.acceptance.status(), 'policy': policy}

    def disarm_acceptance(self):
        """受保护入口收尾：先暂停、核对在途，挂起本次目标，再恢复白名单与辅助路径。

        未完成的验收目标在白名单还原后**不能**作为普通任务被调度，因此先把它们挂起
        （只改生命周期状态，不删账本）。
        """
        self.flush_accept_observations('disarm_acceptance')
        with self.execution_lock:
            if self.control.mode() != 'paused':
                self.control.control('pause_requested')
            inflight = self._acceptance_inflight()
            if any(inflight.values()):
                raise ValueError('仍有在途动作/运行/认领，不能收尾：%r' % inflight)
            status = self.acceptance.status()
            suspended = [task for task in status['tasks']
                         if self.runtime.suspend_goal(task, 'acceptance_disarmed')]
            previous = (self._acceptance_aux or {}).get('reflection_settings')
            status = self.acceptance.close()
            self._command_ack_fixture = None
            if previous is not None:
                self.reflection.settings = previous
            self._acceptance_aux = None
        return {'acceptance': status, 'policy': self.model_paths_policy(),
                'suspended_tasks': suspended, 'allowlist': self.allowlist()}

    # ---------- 验收批次的派发观测（有界、结构化、默认不写日志） ----------
    ACCEPT_TRACE_LIMIT = 120
    ACCEPT_TRACE_HEARTBEAT = 10.0      # 同一分支持续重复时，每 10 秒留一条心跳

    ACCEPT_ARMED_TTL = 2.0

    def _accept_arm_diagnostics(self):
        """arm 成功后就同步点亮诊断状态：不等 TTL，也不给普通任务加账本读取。"""
        try:
            status = self.acceptance.status()
        except Exception:
            return
        self._accept_armed_cache = bool(status.get('active'))
        import time as _time
        self._accept_armed_checked = _time.monotonic()
        self._accept_trace(status.get('batch_id'))

    def _accept_armed(self):
        """带 TTL 的 armed 判定：HTTP arm 路径也能点亮；普通任务最多每 2 秒查一次账本。"""
        import time as _time
        now = _time.monotonic()
        cached = getattr(self, '_accept_armed_cache', None)
        checked = getattr(self, '_accept_armed_checked', 0.0)
        if cached is not None and now - checked < self.ACCEPT_ARMED_TTL:
            return bool(cached)
        try:
            armed = bool(self.acceptance.status().get('active'))
        except Exception:
            armed = False
        self._accept_armed_cache = armed
        self._accept_armed_checked = now
        return armed

    def _accept_trace(self, batch_id=None):
        """按批次隔离的缓冲区：换批次自动丢弃旧批记录。"""
        store = getattr(self, '_accept_trace_store', None)
        if store is None:
            store = {'batch_id': None, 'records': [], 'last': {}}
            self._accept_trace_store = store
        if batch_id is not None and store['batch_id'] != batch_id:
            store['batch_id'] = batch_id
            store['records'] = []
            store['last'] = {}
        if store['records'] and len(store['records']) > self.ACCEPT_TRACE_LIMIT:
            store['records'] = store['records'][-self.ACCEPT_TRACE_LIMIT:]
        return store

    def _accept_observation(self, branch, **fields):
        """只在验收批次 active 时记录；同分支同原因合并计数，避免重复轮询淹没结算现场。"""
        if not self._accept_armed():
            return
        try:
            status = self.acceptance.status()
        except Exception:
            return
        if not status.get('active'):
            self._accept_armed_cache = False
            return
        import time as _time
        now = _time.time()
        key = (branch, str(fields.get('reason') or fields.get('type') or ''))
        store = self._accept_trace(status.get('batch_id'))
        previous = store['last'].get(key)
        if previous is not None and now - previous['t'] < self.ACCEPT_TRACE_HEARTBEAT:
            previous['count'] += 1
            previous['last_t'] = round(now, 3)
            return
        record = {'t': round(now, 3), 'branch': branch, 'batch_id': status.get('batch_id'),
                  'calls_used': status.get('calls_used'), 'targets': status.get('tasks'),
                  'count': 1}
        for name, value in fields.items():
            if value is None:
                continue
            record[name] = str(value)[:120] if name in {'error', 'reason'} else value
        store['records'].append(record)
        store['last'][key] = record
        if len(store['records']) > self.ACCEPT_TRACE_LIMIT:
            store['records'] = store['records'][-self.ACCEPT_TRACE_LIMIT:]

    def accept_observations(self, limit=40, batch_id=None):
        """读侧：只返回指定批次（缺省=当前批次）的最近记录。"""
        store = self._accept_trace(batch_id)
        records = store['records']
        return [dict(record) for record in records[-limit:]]

    def flush_accept_observations(self, reason='stop', batch_id=None):
        """批次结束时把**该批**快照落到事件表，保证 pause/disarm 之后仍可读回。"""
        try:
            store = self._accept_trace(batch_id)
            records = [dict(record) for record in store['records'][-40:]]
            batch = store['batch_id']
        except Exception:
            return 0
        if not records:
            return 0
        try:
            self.history.event(None, {'kind': 'acceptance_dispatch_snapshot', 'reason': reason,
                                      'batch_id': batch, 'count': len(records),
                                      'records': records})
        except Exception:
            return 0
        return len(records)

    def _ordinary_switch_wake(self, event):
        """仅识别**经证实的普通 advisory 切换**产生的 task.wake（不靠 enable 现值/前缀）。"""
        try:
            if not isinstance(event, dict) or event.get('type') != 'task.wake':
                return False
            if str(event.get('source') or '') != 'switch':
                return False
            payload = event.get('payload') or {}
            if not isinstance(payload, dict):
                return False
            switch_id = str(payload.get('switch_id') or '')
            task_id = str(event.get('task_id') or '')
            if not switch_id or not task_id:
                return False
            if str(event.get('source_id') or '') != 'resume:%s:%s' % (task_id, switch_id):
                return False
            with self.history.db() as db:
                row = db.execute('SELECT source_goal_id,target_goal_id,decision_id,phase '
                                 'FROM orchestration_switches WHERE switch_id=? '
                                 'ORDER BY seq DESC LIMIT 1', (switch_id,)).fetchone()
            if row is None or str(row['phase']) != 'switch_committed':
                return False
            if str(row['target_goal_id']) != task_id:
                return False
            source = str(row['source_goal_id'] or '')
            if not source:
                return False
            with self.history.db() as db:
                rows = [r[0] for r in db.execute(
                    "SELECT data FROM events WHERE task_id=? "
                    "AND kind='ordinary_advisory_prepared'", (source,))]
            for raw in rows:
                try:
                    item = json.loads(raw or '{}')
                except Exception:
                    continue
                if not item.get('ok'):
                    continue
                plan, run = item.get('plan_id'), item.get('source_run')
                if not plan or not run:
                    continue
                if str(item.get('target') or '') != task_id:
                    continue
                if str(row['decision_id'] or '') == 'advisory:%s:%s' % (plan, run):
                    return True
            return False
        except Exception:
            return False

    def dispatch_once(self, wait: bool = False, only_tasks=None):
        """短事务：认领 + 预留；真正的执行放到独立线程，锁不跨模型推理。

        wait=True 仅供需要“同一次调用内完成一轮”的调用方（历史测试与脚本），
        生产路径保持异步，避免把模型推理塞回调度锁。
        """
        # 控制器 paused/unknown 是全局执行门：新的真实任务不启动；
        # 但内部唤醒（task.wake）与用户显式继续（web.continue）仍要能推进，
        # 否则等待中的任务永远无法被计时器唤醒。
        # resume_requested 是“用户已要求恢复、工作线程尚未落实”的过渡态；
        # 把它当成暂停会让刚被放行的任务又被推回队列（B2 撞到过这个问题）。
        mode_now = self.control.mode()
        paused = mode_now not in {'running', 'resume_requested'}
        self._accept_observation('entry', mode=mode_now, paused=paused)
        # 旧执行主体退出未确认时，绝不让新的决策主体接管。
        if getattr(self, 'termination', None) and self.unconfirmed_terminations():
            return False
        from .scheduler import parallel_limit
        with self.execution_lock:
            if self.bridge_installer.busy():return False
            self.runtime.acquire(self.dispatch_owner)
            from .vm_tools import VMTools
            self.runtime.tick(self.control,VMTools())
            # 不在调度热路径回收 deferred：那会把“已被取代的历史消息”重新变成可认领，
            # 与 task.wake 竞争并产生重复执行。孤儿 deferred 只由 recover() 在启动时处理。
            if self.bridges.count() < parallel_limit(self.history):
                # 容量恢复：把因容量排队的唤醒事件放回可认领，避免它们被永久搁置。
                self.runtime.release_deferred_reason('capacity')
            # 验收期间：白名单与总预算先于任何认领生效；名单外事件保持原状态。
            # 读不到白名单就当"没有许可"（fail-closed），而不是回落到无限制。
            acceptance = self.acceptance.status()
            claim_tasks = None
            if acceptance['active']:
                try:
                    allowed = (only_tasks if only_tasks is not None
                               else self.allowlist(strict=True))
                except Exception:
                    return False
                if allowed is None:
                    return False
                claim_tasks = {task for task in allowed if self.acceptance.gate(task) is None}
                if not claim_tasks:
                    self._accept_observation('gate_blocked', mode=mode_now,
                                             allowed=list(allowed),
                                             gates={task: self.acceptance.gate(task) for task in allowed})
                    return False
            if self.control.mode() in {'running', 'resume_requested'}:
                try:
                    self.runtime.release_deferred_reason('ordinary_switch_paused')
                except Exception:
                    pass
            if mode_now == 'unknown':
                recovery_tasks = self._unknown_recovery_tasks()
                if claim_tasks is not None:
                    recovery_tasks &= claim_tasks
                elif only_tasks is not None:
                    recovery_tasks &= set(only_tasks)
                if not recovery_tasks:
                    return False
                event = self.runtime.claim(self.dispatch_owner, only_tasks=recovery_tasks, event_type='web.continue')
                if event:
                    event['unknown_recovery_read_only'] = True
            else:
                event = self.runtime.claim(self.dispatch_owner, only_tasks=claim_tasks)
            if not event:
                self._accept_observation('claim_none', mode=mode_now,
                                         candidates=list(claim_tasks or []) or None,
                                         bridges=self.bridges.count(),
                                         limit=parallel_limit(self.history))
                return False
            task=event['task_id']
            if event['type'] not in {'web.message','web.continue','task.wake'}:
                self.runtime.acknowledge(event['id'],'ignored',
                    'unsupported_event_type:'+str(event['type']));return True
            allowed = only_tasks if only_tasks is not None else self.allowlist()
            if allowed is not None and task not in allowed:
                # 白名单：历史等待/恢复事件不参与本次测试（调度循环同样受限）。
                self.runtime.defer(event['id'],'outside_allowlist');return False
            # 并发容量：模型决策循环的数量受 max_parallel 限制（SAMG-1 前的最小约束）。
            # 容量不足时事件留在收件箱，等当前循环结束再派发，不抢占、不丢弃。
            if self.bridges.count() >= parallel_limit(self.history):
                self._accept_observation('slots_full', mode=mode_now, event=event['id'],
                                        bridges=self.bridges.count(),
                                        limit=parallel_limit(self.history))
                self.runtime.defer(event['id'], 'capacity')
                return False
            self._accept_observation('claim_ok', mode=mode_now, event=event['id'],
                                     task=task, type=event['type'])
            if event['type'] in {'web.continue','task.wake'}:
                route = self.runtime.route(task) if hasattr(self.runtime,'route') else None
                state = (route or {}).get('state')
                if state is not None and state not in RESUMABLE:
                    # 生命周期规则：只有等待中/待审核的任务可以被续接。
                    self.runtime.acknowledge(event['id'],'ignored',
                        f'task_not_resumable:{state}')
                    return True
            if paused and event['type']=='web.message':
                # 暂停期间不启动新任务，但事件必须留在收件箱，恢复后可继续。
                self.runtime.defer(event['id'],'controller_paused');return True
            # 未确认的采纳计划：在取得租约之前就收尾该事件（保留原 run/snapshot）。
            if event['type'] in {'web.continue','task.wake'}:
                if self.runtime.block_unverified_resume(event):
                    return True
            if (self._ordinary_switch_wake(event)
                    and self.control.mode() not in {'running', 'resume_requested'}):
                self.runtime.defer(event['id'], 'ordinary_switch_paused')
                return True
            # 唯一决策权：所有准入判定都通过后，才申请租约。
            grant = self.model_loop.acquire(self.dispatch_owner, task)
            if not grant.get('acquired'):
                reason = grant.get('reason')
                deferred_reason = ('model_loop_stale' if reason == 'stale_requires_recovery'
                                   else 'model_loop_busy')
                self.runtime.defer(event['id'], deferred_reason)
                return False
            token = grant['fencing_token']
            if not self.bridges.reserve(task, event['id']):
                # 同一任务已有执行体：这是用户的新输入，不能确认成 ignored。
                # 租约必须归还，否则一次判定失败就会永久占用决策权。
                self._release_model_loop(token)
                self.runtime.defer(event['id'],'task_busy');return True
        try:
            thread=self.launch_task(task,event,token)
        except Exception as error:
            self._accept_observation('start_error', task=task, event=event['id'],
                                     error=type(error).__name__)
            raise
        run_id = (getattr(thread, 'name', '') or '')
        self._accept_observation('start_run', task=task, event=event['id'],
                                 bridges=self.bridges.count(),
                                 reserved=bool(self.bridges.reservations()))
        if wait and thread is not None:
            thread.join(timeout=180)
        return True

    def _release_model_loop(self, token):
        """释放决策权，并回收因决策权排队的事件（只回收这一类原因）。"""
        try:
            self.model_loop.release(token)
        finally:
            self.runtime.release_deferred_reason('model_loop_busy')

    def launch_task(self,task,event,token=None):
        """每个任务一个执行线程；槽位在任务真正结束时释放。"""
        def run(token):
            self._lease_token = token   # 本次执行的决策权身份（fencing + 编排提议）
            try:
                record=self.history.task(task)
                if not record:
                    self.runtime.acknowledge(event['id'],'ignored','task_record_missing');return
                if event['generation']!=self.history.conversation_id:
                    self.runtime.acknowledge(event['id'],'ignored',
                        'stale_generation:event='+str(event['generation'])[:8]
                        +',current='+str(self.history.conversation_id)[:8]);return
                self._run_task(task,record['goal'],event=event)
                self._lease_token = None
            except Exception as error:
                from .event_runtime import EventSuperseded
                bridge=self.bridges.get(task)
                if isinstance(error,EventSuperseded):
                    self.runtime.acknowledge(event['id'],'ignored','superseded:'+str(error)[:120])
                    if bridge:
                        bridge.stop_watch()
                        from .action_identity import retire
                        retire(self.control,bridge.task_id,bridge.run_id)
                        self.bridges.discard(bridge)
                    return
                with self.lock:
                    if event['generation']==self.history.conversation_id:self.runtime.fail(event,str(error)[:1000])
                    if bridge:
                        bridge.stop_watch()
                        from .action_identity import retire
                        retire(self.control,bridge.task_id,bridge.run_id)
                        self.bridges.discard(bridge)
                self.contexts.finish(task,'error',str(error)[:400])
            finally:
                # 顺序有讲究：先归还执行体与槽位，再归还决策权；
                # 否则下一个事件会先被容量门拦下，而容量恢复只在决策权释放后才被回收。
                for step in (lambda: self.bridges.release(task),
                             lambda: self.contexts.finish(task),
                             lambda: self.runtime.release_deferred(task),
                             lambda: self.task_threads.pop(task, None),
                             lambda: self._release_model_loop(token)):
                    try:
                        step()
                    except Exception:
                        # 清理步骤互不影响：槽位必须释放，deferred 事件必须能回到可认领。
                        pass
        thread=threading.Thread(target=run,args=(token,),daemon=True,name='acma-task-'+(task or '')[-8:])
        self.task_threads[task]=thread
        thread.start()
        return thread

    def run_task(self, identifier, goal, generation=None,event=None):
        with self.execution_lock:return self._run_task(identifier,goal,generation,event)

    def _injection_authority(self, bridge, identifier):
        """为受控注入提供逐次授权回调：默认返回 None，任何不匹配一律 fail closed。"""
        def authority(tool, args):
            binding = self._active_samg4_binding(identifier)
            if not binding:
                return None
            scope = binding.get('coordinate_token_injection')
            if not scope:
                return None
            if getattr(self, 'active', None) is not bridge:
                return None
            if str(getattr(bridge, 'task_id', None)) != str(identifier):
                return None
            if str(binding.get('goal_b')) != str(identifier):
                return None
            run = getattr(bridge, 'run_id', None)
            lease = getattr(bridge, 'lease_token', None)
            if not run or not lease:
                return None
            check = getattr(self.model_loop, 'check', None)
            if not callable(check):
                return None
            try:
                if not check(lease):
                    return None
            except Exception:
                return None
            if (str(args.get('pid')) != str(scope.get('pid'))
                    or str(args.get('window_id')) != str(scope.get('window_id'))):
                return None
            return {'batch_id': binding.get('batch_id'), 'task_id': identifier,
                    'run_id': str(run), 'pid': scope.get('pid'),
                    'window_id': scope.get('window_id')}
        return authority

    def _run_task(self, identifier, goal, generation=None,event=None):
        ordinary_advisory = None      # 每轮局部：禁止跨轮继承旧建议
        ordinary_hint = None
        from .deep_agent import ToolBridge, BudgetExpired, DecisionDeferred, build_graph
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langchain_core.messages import HumanMessage
        with self.lock:
            if event and event['generation']!=self.history.conversation_id:
                from .event_runtime import EventSuperseded
                raise EventSuperseded('旧代次事件不进入新对话')
            if generation is not None and generation!=self.generation:
                if self.history.task(identifier):
                    self.history.event(identifier,{'kind':'session_finished','result':{'state':'cancelled','summary':'用户结束了尚未开始的排队任务；未派发动作。'}})
                    self.history.event(identifier,{'kind':'event_disposition','disposition':'skipped',
                                                   'reason':'generation_mismatch:'+str(generation)[:8]})
                return
            event=event or self.runtime.claim_task(identifier,self.dispatch_owner)
            continued=event['type'] in {'web.continue','task.wake'}
            if continued and self.runtime.block_unverified_resume(event):
                # 二次防线：直接 run_task 或两检查之间新出现的未确认意图也在读快照前拦下。
                return
            snapshot=self.runtime.latest_snapshot(identifier) if continued else None
            # 写入 Checkpoint 需要决策权：调度路径已经在派发前取到租约，直接调用
            # run_task() 的路径则在这里补一次——没有 token 就不该有任何 Checkpoint 写入。
            token, ephemeral_lease = self._ensure_run_authority(identifier)
            bridge=ToolBridge(self.control,self.history,identifier,goal,self.settings)
            bridge.unknown_recovery_read_only = bool(event.get('unknown_recovery_read_only'))
            bridge.injection_authority = self._injection_authority(bridge, identifier)
            bridge.task_id=identifier
            import threading as _threading, time as _time
            bridge.last_progress=_time.monotonic()
            stall_stop=_threading.Event()
            _threading.Thread(target=self._stall_watch,args=(bridge,stall_stop),daemon=True).start()
            if snapshot:bridge.restore(snapshot)
            elif continued:bridge.needs_observation=True
            automatic=event['type']=='task.wake'
            # 只有"等待中的同一 run"才能被续接；被切换让出的 run 已经收尾，
            # 唤醒它要开一个新的执行轮次（线程不变），否则 begin() 会拒绝。
            resumed = snapshot and self.runtime.run_state(snapshot.get('run_id')) == 'waiting_event'
            if automatic and snapshot:
                bridge.budget_seconds=snapshot['budget_seconds'];bridge.engine.seconds=bridge.budget_seconds
                remaining=snapshot['expires_at']-time.time();bridge.expires=time.monotonic()+max(0,remaining)
                bridge.start=time.monotonic()-(bridge.budget_seconds-max(0,remaining));bridge.engine.started=bridge.start
            run=self.runtime.begin(identifier,event['id'],bridge.budget_seconds,resume_run=snapshot['run_id'] if (automatic and resumed) else None,owner=event['owner'])
            bridge.attach_runtime(self.runtime,event,run)
            # 验收总预算：账本里存在且处于 active 时，A/B/A 共享同一份次数与总截止；
            # 生产默认没有这一行，`bridge.acceptance` 保持 None，行为不变。
            bridge.acceptance=self.acceptance if self.acceptance.active_for(identifier) else None
            bridge.lease_token=token
            bridge.orchestration=getattr(self,'orchestration',None)
            bridge.goal_query=getattr(self,'goal_query',None)
            bridge.decision_seed=run
            bridge.lease_guard=getattr(self.control,'lease_guard',None)
            bridge.thread_id=task_thread_id(self.history.conversation_id,identifier)
            bridge.consume_supplements()
            bridge.recovery_guidance = (
                lambda b=bridge: self._samg4_recovery_guidance(
                    b, getattr(b, 'task_id', None), getattr(b, 'run_id', None),
                    getattr(b, 'lease_token', None)))
            if continued:
                self.history.message(identifier,'user',f'继续原任务，给予{bridge.budget_seconds}秒；电脑任务先核对未决动作并重新观察，不重做已完成步骤；纯对话继续回答，不操作电脑。',link_kind='continuation')
            self.active = bridge
            context=self.contexts.for_task(identifier,run,bridge.budget_seconds)
            bridge.context=context
            bridge.execution_available=self.worker_ready
            bridge.start_watch()
            self.runtime.save_snapshot(identifier,run,bridge.snapshot())
        self.history.task_state(identifier,'running')
        result = {'state':'needs_review','verified':False}
        keeper = None
        try:
            if token is not None:
                # 租约 TTL 远短于真实任务时长：不续租就会在任务中途开始拒绝写入。
                from .model_loop import LeaseKeeper
                keeper = LeaseKeeper(
                    self.model_loop, token,
                    on_lost=lambda reason: self.history.event(
                        identifier, {'kind': 'lease_lost', 'reason': reason,
                                     'run_id': locals().get('run'), 'writes_refused': True})
                ).start()
            with self.lock:
                if bridge.cancelled.is_set():raise RuntimeError('用户已结束任务，未启动')
                from .reconciliation import pending
                outstanding=pending(self.control)
                if outstanding:
                    bridge.emit({'kind':'reconciliation_required','actions':outstanding,'new_task_accepted':True,'replayed':False})
                if continued and bridge.engine.contract:bridge.activate_execution()
            if not continued:
                self._maybe_adopt_samg4(bridge, identifier, run)
                self._maybe_adopt_ordinary(bridge, identifier, run, event)
            from .model_providers import active_config
            model_config=active_config(self.history)
            model = self._model_for('main',model_config)
            bridge.emit({'kind':'model_provider_selected','profile_id':model_config['id'],'preset':model_config['preset'],'model':model_config['model'],'vision':model_config['vision'],'reasoning_protocol':model_config['reasoning'],'context_tokens':model_config['context_tokens']})
            if hasattr(model,'acma_budget_guard'):model.acma_budget_guard=bridge.check_budget
            if hasattr(model,'acma_usage_callback'):model.acma_usage_callback=lambda usage:bridge.emit({'kind':'model_usage','usage':usage})
            path = self.history.directory/'checkpoints.sqlite3'
            with SqliteSaver.from_conn_string(str(path)) as base_checkpointer:
                from .fenced_checkpoint import fence_existing
                # 事务级 fencing：校验与写入同一 BEGIN IMMEDIATE，期间无法更换租约。
                # 必须使用返回值：只替换方法会漏掉 cursor()/setup() 的冷初始化与隐式提交。
                checkpointer = fence_existing(base_checkpointer, self.history.path, token)
                # SAMG-4b 第 1 项：在**同一个**执行入口挂上可信 Checkpoint 回执。
                # run 开始时计划还不存在，所以回执上下文在 put() 提交后才解析活动步骤；
                # 解析不到或接线异常都退回原 saver，Checkpoint 归档/结算完全不变。
                try:
                    from .checkpoint_receipt_wiring import guarded_receipted_checkpointer
                    from .scheduler_steps import StepStore
                    checkpointer = guarded_receipted_checkpointer(
                        checkpointer, self.history, StepStore(self.history, self.control),
                        identifier, run, token, self.history.path)
                except Exception as wiring_error:
                    self.history.event(identifier, {'kind': 'checkpoint_receipt_wiring_unavailable',
                                                    'reason': str(wiring_error)[:200],
                                                    'run_id': run})
                graph = build_graph(bridge,model,checkpointer)
                # 2C：每个任务一个独立 checkpoint 线程，避免多任务共享同一段会话历史。
                # 同一任务的新 run / wait-wake / 继续输入仍然复用本任务线程，历史不丢。
                config = {'configurable':{'thread_id':task_thread_id(self.history.conversation_id,identifier)},
                          'recursion_limit':100000,'max_concurrency':1}
                # New input appends to the SAME thread, never invoke(None) on restart.
                state = graph.get_state(config)
                if state.next:
                    from .deep_agent import archive_checkpoint
                    archive_checkpoint(graph,config,'旧任务已停止。未执行工具节点仅关闭对话协议；真实未决动作保留在ACMA账本，交新任务先只读核对，不能重放。')
                    bridge.emit({'kind':'checkpoint_detached_for_new_task','replayed':False,'pending_actions_preserved':True})
                label='明确续接原任务；电脑任务先核对并重新观察，纯对话继续回答，已发生操作不重放' if continued else '当前用户消息，旧任务已结束；按本消息回答或执行，不沿用旧任务步骤'
                bridge.emit({'kind':'agent_knowledge_snapshot','digest':bridge.profile_snapshot['digest'],
                    'soul_version':bridge.profile_snapshot['soul']['version'],
                    'task_profile_id':bridge.profile_snapshot['task_profile']['id'],'task_profile_version':bridge.profile_snapshot['task_profile']['version'],
                    'skills':[{'id':d['id'],'version':d['version']} for d in bridge.profile_snapshot['skills']]})
                # 2C-B1b：续接/唤醒轮不再内联原始目标——目标已在本目标线程的历史里。
                # 这里只给一条“这是哪一类轮次”的信号，避免同一段目标文本重复注入。
                if continued:
                    content = ('[' + label + ' ' + identifier + ']\n'
                               + '按本目标既有历史继续；先核对未决动作，再重新观察，不重放已发生的操作。')
                else:
                    content = '[' + label + ' ' + identifier + ']\n' + goal
                # SAMG-2c2/c：通知作为独立消息注入，ID 由实际 seq 列表决定。
                # 同一批重投会替换同一条消息（add_messages 语义），不会不断累积。
                from .goal_events import notice_message_id
                inputs = [HumanMessage(content=content,
                                       id='input-'+identifier+('-'+run if continued else ''))]
                notice_text, notice_seqs = bridge.notice_block()
                if notice_text:
                    bridge.pending_notice_seqs = notice_seqs
                    inputs.append(HumanMessage(content=notice_text,
                                               id=notice_message_id(notice_seqs)))
                output = graph.invoke({'messages':inputs},config)
            # 只有图执行成功返回、消息已随 Checkpoint 持久化之后，才算真正投递。
            pending_notices = sorted(getattr(bridge,'pending_notices',set()) or set())
            if pending_notices:
                bridge.ack_notices(pending_notices)
                bridge.pending_notices=set();bridge.injected_notices=set()
            bridge.ack_notices(getattr(bridge,'pending_notice_seqs',None))
            if bridge.routing_result:
                bridge.emit({'kind':'event_disposition','disposition':bridge.routing_result['action'],
                             'reason':'model_routed_'+str(bridge.routing_result['action']),
                             'run_id':bridge.run_id})
                routed=bridge.routing_result;ignored=routed['action']=='ignore'
                result={'state':'ignored' if ignored else 'answered','verified':False,'source':'event_route',
                    'answer':'' if ignored else routed['reply_text'] or ('已把补充加入原任务；未自动续时。' if routed['action']=='amend_task' else '已将原任务加入续接队列；将先核对当前状态。'),
                    'routing':routed}
            elif bridge.waiting:
                result={'state':'waiting_event','verified':False,'reason':bridge.waiting['reason'],'wait':bridge.waiting}
            elif bridge.finished:
                with self.history.db() as db:
                    row = db.execute("SELECT result FROM tool_requests WHERE task_id=? AND tool IN ('finish','ask_human') AND state='finished' ORDER BY rowid DESC LIMIT 1",(identifier,)).fetchone()
                result = json.loads(row[0]) if row else result
            else:
                    last=output.get('messages',[])[-1] if output.get('messages') else None
                    answer=last.text.strip() if getattr(last,'type',None)=='ai' and last.text.strip() and not getattr(last,'tool_calls',[]) else None
                    if not answer and bridge.last_screenshot_reply:answer=bridge.last_screenshot_reply['text']
                    if not bridge.engine.contract and not bridge.dispatch_count and answer:
                        result={'state':'answered','verified':False,'source':'direct_model_response','answer':answer}
                        if bridge.last_screenshot_reply:result['already_delivered_message_id']=bridge.last_screenshot_reply['message_id']
                    else:result['error'] = '模型停止调用工具，但尚未完成最终核验'
        except DecisionDeferred as error:
            # 决策作废必须按来源分流：暂停可恢复、停止不可自动重跑、重试耗尽需人工复核。
            reason = getattr(error, 'reason', 'deferred')
            result = {'state':'deferred','verified':False,'reason':reason,
                      'detail':str(error)[:300]}
            bridge.emit({'kind':'decision_deferred','reason':reason,
                         'detail':str(error)[:200],'replayed':False})
        except Exception as error:
            if bridge.remaining()<=0:bridge.expire()
            result = {'state':'budget_exhausted' if bridge.expired or isinstance(error,BudgetExpired) else 'cancelled' if bridge.cancelled.is_set() else 'error','verified':False,'error':str(error)[:1500]}
        finally:
            try: stall_stop.set()
            except Exception: pass
            bridge.stop_watch()
            self.runtime.reporting(identifier,run)
            try:
                self._project_run_world_state(identifier, run)
            except Exception:
                pass
            if bridge.cancelled.is_set() and result['state']=='budget_exhausted':result['state']='cancelled'
            if result['state']=='budget_exhausted':
                self.budget_hold=False # One waiting task never blocks independent web events.
            advisory = None
            if (bridge.runtime_started and result.get('state') not in
                    {'cancelled', 'deferred', 'error', 'waiting_event',
                     'budget_exhausted'}):
                try:
                    advisory = self._maybe_prepare_samg4_advisory(
                        bridge, identifier, run, event, token)
                    if advisory is None:
                        advisory = self._prepare_run_advisory(bridge, identifier, run, token)
                except Exception as error:
                    self.history.event(identifier, {'kind': 'advisory_prepare_failed',
                                                    'reason': str(error)[:300]})
                    advisory = None
            deferred_handoff = self._pending_acceptance_handoff(identifier, run,
                                                               advisory=(ordinary_advisory or advisory))
            if self._ordinary_yield_enabled():
                try:
                    decision = self._ordinary_safe_defer(identifier, run, bridge, result)
                except Exception as error:
                    decision = {'allowed': False,
                                'reason': 'decision_error:%s' % type(error).__name__}
                try:
                    self.history.event(identifier, {'kind': 'ordinary_yield_decision',
                                                    'run_id': run,
                                                    'allowed': bool(decision.get('allowed')),
                                                    'reason': decision.get('reason'),
                                                    'target': decision.get('target')})
                except Exception:
                    pass
                if decision.get('allowed'):
                    try:
                        prepared = self._prepare_ordinary_advisory(identifier, run, bridge,
                                                                   decision)
                    except Exception:
                        prepared = None
                    if prepared:
                        deferred_handoff = True
                        ordinary_advisory = (prepared['plan_id'], prepared['target'],
                                             prepared.get('step_id'))
                        ordinary_hint = {'source': identifier,
                                         'target': prepared['target'],
                                         'plan_id': prepared['plan_id'],
                                         'source_run': run}
            pause_deferred = False
            try:
                if bridge.runtime_started:
                    if result['state']=='waiting_event':
                        # 2C-B1c：目标等待只释放自己的执行权，不改变全局控制器。
                        # 全局暂停只保留给用户指令与系统级安全异常。
                        bridge.emit({'kind':'goal_waiting','task_id':identifier,'run_id':run,
                                     'wait_id':(result.get('wait') or {}).get('wait_id'),
                                     'controller':self.control.mode(),'global_pause':False})
                    else:
                        bridge.engine.cleanup_execution(skip_pause=deferred_handoff)
                        pause_deferred = bool(deferred_handoff)
            except Exception as error:
                result['cleanup_error'] = str(error)
                if deferred_handoff and bridge.runtime_started and result['state'] != 'waiting_event':
                    # 清理失败没有可靠前提：不再延后，按原规则兑现暂停
                    pause_deferred = True
            # Factual fallback always available; a stopped task is never silently lost.
            steps = bridge.engine.plan_state.context().get('steps',[])
            from .task_report import facts,render,progress_from_model,summary_messages
            from .guest_commands import shells
            result['persistent_shells']=[s for s in shells(self.control,100) if s['origin_task_id']==identifier and s['start_action_state'] in {'succeeded','running','unknown'} and s['last_observed_state'] not in {'succeeded','failed','stopped','cancelled','timed_out'}]
            report=facts(result,steps,time.monotonic()-bridge.start,bridge.expired,bridge.vm_tools.pending(),bridge.engine.ledger,budget_seconds=bridge.budget_seconds)
            result['completion_attribution']=report
            direct=result.get('state') in {'answered','ignored'}
            summary=result['answer'] if direct else render(report)
            if result.get('state')=='answered' and result.get('source')=='direct_model_response':
                result['model_reply_text'] = result['answer']
            self.history.event(identifier,{'kind':'authoritative_task_outcome','run_id':bridge.run_id,'report':report})
            try:
                if ('model' in locals() and not direct and result['state']!='waiting_event'
                        and self.model_paths_policy()['summary']):
                    from .provider_native import configure_model
                    summary_model=configure_model(model,{'thinking':'disabled','reasoning_effort':'none'},timeout=30,max_tokens=min(700,model_config['max_tokens'])).model_copy(update={'acma_budget_guard':None})
                    messages=summary_messages(bridge.profile_snapshot,bridge.engine.user_requests,report,steps,
                        bridge.engine.summary_observation(),bridge.engine.ledger[-5:])
                    persona={'soul_version':bridge.profile_snapshot['soul']['version'],'soul_enabled':bridge.profile_snapshot['soul']['enabled'],
                             'snapshot_digest':bridge.profile_snapshot['digest']}
                    import hashlib
                    self.history.event(identifier,{'kind':'task_summary_request','run_id':bridge.run_id,**persona,
                        'system_sha256':hashlib.sha256(messages[0].text.encode('utf-8')).hexdigest(),'source':'task_pinned_soul'})
                    t=time.monotonic()
                    reply=summary_model.invoke(messages)
                    result['model_reply_text'] = progress_from_model(reply.text)
                    summary=render(report,result['model_reply_text'])
                    self.history.event(identifier,{'kind':'task_summary','run_id':bridge.run_id,**persona,'seconds':round(time.monotonic()-t,3),'text':summary,'usage':reply.usage_metadata,'source':'model_progress_controller_outcome'})
            except Exception as error:
                self.history.event(identifier,{'kind':'summary_fallback','reason':str(error)[:500],'text':summary})
            if result['state']=='budget_exhausted':
                summary+='\n\n是否继续这个任务？点击本任务的“继续”可获得新一轮时间；未确认前不会继续操作。'
            try:
                if 'model' in locals():
                    with self.control.db() as db:
                        unresolved=db.execute("SELECT 1 FROM actions WHERE state IN ('queued','running','unknown') LIMIT 1").fetchone()
                    if not unresolved:
                        from .deep_agent import archive_checkpoint
                        from .fenced_checkpoint import Fenced, fence_existing
                        with SqliteSaver.from_conn_string(str(path)) as base_checkpoint:
                            # 归档同样是 Checkpoint 写入：必须与决策权绑定的同一事务，
                            # 旧代际（或已失去租约）不得把归档写进历史。
                            checkpoint=fence_existing(base_checkpoint,self.history.path,token)
                            graph=build_graph(bridge,model,checkpoint)
                            if not direct or graph.get_state(config).next:archive_checkpoint(graph,config,summary)
                    else:
                        self.history.event(identifier,{'kind':'checkpoint_requires_reconciliation','automatic_replay':False})
            except Fenced as error:
                self.history.event(identifier,{'kind':'checkpoint_archive_refused',
                                               'reason':getattr(error,'reason','fenced'),
                                               'detail':str(error)[:300],'automatic_replay':False})
            except Exception as error:
                self.history.event(identifier,{'kind':'checkpoint_archive_failed','reason':str(error)[:500],'automatic_replay':False})
            snapshot=bridge.snapshot()
            from .action_identity import retire
            retire(self.control,identifier,run)
            # SAMG-3e-0：安全边界（本轮 tool 批次已结束、Checkpoint 已落盘、complete 之前）
            switched = None
            try:
                switched = self._yield_to_proposal(
                    identifier, run, event, summary, token,
                    advisory=(ordinary_advisory or advisory) if deferred_handoff else None,
                    ordinary=(ordinary_hint if ordinary_advisory else None))
            except BaseException as error:
                if pause_deferred:
                    try: self._fulfil_deferred_pause(identifier, None, 'settlement_exception')
                    except Exception: pass
                    pause_deferred = False
                raise
            # 已提交的切换优先：A 保持 yielded、用新 token 归还，禁止再用 _defer_goal 覆盖
            if result.get('state') == 'deferred' and not switched:
                if result.get('reason') in {'controller_stopped', 'cancelled'}:
                    self._cancel_deferred_goal(identifier, run, event, result.get('reason'))
                    result['state'] = 'cancelled'
                elif result.get('reason') in {'retry_budget_exhausted',
                                              'review_evidence_exhausted'}:
                    # 核验证据耗尽与重试预算耗尽同属"可恢复的待核对"：
                    # 停下这一轮、标 needs_review，等用户明确继续。
                    self._hold_deferred_goal(identifier, run, event)
                    result['state'] = 'needs_review'
                else:
                    self._defer_goal(identifier, run, event)
            elif switched:
                result['state'] = 'yielded'
                result['switched_to'] = switched['to']
                try:
                    self.history.event(identifier, {'kind': 'goal_yielded', 'to': switched['to'],
                                                    'fencing_token': switched['token'],
                                                    'switch_id': switched['switch_id']})
                except (sqlite3.Error, OSError) as error:
                    # 审计写入失败不得覆盖已结算状态：仅记录，不写故障事件
                    try:
                        import logging
                        logging.getLogger(__name__).warning(
                            'goal_yielded audit write failed: %s', str(error)[:200])
                    except Exception:
                        pass
                finally:
                    pass
                # 交接：用新代际 token 归还租约。旧 token 的收尾在主 finally 里，
                # 那时会被拒绝（superseded），不会破坏新代际；这里负责把使用权交回调度器，
                # 否则 held 状态会让下一个目标永远拿不到执行权（审计失败也必须释放）。
                try:
                    self._release_model_loop(switched['token'])
                except Exception:
                    raise
            else:
                self.runtime.complete(identifier,run,event['id'],result,snapshot,summary)
            if pause_deferred:
                try: self._fulfil_deferred_pause(identifier, switched, ordinary=ordinary_hint)
                except Exception: pass
                pause_deferred = False
            with self.lock: self.active = None
            try:
                self.history.library().record_success(identifier)
                if result.get('state')=='verified' and self.model_paths_policy()['skill_learning']:
                    from .experience import enqueue
                    enqueue(self.history.library(),identifier)
            except Exception as error:self.history.event(identifier,{'kind':'experience_enqueue_failed','error_type':type(error).__name__})
            if keeper is not None:
                try:
                    stopped = keeper.stop()
                    if stopped.get('lost'):
                        self.history.event(identifier, {'kind': 'lease_lost',
                                                        'reason': stopped['lost'],
                                                        'run_id': run})
                except Exception:
                    pass
            if ephemeral_lease:
                # 直接调用 run_task() 时补的临时决策权：用完即还，不留占位。
                try:
                    self._release_model_loop(token)
                finally:
                    self._lease_token = None

    def command(self, command,target_task_id=None,version=None,*,run_id=None):
        if self.bridges.ambiguous() and not target_task_id:
            raise ValueError('ambiguous_task: 多个任务正在运行，请显式指定 target_task_id')
        with self.lock:
            if command == 'pause' and run_id is not None:
                if not self.active or self.active.task_id != target_task_id or self.active.run_id != run_id:
                    raise ValueError('当前执行任务已变化，请刷新后再暂停')
                route = self.runtime.route(target_task_id)
                if not route or route['active_run'] != run_id or route['state'] not in ('running', 'reporting'):
                    raise ValueError('当前任务已离开执行阶段，请刷新后再暂停')
            return self._command(command,target_task_id,version)

    def settings_changed(self,sections):
        sections=sorted(set(sections)&{'thinking','api','appearance','task_budget_seconds'})
        if not sections:return
        event=self.runtime.emit('web.settings_changed',None,{'sections':sections},
            'settings:'+','.join(sections)+':'+str(int(time.time())),source='web_gui')
        self.runtime.acknowledge(event)
        self.history.event(None,{'kind':'settings_changed','sections':sections})

    def _command(self, command,target_task_id=None,version=None):
        if command == 'resume_controller':
            if not self.worker_ready or self.control.mode() != 'paused':
                raise ValueError('控制器当前无法恢复，请刷新后重试')
            if not self.active:
                self.control.control('resume_requested')
                self.runtime.control_event('resume', None)
                return {'controller': self.control.mode()}
            command = 'resume'
        current=self.active.task_id if self.active else None
        if current and target_task_id and current!=target_task_id:raise ValueError('控制操作目标不是当前活动任务')
        if current:self.runtime.ensure_task(current)
        if command == 'stop':
            self.generation += 1
            stopped_task = self.active.task_id if self.active else target_task_id
            if self.active: self.active.cancelled.set(); self.active.engine.stop_event.set()
            self.control.control('stop_requested')
            thread = self.task_threads.get(stopped_task) if stopped_task else None
            if thread is not None and thread is not threading.current_thread():
                self._track_termination(stopped_task, thread)
        elif command in {'pause','resume'}:
            if command=='resume' and not self.active:
                candidates=[r for r in self.runtime.status()['routes'] if r['state']=='paused_by_user' and (not target_task_id or r['task_id']==target_task_id)]
                if len(candidates)!=1:raise ValueError('请选择唯一暂停任务后恢复；不会猜测或重放旧任务')
                if version is not None and candidates[0]['version']!=version:raise ValueError('恢复版本已过期，请刷新')
                event=self.runtime.resume_wait(candidates[0]['task_id'])
                return {'controller':self.control.mode(),'event_id':event,'task_id':candidates[0]['task_id']}
            if command=='resume' and (self.active.expired or self.active.remaining()<=0):raise ValueError('本轮倒计时已结束，请等摘要完成后选择继续任务')
            if command=='resume' and self.active.engine.agent:
                self.active.engine.agent.invalidate_references()
                self.active.engine.completion_review = None
                self.active.needs_observation = True
            self.control.control('pause_requested' if command=='pause' else 'resume_requested')
        else: raise ValueError('未知控制操作')
        self.runtime.control_event(command,current)
        return {'controller':self.control.mode()}

    def close(self):
        try:
            self._shutdown_candidate_worker()
        except Exception:
            pass
        try:
            from .planner_shadow import detach_shadow
            detach_shadow(self)
        except Exception:
            pass
        self.stopping.set()
        self.reflection.close()
        if self.active: self.active.cancelled.set(); self.active.engine.stop_event.set();self.active.stop_watch()
        if self.worker_ready: self.control.control('pause_requested')
        knowledge=getattr(self.history,'_knowledge',None)
        if knowledge:knowledge.close()
        self.runtime.release(self.dispatch_owner)


class Message(BaseModel):
    text: str = Field(default='',max_length=6000)
    supplement: bool = False
    client_id: str|None = Field(default=None,min_length=1,max_length=64)
    conversation_id: str|None=None
    target_task_id: str|None=None
    attachments: list[str] = Field(default_factory=list,max_length=4)
    priority: str|None = Field(default=None,max_length=16)   # 用户/可信来源声明的优先级
    deadline: str|None = Field(default=None,max_length=40)   # ISO 时间戳


class Continuation(BaseModel):
    version: int = Field(ge=0,strict=True)
    request_id: str = Field(min_length=1,max_length=64)


class CoordinateTokenInjection(BaseModel):
    """受控故障注入范围：只给**已预检的真实 B 窗口**，默认 None（不注入）。"""
    pid: int = Field(gt=0, strict=True)
    window_id: int = Field(gt=0, strict=True)


class AcceptanceArm(BaseModel):
    """验收入参：只允许两个目标，总预算与总时限显式给出。

    `samg4_fixture` 默认关闭：生产 HTTP/CLI 一律走普通 arm，不预暂存任何候选；
    仅在显式 opt-in（隔离验收）时才透传给 `Console.arm_acceptance`。
    """
    goals: list[str] = Field(min_length=2,max_length=2)
    total_calls: int = Field(default=8,ge=1,le=10000,strict=True)
    seconds: int = Field(default=300,ge=1,le=86400,strict=True)
    samg4_fixture: bool = Field(default=False)
    coordinate_token_injection: CoordinateTokenInjection | None = None
    command_ack_fault_nonce: str | None = Field(default=None, pattern=r"^[a-f0-9]{16}$", strict=True)


def model_loop_view(console):
    """对外只暴露决策权状态；owner_id 与 fencing_token 属于内部授权标识，不下发网页。"""
    try:
        status = console.model_loop.status()
    except Exception:
        return {'state': 'unknown', 'active_goal_id': None, 'waiting_count': 0, 'held_seconds': None}
    waiting = 0
    try:
        with console.history.db() as db:
            waiting = db.execute("SELECT COUNT(*) FROM event_inbox WHERE state='deferred' "
                                 "AND error IN ('model_loop_busy','capacity')").fetchone()[0]
    except Exception:
        waiting = 0
    held_seconds = None
    if status.get('owner_id') and status.get('acquired_at'):
        try:
            from datetime import datetime, timezone
            held_seconds = round((datetime.now(timezone.utc)
                                  - datetime.fromisoformat(status['acquired_at'])).total_seconds(), 1)
        except Exception:
            held_seconds = None
    return {'state': 'held' if status.get('owner_id') else 'free',
            'active_goal_id': status.get('active_goal_id'),
            'waiting_count': waiting,
            'held_seconds': held_seconds}


def scheduling_view(console, conversation_id):
    with console.history.db() as db:
        handoff = db.execute("""
            SELECT s.source_goal_id, s.target_goal_id, src.goal AS source_goal,
                   dst.goal AS target_goal, s.phase, s.settled, s.updated_at,
                   w.state AS wake_state, r.id AS target_run_id, r.state AS target_run_state
            FROM orchestration_switches s
            JOIN task_routes tr ON tr.task_id = s.target_goal_id AND tr.generation = ?
            JOIN tasks dst ON dst.id = tr.task_id
            LEFT JOIN tasks src ON src.id = s.source_goal_id
            LEFT JOIN event_inbox w ON w.id = json_extract(s.settlement, '$.wake.event')
                 AND w.generation = tr.generation AND w.task_id = tr.task_id
                 AND w.type = 'task.wake' AND w.source = 'switch'
            LEFT JOIN task_runs r ON r.event_id = w.id AND r.task_id = tr.task_id
            ORDER BY s.seq DESC, r.started DESC LIMIT 1
        """, (conversation_id,)).fetchone()
    return {'latest_handoff': dict(handoff) if handoff else None}


def create_app(console=None, start_worker=True, token=None):
    console = console or Console()
    token = token or secrets.token_urlsafe(32)
    @asynccontextmanager
    async def lifespan(app):
        if start_worker: console.start()
        yield
        if start_worker: console.close()
    app = FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None)
    app.state.console = console

    @app.middleware('http')
    async def local_only(request:Request,call_next):
        if request.url.hostname not in {'localhost','127.0.0.1','testserver'}:
            return JSONResponse({'detail':'仅允许本地访问'},403)
        if request.method not in {'GET','HEAD'}:
            origin = request.headers.get('origin')
            if (origin and origin != str(request.base_url).rstrip('/')) or request.cookies.get('acma_console') != token:
                return JSONResponse({'detail':'请从本机控制台页面操作'},403)
        response = await call_next(request)
        response.headers['Cache-Control']='no-store'
        return response

    @app.get('/api/state')
    def state():
        from .console_settings import task_budget
        history = console.history.snapshot()
        runtime=console.runtime.status()
        with console.lock:
            active = console.active
            controller = console.control.mode()
        remaining = active.remaining() if active else None
        return {**history,'event_runtime':runtime,'usage':console.history.usage_totals(),'runtime_engine':'deepagents-event-driven-v1','controller':controller,
                'model_loop':model_loop_view(console),
                'scheduling':scheduling_view(console, history['conversation_id']),
                'budget':{'seconds':active.budget_seconds if active else task_budget(console.history),'remaining_seconds':remaining,'expires_at':time.time()+remaining if remaining is not None else None},
                'continuable_tasks':[r['task_id'] for r in runtime['routes'] if r['recoverable'] and r['state'] in {'waiting_continue','needs_review','waiting_event'}],
                'worker_ready':console.worker_ready,'worker_error':console.worker_error,
                'active_task':active.task_id if active else None,'active_run':active.run_id if active else None,'thinking':console.settings.configuration()}

    @app.post('/api/messages')
    def message(body:Message):
        try: return {'task_id':console.submit(body.text.strip(),body.supplement,body.client_id,body.conversation_id,body.target_task_id,body.attachments,body.priority,body.deadline)}
        except ValueError as error: raise HTTPException(409,str(error))

    @app.post('/api/control/{command}')
    def control(command:str,body:dict|None=None):
        body = body or {}
        try:
            if 'run_id' in body:
                if not isinstance(body['run_id'],str) or not body['run_id']:
                    raise ValueError('执行轮次无效，请刷新后重试')
                return console.command(command,body.get('target_task_id'),body.get('version'),run_id=body['run_id'])
            return console.command(command,body.get('target_task_id'),body.get('version'))
        except ValueError as error: raise HTTPException(409,str(error))

    # ---- 受保护验收入口（同一运行实例；沿用本地访问 + acma_console cookie 校验） ----
    @app.get('/api/acceptance')
    def acceptance_state():
        payload = console.acceptance_verification()
        batch_id = (payload.get('acceptance') or {}).get('batch_id')
        payload['dispatch_trace'] = console.accept_observations(limit=40, batch_id=batch_id)
        return payload

    @app.post('/api/acceptance/arm')
    def acceptance_arm(body:AcceptanceArm):
        try: return console.arm_acceptance(body.goals, body.total_calls, body.seconds,
                                           samg4_fixture=body.samg4_fixture,
                                           coordinate_token_injection=(
                                               body.coordinate_token_injection.model_dump()
                                               if body.coordinate_token_injection else None),
                                           command_ack_fault_nonce=body.command_ack_fault_nonce)
        except ValueError as error: raise HTTPException(409, str(error))

    @app.post('/api/acceptance/disarm')
    def acceptance_disarm():
        try: return console.disarm_acceptance()
        except ValueError as error: raise HTTPException(409, str(error))

    @app.post('/api/acceptance/resume')
    def acceptance_resume():
        try: return console.acceptance_resume()
        except ValueError as error: raise HTTPException(409, str(error))

    @app.post('/api/settings')
    def settings(body:dict):
        try: console.settings.update(bool(body['enabled']),body['effort'],adaptive=body.get('adaptive',False))
        except (ValueError,KeyError) as error: raise HTTPException(422,str(error))
        value=console.settings.configuration()
        console.history.setting('thinking',value=value)
        console.settings_changed(['thinking'])
        return value

    @app.get('/api/qq/reply-settings')
    def qq_reply_settings():
        from .qq_bridge import load_config
        config = load_config()
        enabled = config.enabled and config.auto_reply
        status = console.qq_reply_status
        if not enabled:
            status = {'state': 'disabled', 'reason': config.error}
        elif console.stopping.is_set() or not console.qq_bridge or console.qq_bridge.config != config:
            status = {'state': 'starting' if not console.stopping.is_set() else 'unavailable'}
        return {'enabled': enabled, 'accounts': list(config.authorized_accounts),
                'contacts': config.contacts(), 'service': status}

    @app.post('/api/qq/reply-settings')
    def update_qq_reply_settings(body: dict):
        from .qq_bridge import save_reply_settings
        try:
            with console.lock:
                if 'accounts' in body and 'contacts' not in body:
                    raise ValueError('请刷新控制台并按联系人填写 QQ 号和聊天名称。')
                save_reply_settings(body.get('enabled'), body.get('contacts'))
        except (ValueError, OSError) as error:
            raise HTTPException(422, str(error))
        return qq_reply_settings()

    @app.get('/api/preferences')
    def preferences():
        from .console_settings import public_settings
        return public_settings(console.history)

    @app.get('/api/model-providers')
    def model_providers():
        from .model_providers import public
        return public(console.history)

    @app.post('/api/model-providers')
    def edit_model_providers(body:dict):
        from .model_providers import update
        try:
            with console.lock:return update(console.history,body,active=bool(console.active))
        except (ValueError,OSError) as error:raise HTTPException(422,str(error))

    @app.post('/api/model-providers/test')
    def test_model_provider(body:dict):
        from .model_providers import selected,test_connection,session_id
        if set(body)!={'profile_id'}:raise HTTPException(422,'测试请求字段无效')
        with console.lock:
            if console.active:raise HTTPException(409,'请等待当前任务结束后测试模型')
            try:profile=selected(console.history,body['profile_id'])
            except ValueError as error:raise HTTPException(422,str(error))
        try:return test_connection(profile,session=session_id(console.history,'test'))
        except (ValueError,OSError) as error:raise HTTPException(422,str(error))

    @app.get('/api/vm/config')
    def vm_config():
        from .vm_binding import status
        return status()

    @app.get('/api/vm/inventory')
    def vm_inventory():
        from .vm_binding import inventory,current,ROOT
        try:return {'vms':[{**r,'connection_directory':current()['connection_directory'] if str(r['id']).upper()==current()['vm_id'].upper() else str(ROOT/'runtime/guests'/str(r['id']).lower()/'connection')} for r in inventory()]}
        except (ValueError,OSError,subprocess.SubprocessError) as error:raise HTTPException(422,str(error))

    @app.post('/api/vm/config')
    def save_vm_config(body:dict):
        from .vm_binding import save,current
        if set(body)!={'binding','expected_revision'}:raise HTTPException(422,'虚拟机设置请求字段无效')
        with console.lock:
            if console.bridge_installer.busy():raise HTTPException(409,'请先核对当前组件安装结果，再修改绑定')
            if console.active:raise HTTPException(409,'请在当前任务结束后修改虚拟机绑定')
            with console.control.db() as db:
                if db.execute("SELECT 1 FROM actions WHERE state IN ('queued','running','unknown') LIMIT 1").fetchone():raise HTTPException(409,'存在未决动作，先核对原回执再修改虚拟机绑定')
                if db.execute("SELECT 1 FROM actions WHERE state='succeeded' AND json_extract(spec,'$.background')=1 AND coalesce(json_extract(result,'$.last_shell_state'),'unknown') NOT IN ('succeeded','failed','stopped','timed_out','cancelled','refused') LIMIT 1").fetchone():raise HTTPException(409,'仍有未确认结束的后台Shell，请先查询并停止，再修改虚拟机绑定')
            from .vm_tools import VMTools
            if VMTools().pending():raise HTTPException(409,'虚拟机生命周期操作尚未结束')
            if body.get('binding')!=current():
                with console.history.db() as db:
                    if db.execute("SELECT 1 FROM task_routes WHERE generation=? AND state IN ('queued','running','paused_by_user','waiting_event','waiting_continue','needs_review','reporting') LIMIT 1",(console.history.conversation_id,)).fetchone():raise HTTPException(409,'仍有可继续或等待中的任务，请先结束这些任务再更改客户机绑定')
            try:return save(body.get('binding'),body.get('expected_revision'))
            except (ValueError,OSError,subprocess.SubprocessError) as error:raise HTTPException(422,str(error))

    @app.get('/api/vm/install')
    def bridge_install_status():return console.bridge_installer.status()

    @app.post('/api/vm/install/check')
    def bridge_install_check(body:dict):
        if body:raise HTTPException(422,'检查安装回执不接受额外参数')
        try:return console.bridge_installer.check()
        except (ValueError,OSError) as error:raise HTTPException(409,str(error))

    @app.post('/api/vm/install')
    def install_bridge(body:dict):
        if set(body)!={'binding','expected_revision'}:raise HTTPException(422,'安装请求字段无效')
        if console.active or not console.execution_lock.acquire(timeout=3):raise HTTPException(409,'任务正在执行或调度检查尚未结束，请稍后核对状态再安装')
        try:
            with console.lock,console.maintenance_lock:
                if console.active:raise HTTPException(409,'请先结束当前任务')
                with console.control.db() as db:
                    if db.execute("SELECT 1 FROM actions WHERE state IN ('queued','running','unknown') OR (state='succeeded' AND json_extract(spec,'$.background')=1 AND coalesce(json_extract(result,'$.last_shell_state'),'unknown') NOT IN ('succeeded','failed','stopped','timed_out','cancelled','refused')) LIMIT 1").fetchone():raise HTTPException(409,'存在未决动作或后台Shell，请先核对并结束')
                from .vm_tools import VMTools
                if VMTools().pending():raise HTTPException(409,'请等待虚拟机生命周期操作结束')
                with console.history.db() as db:
                    if db.execute("SELECT 1 FROM task_routes WHERE generation=? AND state IN ('queued','running','paused_by_user','waiting_event','waiting_continue','needs_review','reporting') LIMIT 1",(console.history.conversation_id,)).fetchone():raise HTTPException(409,'仍有排队、等待或可继续的任务，请先结束，再安装连接组件')
                console.control.set_mode('paused')
                try:return console.bridge_installer.start(body['binding'],body['expected_revision'])
                except (ValueError,OSError,subprocess.SubprocessError) as error:raise HTTPException(422,str(error))
        finally:console.execution_lock.release()

    @app.post('/api/uploads')
    async def upload_image(request:Request):
        from .user_images import upload
        chunks=[];size=0
        async for chunk in request.stream():
            size+=len(chunk)
            if size>12*1024*1024:raise HTTPException(413,'图片请求过大')
            chunks.append(chunk)
        try:
            body=json.loads(b''.join(chunks))
            if not isinstance(body,dict):raise ValueError('无效图片请求')
            return await asyncio.to_thread(upload,console.history,body)
        except (ValueError,KeyError) as error:raise HTTPException(422,str(error))

    @app.get('/api/uploads/{identifier}')
    def get_upload(identifier:str):
        from .user_images import resolve
        try:return FileResponse(resolve(console.history,identifier))
        except ValueError as error:raise HTTPException(404,str(error))

    @app.post('/api/preferences')
    def preferences_update(body:dict):
        from .console_settings import update_preferences
        try:
            with console.lock:
                result=update_preferences(console.history,body,active=bool(console.active))
                console.settings_changed(body.keys())
                return result
        except (ValueError,OSError) as error:raise HTTPException(422,str(error))

    @app.get('/api/history')
    def history(query:str=''): return console.history.history_search(query)

    @app.post('/api/history/clear')
    def clear(body:dict):
        try:return console.clear_history(body.get('confirm'))
        except ValueError as error:raise HTTPException(409,str(error))

    @app.post('/api/tasks/{identifier}/continue')
    def continue_task(identifier:str,body:Continuation):
        try:return console.continue_task(identifier,version=body.version,request_id=body.request_id)
        except ValueError as error:raise HTTPException(409,str(error))

    @app.get('/api/tasks/{identifier}/messages')
    def task_messages(identifier:str):return console.history.task_messages(identifier)

    @app.get('/api/tasks/{identifier}/neighbors')
    def task_neighbors(identifier:str):return console.history.neighbors(identifier)

    @app.get('/api/tasks/{identifier}/reasoning')
    def task_reasoning(identifier:str,step_id:str|None=None):
        try:return console.history.reasoning_report(identifier,step_id)
        except KeyError:raise HTTPException(404,'任务不存在')

    @app.get('/api/tasks/{identifier}/graph')
    def task_graph(identifier:str,full:bool=False):
        try:return console.history.workflow_graph(identifier,full=full)
        except KeyError:raise HTTPException(404,'任务不存在')

    from .memory_console_api import create_memory_admin_console_router, create_memory_console_router
    # Append concrete APIRoutes instead of an included-router wrapper so existing
    # route inspection (SSE/static helpers) still sees every path.
    app.router.routes.extend(create_memory_console_router(console).routes)
    app.router.routes.extend(create_memory_admin_console_router(console).routes)

    @app.get('/api/knowledge/status')
    def knowledge_status():
        try:return console.history.knowledge().status()
        except sqlite3.OperationalError as error:
            # A non-elevated process may not open the WAL index on the protected
            # index directory; degrade explicitly instead of a bare 500.
            raise HTTPException(503,'知识索引暂不可用（可能未提权或被锁定）：'+str(error)[:160])

    @app.get('/api/knowledge/recall')
    def knowledge_recall(query:str,app:str|None=None,before:str|None=None,after:str|None=None):
        try:return console.history.knowledge().recall(query,app=app,before=before,after=after)
        except ValueError as error:raise HTTPException(422,str(error))

    @app.get('/api/knowledge/source/{identifier}')
    def knowledge_source(identifier:str,offset:int=0,full_source:bool=False):
        try:return console.history.knowledge().read([identifier],offset=offset,full_source=full_source)
        except ValueError as error:raise HTTPException(422,str(error))

    @app.get('/api/agent-library')
    def agent_library():
        library=console.history.library()
        from .experience import jobs
        return {'documents':library.documents(),'settings':library.settings(),
                'jobs':jobs(library),'recent_tasks':[{'id':t['id'],'goal':t['goal'],'state':t['state']} for t in console.history.snapshot(10)['tasks'] if t['state'] not in {'queued','running','paused'}],
                'notice':'技能通过本地检索按需发现，不再全量加入提示词。配置、归档和技能修改影响下一新任务，当前任务保留固定版本。'}

    @app.post('/api/agent-library/settings')
    def library_settings(body:dict):
        try:return console.history.library().settings(body)
        except (ValueError,KeyError) as error:raise HTTPException(422,str(error))

    @app.get('/api/agent-library/documents/{identifier}/versions')
    def library_versions(identifier:str):return console.history.library().versions(identifier)

    @app.get('/api/agent-library/documents/{identifier}/issues')
    def library_issues(identifier:str):return console.history.library().issues(identifier)

    @app.post('/api/agent-library/documents/{identifier}/archive')
    def library_archive(identifier:str,body:dict):
        try:return console.history.library().archive(identifier,body['expected_version'],body['reason'],body.get('restore',False))
        except (ValueError,KeyError,TypeError) as error:raise HTTPException(409,str(error))

    @app.post('/api/agent-library/documents/{identifier}')
    def library_save(identifier:str,body:dict):
        try:return console.history.library().save(identifier,body['document'],body['expected_version'])
        except (ValueError,KeyError,TypeError) as error:raise HTTPException(409,str(error))

    @app.post('/api/agent-library/documents/{identifier}/rollback')
    def library_rollback(identifier:str,body:dict):
        try:return console.history.library().rollback(identifier,body['version'],body['expected_version'])
        except (ValueError,KeyError) as error:raise HTTPException(409,str(error))

    @app.post('/api/agent-library/documents/{identifier}/delete')
    def library_delete(identifier:str,body:dict):
        try:console.history.library().delete(identifier,body['expected_version']);return {'deleted':True}
        except (ValueError,KeyError) as error:raise HTTPException(409,str(error))

    @app.get('/api/agent-library/learning')
    def learning_jobs():
        from .experience import jobs
        return jobs(console.history.library())

    @app.post('/api/agent-library/learning')
    def learning_enqueue(body:dict):
        from .experience import enqueue
        try:return enqueue(console.history.library(),body['task_id'],manual=True)
        except (ValueError,KeyError) as error:raise HTTPException(422,str(error))

    @app.get('/api/agent-library/evidence')
    def learning_evidence(task_id:str):
        from .workflow_graph import status
        with console.history.db() as db:rows=db.execute("SELECT seq,time,data FROM events WHERE task_id=? AND kind='native_tool_result' ORDER BY seq DESC LIMIT 100",(task_id,)).fetchall()
        return [{'event_seq':r['seq'],'time':r['time'],'tool':(v:=json.loads(r['data'])).get('tool'),'status':status(v.get('result') or {})} for r in rows]

    @app.post('/api/agent-library/experience/{identifier}/publish')
    def learning_publish(identifier:str,body:dict):
        from .experience import publish
        try:return publish(console.history.library(),identifier,body['expected_version'],body['task_id'],body['event_seq'],body['reason'],body.get('expected_skill_version',0))
        except (ValueError,KeyError) as error:raise HTTPException(409,str(error))

    @app.post('/api/agent-library/learning/clear')
    def learning_clear(body:dict):
        if console.active or body.get('confirm') is not True:raise HTTPException(409,'请先结束当前任务并确认清空学习内容')
        console.history.library().clear_task_history();return {'cleared':True,'manual_configuration_retained':True}

    @app.get('/api/tasks/{identifier}/knowledge')
    def task_knowledge(identifier:str):
        if not console.history.task(identifier):raise HTTPException(404,'任务不存在')
        library=console.history.library()
        with library.db() as db:row=db.execute('SELECT data FROM snapshots WHERE task_id=?',(identifier,)).fetchone()
        snapshot=json.loads(row['data']) if row else None
        with console.history.db() as db:
            reads=[json.loads(r['data']) for r in db.execute("SELECT data FROM events WHERE task_id=? AND kind='knowledge_loaded' ORDER BY seq",(identifier,))]
            historical=[]
            for row in db.execute("SELECT seq,data FROM events WHERE task_id=? AND kind='native_tool_result' ORDER BY seq",(identifier,)):
                event=json.loads(row['data']);result=event.get('result') or {}
                if event.get('tool') not in {'history_recall','history_read'}:continue
                sources=result.get('hits',[]) if event['tool']=='history_recall' else result.get('sources',[])
                historical.append({'event_seq':row['seq'],'step_id':event.get('step_id'),'tool':event['tool'],'status':result.get('status'),
                    'sources':[{'source_id':s['source_id'],'task_id':s.get('task_id'),'time':s.get('time')} for s in sources if s.get('source_id')]})
        return {'snapshot':None if not snapshot else {'digest':snapshot['digest'],'soul_version':snapshot['soul']['version'],
            'task_profile':{'name':snapshot['task_profile']['name'],'version':snapshot['task_profile']['version']},
            'skills':[{'id':d['id'],'name':d['name'],'version':d['version']} for d in snapshot['skills']]},'reads':reads,'history_reads':historical}

    @app.post('/api/ui-errors')
    def ui_error(body:dict):
        console.history.event(None,{'kind':'ui_error','message':str(body.get('message',''))[:2000],'stack':str(body.get('stack',''))[:4000]})
        return {'recorded':True}

    @app.get('/api/tasks/{identifier}')
    def task(identifier:str):
        value=console.history.task(identifier)
        if value is None: raise HTTPException(404,'任务不存在')
        try:value['event_route']=console.runtime.route(identifier)
        except ValueError:value['event_route']=None
        return value

    @app.get('/api/messages')
    def messages(before:str|None=None): return console.history.messages(before)

    @app.get('/api/events')
    def events(after:int=0,task_id:str|None=None): return console.history.events(after,task_id)

    @app.get('/api/stream')
    async def stream(request:Request,after:int=0):
        async def records():
            try:cursor=max(after,int(request.headers.get('last-event-id','0')))
            except ValueError:cursor=after
            while not await request.is_disconnected():
                latest=await asyncio.to_thread(console.history.event_cursor)
                if latest!=cursor:
                    cursor=latest
                    yield 'id: '+str(cursor)+'\ndata: '+json.dumps({'kind':'state_changed','event_seq':cursor})+'\n\n'
                else:yield ': heartbeat\n\n'
                await asyncio.sleep(.7)
        return StreamingResponse(records(),media_type='text/event-stream')

    @app.get('/api/artifacts/{identifier}')
    def artifact(identifier:str):
        try: return FileResponse(console.history.artifact(identifier),media_type='image/png')
        except (KeyError,ValueError): raise HTTPException(404,'截图不存在')

    dist=ROOT/'web/dist'
    if (dist/'assets').is_dir(): app.mount('/assets',StaticFiles(directory=dist/'assets'),name='assets')

    @app.get('/admin')
    def admin_page():
        dist=ROOT/'web/dist'
        if not (dist/'admin.html').is_file(): raise HTTPException(503,'请先构建管理界面')
        return FileResponse(dist/'admin.html')

    @app.get('/')
    def index():
        if not (dist/'index.html').is_file(): raise HTTPException(503,'请先构建Web界面')
        response=FileResponse(dist/'index.html')
        response.set_cookie('acma_console',token,httponly=True,samesite='strict')
        return response
    return app
