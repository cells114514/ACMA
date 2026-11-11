"""Loopback Web console; one visible conversation and one task executor."""
import asyncio
from contextlib import asynccontextmanager
import json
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


class Console:
    def __init__(self, history=None, control=None):
        self.history = history or ConversationStore()
        self.control = control or Store()
        self.settings = RequestSettings()
        saved = self.history.setting('thinking', {'thinking':'disabled','reasoning_effort':'none'})
        self.settings.update(saved['thinking']=='enabled', saved['reasoning_effort'] if saved['reasoning_effort']!='none' else 'high',adaptive=saved.get('adaptive',True))
        self.active = None
        from .event_runtime import EventRuntime,uid
        self.runtime=EventRuntime(self.history);self.dispatch_owner=uid('dispatcher')
        self.execution_lock=threading.RLock()
        self.worker = None
        self.worker_ready = False
        self.worker_error = None
        self.stopping = threading.Event()
        self.lock = threading.RLock()
        self.generation = 0
        self.budget_hold=False # Kept in diagnostics; never used to block other events.

    def start(self):
        # Checkpoints are history, never authority to re-enter a tool node.
        try:self.runtime.acquire(self.dispatch_owner)
        except ValueError as error:self.worker_error=str(error);return
        self.runtime.recover(self.control)
        self.history.import_legacy()
        try:
            recovered=self.history.recover_captures(self.control)
            if recovered:self.history.event(None,{'kind':'capture_index_recovered','count':recovered,'task_replayed':False})
        except Exception as error:self.history.event(None,{'kind':'capture_recovery_failed','reason':str(error)[:1000]})
        def worker_loop():
            worker = Worker(self.control, GuestBackend(), host_control=True)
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
                    if not worker.tick(): self.stopping.wait(.15)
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
            from .deep_agent import provider_model
            library=self.history.library();recover(library)
            while not self.stopping.is_set():
                if self.active:
                    self.stopping.wait(2);continue
                try:worked=draft_next(library,lambda:provider_model(self.history.setting('api',{})))
                except Exception as error:
                    self.history.event(None,{'kind':'experience_worker_error','error_type':type(error).__name__});worked=False
                if not worked:self.stopping.wait(2)
        threading.Thread(target=experience_loop,daemon=True,name='acma-experience-drafts').start()

    def submit(self, text, supplement=False, client_id=None, conversation_id=None, target_task_id=None,attachments=None):
        with self.lock:
            from .vm_binding import status as binding_status
            if binding_status()['restart_required']:raise ValueError('虚拟机绑定已修改，请重载服务后发送新任务，避免操作旧客户机')
            if conversation_id and conversation_id!=self.history.conversation_id:raise ValueError('历史已经清空，请刷新后提交新任务')
            from .user_images import validate
            attachments=validate(self.history,attachments or [])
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
            self.budget_hold=False
            return identifier

    def continue_task(self,identifier,version=None,request_id=None):
        with self.lock:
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
            from langgraph.checkpoint.sqlite import SqliteSaver
            with SqliteSaver.from_conn_string(str(self.history.directory/'checkpoints.sqlite3')) as checkpoint:
                checkpoint.setup();checkpoint.delete_thread(self.history.conversation_id)
            self.generation+=1;self.budget_hold=False
            self.runtime.clear()
            identifier=self.history.clear_history()
            return {'conversation_id':identifier,'cleared':True}

    def run_jobs(self):
        while not self.stopping.is_set():
            if not self.dispatch_once():self.stopping.wait(.2)

    def dispatch_once(self):
        with self.execution_lock:
            self.runtime.acquire(self.dispatch_owner)
            from .vm_tools import VMTools
            self.runtime.tick(self.control,VMTools())
            event=self.runtime.claim(self.dispatch_owner)
            if not event:return False
            task=event['task_id']
            if event['type'] not in {'web.message','web.continue','task.wake'}:
                self.runtime.acknowledge(event['id'],'ignored');return True
            try:
                record=self.history.task(task)
                if not record or event['generation']!=self.history.conversation_id:
                    self.runtime.acknowledge(event['id'],'ignored');return True
                self.run_task(task,record['goal'],event=event)
            except Exception as error:
                from .event_runtime import EventSuperseded
                if isinstance(error,EventSuperseded):
                    self.runtime.acknowledge(event['id'],'ignored')
                    if self.active:
                        self.active.stop_watch()
                        from .action_identity import retire
                        retire(self.control,self.active.task_id,self.active.run_id)
                        self.active=None
                    return True
                with self.lock:
                    if event['generation']==self.history.conversation_id:self.runtime.fail(event,str(error)[:1000])
                    if self.active:
                        self.active.stop_watch()
                        from .action_identity import retire
                        retire(self.control,self.active.task_id,self.active.run_id)
                        self.active=None
            return True

    def run_task(self, identifier, goal, generation=None,event=None):
        with self.execution_lock:return self._run_task(identifier,goal,generation,event)

    def _run_task(self, identifier, goal, generation=None,event=None):
        from .deep_agent import ToolBridge, BudgetExpired, build_graph, provider_model
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langchain_core.messages import HumanMessage
        with self.lock:
            if event and event['generation']!=self.history.conversation_id:
                from .event_runtime import EventSuperseded
                raise EventSuperseded('旧代次事件不进入新对话')
            if generation is not None and generation!=self.generation:
                if self.history.task(identifier):self.history.event(identifier,{'kind':'session_finished','result':{'state':'cancelled','summary':'用户结束了尚未开始的排队任务；未派发动作。'}})
                return
            event=event or self.runtime.claim_task(identifier,self.dispatch_owner)
            continued=event['type'] in {'web.continue','task.wake'}
            snapshot=self.runtime.latest_snapshot(identifier) if continued else None
            bridge=ToolBridge(self.control,self.history,identifier,goal,self.settings)
            if snapshot:bridge.restore(snapshot)
            elif continued:bridge.needs_observation=True
            automatic=event['type']=='task.wake'
            if automatic and snapshot:
                bridge.budget_seconds=snapshot['budget_seconds'];bridge.engine.seconds=bridge.budget_seconds
                remaining=snapshot['expires_at']-time.time();bridge.expires=time.monotonic()+max(0,remaining)
                bridge.start=time.monotonic()-(bridge.budget_seconds-max(0,remaining));bridge.engine.started=bridge.start
            run=self.runtime.begin(identifier,event['id'],bridge.budget_seconds,resume_run=snapshot['run_id'] if automatic and snapshot else None,owner=event['owner'])
            bridge.attach_runtime(self.runtime,event,run)
            bridge.consume_supplements()
            if continued:
                self.history.message(identifier,'user',f'继续原任务，给予{bridge.budget_seconds}秒；电脑任务先核对未决动作并重新观察，不重做已完成步骤；纯对话继续回答，不操作电脑。',link_kind='continuation')
            self.active = bridge
            bridge.execution_available=self.worker_ready
            bridge.start_watch()
            self.runtime.save_snapshot(identifier,run,bridge.snapshot())
        self.history.task_state(identifier,'running')
        result = {'state':'needs_review','verified':False}
        try:
            with self.lock:
                if bridge.cancelled.is_set():raise RuntimeError('用户已结束任务，未启动')
                from .reconciliation import pending
                outstanding=pending(self.control)
                if outstanding:
                    bridge.emit({'kind':'reconciliation_required','actions':outstanding,'new_task_accepted':True,'replayed':False})
                if continued and bridge.engine.contract:bridge.activate_execution()
            model = provider_model(self.history.setting('api',{}))
            if hasattr(model,'acma_budget_guard'):model.acma_budget_guard=bridge.check_budget
            if hasattr(model,'acma_usage_callback'):model.acma_usage_callback=lambda usage:bridge.emit({'kind':'model_usage','usage':usage})
            path = self.history.directory/'checkpoints.sqlite3'
            with SqliteSaver.from_conn_string(str(path)) as checkpointer:
                graph = build_graph(bridge,model,checkpointer)
                config = {'configurable':{'thread_id':self.history.conversation_id},'recursion_limit':100000,'max_concurrency':1}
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
                output = graph.invoke({'messages':[HumanMessage(content='['+label+' '+identifier+']\n'+goal,id='input-'+identifier+('-'+run if continued else ''))]},config)
                if bridge.routing_result:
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
        except Exception as error:
            if bridge.remaining()<=0:bridge.expire()
            result = {'state':'budget_exhausted' if bridge.expired or isinstance(error,BudgetExpired) else 'cancelled' if bridge.cancelled.is_set() else 'error','verified':False,'error':str(error)[:1500]}
        finally:
            bridge.stop_watch()
            self.runtime.reporting(identifier,run)
            if bridge.cancelled.is_set() and result['state']=='budget_exhausted':result['state']='cancelled'
            if result['state']=='budget_exhausted':
                self.budget_hold=False # One waiting task never blocks independent web events.
            try:
                if bridge.runtime_started:
                    if result['state']=='waiting_event':self.control.control('pause_requested')
                    else:bridge.engine.cleanup_execution()
            except Exception as error: result['cleanup_error'] = str(error)
            # Factual fallback always available; a stopped task is never silently lost.
            steps = bridge.engine.plan_state.context().get('steps',[])
            from .task_report import facts,render,progress_from_model,summary_messages
            from .guest_commands import shells
            result['persistent_shells']=[s for s in shells(self.control,100) if s['origin_task_id']==identifier and s['start_action_state'] in {'succeeded','running','unknown'} and s['last_observed_state'] not in {'succeeded','failed','stopped','cancelled','timed_out'}]
            report=facts(result,steps,time.monotonic()-bridge.start,bridge.expired,bridge.vm_tools.pending(),bridge.engine.ledger,budget_seconds=bridge.budget_seconds)
            result['completion_attribution']=report
            direct=result.get('state') in {'answered','ignored'}
            summary=result['answer'] if direct else render(report)
            self.history.event(identifier,{'kind':'authoritative_task_outcome','run_id':bridge.run_id,'report':report})
            try:
                if 'model' in locals() and not direct and result['state']!='waiting_event':
                    summary_model=model.model_copy(update={'extra_body':{'thinking':{'type':'disabled'}},'max_tokens':700,'timeout':30,
                        'model_kwargs':{**getattr(model,'model_kwargs',{}),'timeout':30},'acma_budget_guard':None})
                    messages=summary_messages(bridge.profile_snapshot,bridge.engine.user_requests,report,steps,
                        bridge.engine.summary_observation(),bridge.engine.ledger[-5:])
                    persona={'soul_version':bridge.profile_snapshot['soul']['version'],'soul_enabled':bridge.profile_snapshot['soul']['enabled'],
                             'snapshot_digest':bridge.profile_snapshot['digest']}
                    import hashlib
                    self.history.event(identifier,{'kind':'task_summary_request','run_id':bridge.run_id,**persona,
                        'system_sha256':hashlib.sha256(messages[0].text.encode('utf-8')).hexdigest(),'source':'task_pinned_soul'})
                    t=time.monotonic()
                    reply=summary_model.invoke(messages)
                    summary=render(report,progress_from_model(reply.text))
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
                        with SqliteSaver.from_conn_string(str(path)) as checkpoint:
                            graph=build_graph(bridge,model,checkpoint)
                            if not direct or graph.get_state(config).next:archive_checkpoint(graph,config,summary)
                    else:
                        self.history.event(identifier,{'kind':'checkpoint_requires_reconciliation','automatic_replay':False})
            except Exception as error:
                self.history.event(identifier,{'kind':'checkpoint_archive_failed','reason':str(error)[:500],'automatic_replay':False})
            snapshot=bridge.snapshot()
            from .action_identity import retire
            retire(self.control,identifier,run)
            self.runtime.complete(identifier,run,event['id'],result,snapshot,summary)
            with self.lock: self.active = None
            try:
                self.history.library().record_success(identifier)
                if result.get('state')=='verified' and self.history.library().settings()['auto_learning']:
                    from .experience import enqueue
                    enqueue(self.history.library(),identifier)
            except Exception as error:self.history.event(identifier,{'kind':'experience_enqueue_failed','error_type':type(error).__name__})

    def command(self, command,target_task_id=None,version=None):
        with self.lock:return self._command(command,target_task_id,version)

    def settings_changed(self,sections):
        sections=sorted(set(sections)&{'thinking','api','appearance','task_budget_seconds'})
        if not sections:return
        event=self.runtime.emit('web.settings_changed',None,{'sections':sections},
            'settings:'+','.join(sections)+':'+str(int(time.time())),source='web_gui')
        self.runtime.acknowledge(event)
        self.history.event(None,{'kind':'settings_changed','sections':sections})

    def _command(self, command,target_task_id=None,version=None):
        current=self.active.task_id if self.active else None
        if current and target_task_id and current!=target_task_id:raise ValueError('控制操作目标不是当前活动任务')
        if current:self.runtime.ensure_task(current)
        if command == 'stop':
            self.generation += 1
            if self.active: self.active.cancelled.set(); self.active.engine.stop_event.set()
            self.control.control('stop_requested')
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
        self.stopping.set()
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


class Continuation(BaseModel):
    version: int = Field(ge=0,strict=True)
    request_id: str = Field(min_length=1,max_length=64)


def create_app(console=None, start_worker=True):
    console = console or Console()
    token = secrets.token_urlsafe(32)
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
        runtime=console.runtime.status()
        return {**console.history.snapshot(),'event_runtime':runtime,'usage':console.history.usage_totals(),'runtime_engine':'deepagents-event-driven-v1','controller':console.control.mode(),
                'budget':{'seconds':console.active.budget_seconds if console.active else task_budget(console.history),'remaining_seconds':console.active.remaining() if console.active else None,'expires_at':time.time()+console.active.remaining() if console.active else None},
                'continuable_tasks':[r['task_id'] for r in runtime['routes'] if r['recoverable'] and r['state'] in {'waiting_continue','needs_review','waiting_event'}],
                'worker_ready':console.worker_ready,'worker_error':console.worker_error,
                'active_task':console.active.task_id if console.active else None,'thinking':console.settings.configuration()}

    @app.post('/api/messages')
    def message(body:Message):
        try: return {'task_id':console.submit(body.text.strip(),body.supplement,body.client_id,body.conversation_id,body.target_task_id,body.attachments)}
        except ValueError as error: raise HTTPException(409,str(error))

    @app.post('/api/control/{command}')
    def control(command:str,body:dict|None=None):
        try: return console.command(command,(body or {}).get('target_task_id'),(body or {}).get('version'))
        except ValueError as error: raise HTTPException(409,str(error))

    @app.post('/api/settings')
    def settings(body:dict):
        try: console.settings.update(bool(body['enabled']),body['effort'],adaptive=body.get('adaptive',False))
        except (ValueError,KeyError) as error: raise HTTPException(422,str(error))
        value=console.settings.configuration()
        console.history.setting('thinking',value=value)
        console.settings_changed(['thinking'])
        return value

    @app.get('/api/preferences')
    def preferences():
        from .console_settings import public_settings
        return public_settings(console.history)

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
    def task_graph(identifier:str):
        try:return console.history.workflow_graph(identifier)
        except KeyError:raise HTTPException(404,'任务不存在')

    @app.get('/api/knowledge/status')
    def knowledge_status():return console.history.knowledge().status()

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

    @app.get('/')
    def index():
        if not (dist/'index.html').is_file(): raise HTTPException(503,'请先构建Web界面')
        response=FileResponse(dist/'index.html')
        response.set_cookie('acma_console',token,httponly=True,samesite='strict')
        return response
    return app
