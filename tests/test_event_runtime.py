"""Event admission, recovery and identity tests; no real guest or model API."""
import copy
import json
import sqlite3
import time
import unittest
from unittest.mock import patch
import test_console as support
from test_model_session import AutoStore,FakeDispatcher
from test_p3 import plan
from acma.event_runtime import EventRuntime
from acma.console_service import Console
from acma.deep_agent import ToolBridge,BudgetDispatcher
from acma.model_session import RequestSettings
from acma.control import Store,VM_ID
from acma.action_identity import bind


class EventRuntimeTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def runtime(self):return EventRuntime(self.ledger)
    def start(self,runtime,text='测试目标'):
        task=runtime.receive(text,[],None,text);event=runtime.claim_task(task,'test-owner')
        run=runtime.begin(task,event['id'],300)
        return task,event,run

    def test_atomic_message_event_source_and_duplicate_detection(self):
        runtime=self.runtime();task=runtime.receive('目标',[],'browser-id','目标')
        self.assertEqual(runtime.receive('目标',[],'browser-id','目标'),task)
        with self.assertRaises(ValueError):runtime.receive('另一个目标',[],'browser-id','另一个目标')
        route=runtime.route(task);message=self.ledger.task_messages(task)[0]
        self.assertEqual(route['source_message_id'],message['id']);self.assertEqual(route['channel'],'web_gui')
        self.assertEqual(runtime.status()['pending_events'],1)
        with self.ledger.db() as db:self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone()[0],1)

    def test_second_dispatcher_cannot_recover_a_live_owner(self):
        runtime=self.runtime();runtime.acquire('one')
        with self.assertRaises(ValueError):runtime.acquire('two')
        runtime.release('two')
        with self.assertRaises(ValueError):runtime.acquire('two')
        runtime.release('one');runtime.acquire('two')

    def test_claim_owner_and_single_run_per_event_are_enforced(self):
        runtime=self.runtime();task=runtime.receive('目标',[],None,'目标');event=runtime.claim('owner')
        with self.assertRaises(ValueError):runtime.begin(task,event['id'],300,owner='old-owner')
        runtime.begin(task,event['id'],300,owner='owner')
        with self.assertRaises(ValueError):runtime.begin(task,event['id'],300,owner='owner')

    def test_crash_before_begin_reclaims_but_started_run_never_replays(self):
        runtime=self.runtime();task=runtime.receive('目标',[],None,'目标')
        first=runtime.claim('one');self.assertEqual(first['owner'],'one')
        runtime.recover();second=runtime.claim('two');self.assertEqual(second['id'],first['id'])
        run=runtime.begin(task,second['id'],300);runtime.save_snapshot(task,run,{'task_id':task})
        self.assertEqual(runtime.recover(),1);self.assertIsNone(runtime.claim('three'))
        self.assertEqual(runtime.route(task)['state'],'needs_review')
        self.assertEqual(runtime.latest_snapshot(task)['task_id'],task)

    def test_continuation_requires_exact_task_version_and_deduplicates(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        runtime.finish(task,run,'budget_exhausted',{'task_id':task})
        route=runtime.route(task)
        with self.assertRaises(ValueError):runtime.continuation(task,None,'click')
        with self.assertRaises(ValueError):runtime.continuation(task,route['version']-1,'click')
        first=runtime.continuation(task,route['version'],'click')
        self.assertEqual(first,runtime.continuation(task,route['version'],'click'))
        other,_,other_run=self.start(runtime,'B')
        runtime.finish(other,other_run,'budget_exhausted')
        with self.assertRaises(ValueError):runtime.continuation(other,runtime.route(other)['version'],'click')
        with self.assertRaises(ValueError):runtime.continuation(task,route['version'],'different-click')

    def test_reply_outbox_is_exactly_one_web_message_and_cannot_change_task(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        message=runtime.publish(task,run,'进展','delivery-key')
        self.assertEqual(message,runtime.publish(task,run,'进展','delivery-key'))
        self.assertEqual(len(self.ledger.task_messages(task)),2)
        other,_,_=self.start(runtime,'B')
        with self.assertRaises(ValueError):runtime.publish(other,run,'串任务','delivery-key')
        with self.assertRaises((ValueError,sqlite3.IntegrityError)):runtime.publish(other,run,'串任务','wrong')
        with self.ledger.db() as db:self.assertEqual(db.execute("SELECT count(*) FROM reply_outbox WHERE delivery_key='wrong'").fetchone()[0],0)

    def test_same_step_id_is_scoped_and_plan_identity_is_strict(self):
        runtime=self.runtime();a,_,ar=self.start(runtime,'A');b,_,br=self.start(runtime,'B')
        base={'revision':1,'steps':[dict(plan()['steps'][0],status='pending')]}
        runtime.sync_plan(a,ar,dict(base,task_id=a));runtime.sync_plan(b,br,dict(base,task_id=b))
        with self.assertRaises(ValueError):runtime.sync_plan(a,ar,dict(base,task_id=b))
        with self.assertRaises(ValueError):runtime.sync_plan(a,br,dict(base,task_id=a))
        with self.ledger.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM task_steps WHERE step_id=?',('observe',)).fetchone()[0],2)

    def test_old_events_expire_after_history_clear(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        runtime.finish(task,run,'budget_exhausted');old=self.ledger.conversation_id
        self.ledger.clear_history()
        self.assertNotEqual(self.ledger.conversation_id,old)
        with self.assertRaises(ValueError):runtime.continuation(task,1,'old-tab')
        self.assertIsNone(runtime.claim('new-generation'))

    def test_pause_blocks_queued_or_waiting_auto_wake_until_explicit_resume(self):
        runtime=self.runtime();task=runtime.receive('目标',[],None,'目标')
        runtime.control_event('pause')
        self.assertIsNone(runtime.claim('owner'));self.assertEqual(runtime.route(task)['state'],'paused_by_user')
        runtime.resume_wait(task);self.assertEqual(runtime.claim('owner')['task_id'],task)

    def test_unrelated_receipt_cannot_wake_and_waits_survive_restart(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        state={'task_id':task,'revision':1,'steps':[dict(plan()['steps'][0],status='pending')]}
        runtime.sync_plan(task,run,state)
        wait=runtime.wait(task,run,'observe',1,'operation.receipt','receipt-A',time.time()+60)
        runtime.finish(task,run,'waiting_event',{'task_id':task})
        runtime.recover();self.assertEqual(runtime.route(task)['state'],'waiting_event')
        other,_,_=self.start(runtime,'B');foreign=runtime.emit('operation.receipt',other,{},'foreign')
        with self.assertRaises(ValueError):runtime.wake(task,'operation.receipt','receipt-A',foreign)
        own=runtime.emit('operation.receipt',task,{},'own')
        self.assertEqual(runtime.wake(task,'operation.receipt','other-receipt',own),[])
        self.assertEqual(runtime.wake(task,'operation.receipt','receipt-A',own),[wait])

    def test_due_wait_enqueues_once_preserving_original_run(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        state={'task_id':task,'revision':1,'steps':[dict(plan()['steps'][0],status='pending')]}
        runtime.sync_plan(task,run,state)
        runtime.wait(task,run,'observe',1,'timer.due','timer',time.time()-1)
        runtime.finish(task,run,'waiting_event',{'task_id':task,'run_id':run})
        control=Store(self.path/'control')
        runtime.tick(control,None);runtime.tick(control,None)
        wake=runtime.claim('owner');self.assertEqual(wake['type'],'task.wake')
        self.assertEqual(wake['payload']['run_id'],run)
        self.assertEqual(runtime.begin(task,wake['id'],300,resume_run=run),run)
        self.assertIsNone(runtime.claim('owner'))

    def test_model_routing_amendment_keeps_one_original_user_message(self):
        runtime=self.runtime();target,_,run=self.start(runtime,'原目标')
        runtime.finish(target,run,'budget_exhausted')
        source,event,source_run=self.start(runtime,'补充新要求')
        before=len(self.ledger.messages())
        result=runtime.route_message(source,event['id'],'amend_task',target,runtime.route(target)['version'])
        self.assertEqual(result['target_task_id'],target)
        self.assertEqual(len(self.ledger.messages()),before)
        self.assertEqual(runtime.supplements(target)[0]['text'],'补充新要求')
        self.assertEqual(runtime.route(target)['state'],'waiting_continue')
        with self.assertRaises(ValueError):runtime.route_message(source,event['id'],'amend_task',target,99)

    def test_dead_owner_lease_can_be_recovered_without_waiting_for_expiry(self):
        runtime=self.runtime();runtime.acquire('old-owner')
        with patch('acma.event_runtime.process_alive',return_value=False):runtime.acquire('new-owner')
        with self.ledger.db() as db:self.assertEqual(json.loads(db.execute("SELECT value FROM settings WHERE key='event_dispatcher_lease'").fetchone()[0])['owner'],'new-owner')

    def test_completion_reply_state_and_ack_commit_or_roll_back_together(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        snapshot={'task_id':task};result={'state':'budget_exhausted','verified':False}
        deliver=runtime._deliver
        def fail_after_delivery(*args,**kwargs):deliver(*args,**kwargs);raise OSError('injected crash before commit')
        with patch.object(runtime,'_deliver',side_effect=fail_after_delivery):
            with self.assertRaises(OSError):runtime.complete(task,run,event['id'],result,snapshot,'是否继续？')
        self.assertEqual(runtime.route(task)['state'],'running')
        self.assertEqual(len(self.ledger.task_messages(task)),1)
        with self.ledger.db() as db:self.assertEqual(db.execute('SELECT state FROM event_inbox WHERE id=?',(event['id'],)).fetchone()[0],'claimed')
        runtime.complete(task,run,event['id'],result,snapshot,'是否继续？')
        version=runtime.route(task)['version']
        runtime.complete(task,run,event['id'],result,snapshot,'是否继续？')
        self.assertEqual(runtime.route(task)['version'],version)
        self.assertEqual(len(self.ledger.task_messages(task)),2)

    def test_suspended_task_deadline_reports_without_model_even_when_dispatcher_busy(self):
        runtime=self.runtime();task,event,run=self.start(runtime)
        snapshot={'task_id':task,'run_id':run,'budget_seconds':1,'expires_at':time.time()-1,'plan':{'steps':[]}}
        runtime.wait(task,run,None,0,'timer.due','wait',time.time()+60)
        runtime.finish(task,run,'waiting_event',snapshot);runtime.acknowledge(event['id'])
        runtime.control_event('pause')
        control=Store(self.path/'control')
        runtime.tick(control,None);runtime.tick(control,None)
        self.assertEqual(runtime.route(task)['state'],'waiting_continue')
        self.assertEqual(self.ledger.task(task)['state'],'budget_exhausted')
        replies=[m for m in self.ledger.task_messages(task) if m['role']=='assistant']
        self.assertEqual(len(replies),1);self.assertIn('是否继续',replies[0]['text'])
        self.assertIsNone(runtime.claim('owner'))
        with control.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],0)

    def test_legacy_queued_task_with_prior_actions_is_not_replayed(self):
        runtime=self.runtime();task=self.ledger.create_task('旧目标')
        self.ledger.tool_begin('old-call',task,'create_plan',{})
        runtime.recover(Store(self.path/'control'))
        self.assertEqual(runtime.route(task)['state'],'needs_review')
        self.assertIsNone(runtime.claim('owner'))
        with self.assertRaisesRegex(ValueError,'快照'):runtime.continuation(task,runtime.route(task)['version'],'old-continue')


class ControllerIdentityTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def context(self):
        store=Store(self.path/'control');store.set_mode('running')
        p={'task_id':'A','revision':1,'steps':[{'id':'same','status':'pending'}]}
        bind(store,'A','run-A',p);bind(store,'B','run-B',dict(p,task_id='B'))
        identity={'task_id':'A','run_id':'run-A','step_id':'same','plan_revision':1,'control_epoch':0,'level':'step'}
        return store,{'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{},'_acma_identity':identity}

    def test_task_run_step_revision_checked_before_queue(self):
        store,spec=self.context();self.assertTrue(store.submit(spec,'A'))
        for key,value in [('task_id','B'),('run_id','run-B'),('step_id','other'),('plan_revision',2),('control_epoch',99)]:
            bad=copy.deepcopy(spec);bad['_acma_identity'][key]=value
            with self.assertRaises(ValueError):store.submit(bad,'A')
        with self.assertRaises(ValueError):store.submit({k:v for k,v in spec.items() if k!='_acma_identity'},'A')

    def test_control_change_or_new_run_cancels_undispatched_old_actions(self):
        store,spec=self.context();old=store.submit(spec,'A')
        store.control('pause_requested');self.assertIsNone(store.claim())
        self.assertEqual(store.get(old)['state'],'cancelled')
        store.set_mode('running');spec['_acma_identity']['control_epoch']=1
        old=store.submit(spec,'A');bind(store,'A','new-run',{'task_id':'A','revision':1,'steps':[{'id':'same','status':'pending'}]})
        self.assertIsNone(store.claim());self.assertEqual(store.get(old)['state'],'cancelled')

    def test_task_level_capture_cannot_be_used_to_bypass_step_ownership(self):
        store,spec=self.context();spec['_acma_identity'].update(step_id=None,level='task')
        with self.assertRaises(ValueError):store.submit(spec,'A')
        spec['tool']='get_desktop_state';self.assertTrue(store.submit(spec,'A'))

    def test_late_receipt_keeps_its_original_identity(self):
        store,spec=self.context();old=store.submit(spec,'A');store.claim()
        bind(store,'A','new-run',{'task_id':'A','revision':1,'steps':[{'id':'same','status':'pending'}]})
        store.finish(old,'succeeded',{'apps':[]})
        row=store.get(old);self.assertEqual(row['task_id'],'A');self.assertEqual(row['identity']['run_id'],'run-A')

    def test_capture_and_pointer_geometry_cannot_cross_task_or_run(self):
        from acma.control import now
        store,spec=self.context();images=[]
        for task,run,x in [('A','run-A',10),('B','run-B',999)]:
            observed=copy.deepcopy(spec);observed['tool']='get_window_state';observed['arguments']={'pid':1,'window_id':2}
            observed['_acma_identity'].update(task_id=task,run_id=run)
            action=store.submit(observed,task);images.append(action)
            store.finish(action,'succeeded',{'pid':1,'window_id':2,'capture_id':'capture','observed_at':now(),'window_bounds':{'x':0,'y':0,'width':2000,'height':1000},
                'elements':[{'element_token':'same-token','role':'Edit','label':'test','frame':{'x':x,'y':10,'w':30,'h':20}}]})
        mouse={'vm_id':VM_ID,'kind':'desktop','tool':'click','arguments':{'pid':1,'window_id':2,'element_token':'same-token'}}
        source=store.pointer_source(mouse,spec['_acma_identity'])
        self.assertEqual(source['source_action'],images[0]);self.assertEqual(source['points'][0][0],25)
        mouse.update(capture=images[1],_acma_identity=spec['_acma_identity'])
        with self.assertRaisesRegex(ValueError,'Capture task/run'):store.submit(mouse,'A')

    def test_worker_rechecks_ownership_at_actual_dispatch_boundary(self):
        from acma.control import Worker
        from unittest.mock import Mock
        store,spec=self.context();action=store.submit(spec,'A');store.claim()
        store.control('pause_requested');store.set_mode('running')
        backend=Mock();state,result=Worker(store,backend).execute(action,store.get(action)['spec'])
        self.assertEqual(state,'refused');self.assertFalse(result['dispatched']);backend.cua.assert_not_called()


class EventBridgeTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def setup_bridge(self):
        console=Console(self.ledger,AutoStore(self.path/'control'));console.control.set_mode('running')
        task=console.submit('观察任务');event=console.runtime.claim('test')
        bridge=ToolBridge(console.control,self.ledger,task,'观察任务',RequestSettings())
        bridge.engine.dispatcher=FakeDispatcher(console.control)
        run=console.runtime.begin(task,event['id'],300);bridge.attach_runtime(console.runtime,event,run)
        return console,bridge

    def test_completion_refresh_keeps_completed_step_ownership(self):
        console,bridge=self.setup_bridge()
        definition=plan();definition['completion']=[{'kind':'file_equals','app':'','label':'result.txt','value':'expected'}]
        bridge.call('plan','create_plan',definition)
        step=bridge.engine.plan_state.data['steps'][0]
        step['status']='completed';bridge.engine.plan_state.data['current_step_id']=None
        bridge.sync_identity();bridge.operation_step_id=None
        from test_p3 import ReviewDispatcher
        bridge.engine.dispatcher=BudgetDispatcher(bridge,ReviewDispatcher(console.control))
        result=bridge.call('finish-read','finish',{})
        self.assertEqual(result['verification']['status'],'awaiting_model_review')
        with console.control.db() as db:
            rows=[dict(r) for r in db.execute('SELECT identity,spec FROM actions WHERE task_id=?',(bridge.task_id,))]
        self.assertTrue(rows)
        for row in rows:
            identity=json.loads(row['identity'])
            self.assertEqual(identity['step_id'],step['id'])
            self.assertEqual(identity['run_id'],bridge.run_id)
            self.assertEqual(identity['level'],'step')
        self.assertIsNone(bridge.operation_step_id)

    def test_snapshot_restore_preserves_plan_but_requires_fresh_observation(self):
        console,bridge=self.setup_bridge();self.assertTrue(bridge.call('plan','create_plan',plan())['accepted'])
        result=bridge.call('apps','list_apps',{})
        self.assertNotIn('error',result)
        bridge.engine.agent.command_jobs={'old-job':{'operation':'wait','signature':'old-signature'}}
        bridge.engine.agent.pending_input={(12,34):{'text':'already sent','status':'unknown','operation_id':'1'}}
        snapshot=bridge.snapshot()
        console.runtime.finish(bridge.task_id,bridge.run_id,'budget_exhausted',snapshot)
        route=console.runtime.route(bridge.task_id);console.continue_task(bridge.task_id,route['version'],'continue-1')
        event=console.runtime.claim('test');restored=ToolBridge(console.control,self.ledger,bridge.task_id,'观察任务',RequestSettings())
        restored.restore(snapshot);new=console.runtime.begin(bridge.task_id,event['id'],300);restored.attach_runtime(console.runtime,event,new)
        self.assertNotEqual(new,bridge.run_id);self.assertTrue(restored.needs_observation)
        self.assertIn('old-job',restored.engine.agent.command_jobs)
        self.assertEqual(restored.engine.agent.pending_input[(12,34)]['text'],'already sent')
        self.assertFalse(restored.engine.agent.pending_input[(12,34)]['fresh_reference'])
        self.assertIsNone(restored.engine.agent.observation)
        self.assertEqual(restored.engine.plan_state.data['steps'],snapshot['plan']['steps'])
        with self.assertRaises(ValueError):restored.validate_evidence([1])
        bad=copy.deepcopy(snapshot);bad['task_id']='other'
        with self.assertRaises(ValueError):restored.restore(bad)

    def test_supplement_is_applied_once_at_decision_boundary(self):
        console,bridge=self.setup_bridge();console.active=bridge
        console.submit('补充观察要求',True,target_task_id=bridge.task_id,client_id='amend-1')
        self.assertEqual(bridge.engine.user_requests,['观察任务'])
        bridge.consume_supplements();bridge.consume_supplements()
        self.assertEqual(bridge.engine.user_requests,['观察任务','补充观察要求'])
        self.assertEqual(len(bridge.applied_events),1)
        self.assertIsNone(console.runtime.claim('test'))

    def test_wait_tool_does_not_dispatch_and_does_not_extend_budget(self):
        console,bridge=self.setup_bridge();bridge.call('plan','create_plan',plan());expires=bridge.expires
        result=bridge.call('wait','wait_for_event',{'kind':'timer.due','key':'short','step_id':'observe','reason':'稍后观察','timeout_seconds':1})
        self.assertEqual(result['state'],'waiting_event');self.assertEqual(bridge.expires,expires)
        self.assertEqual(bridge.dispatch_count,0)
        with console.control.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],0)

    def test_retired_run_timer_cannot_pause_another_active_task(self):
        console,bridge=self.setup_bridge()
        console.runtime.finish(bridge.task_id,bridge.run_id,'needs_review',bridge.snapshot())
        bridge.expires=time.monotonic()-1;bridge.expire()
        self.assertEqual(console.control.mode(),'running')
        with self.assertRaises(ValueError):console.runtime.save_snapshot(bridge.task_id,bridge.run_id,bridge.snapshot())

    def test_retired_run_cannot_publish_late_model_response(self):
        console,bridge=self.setup_bridge()
        console.runtime.finish(bridge.task_id,bridge.run_id,'needs_review',bridge.snapshot())
        with self.assertRaises(ValueError):console.runtime.publish(bridge.task_id,bridge.run_id,'迟到回复','late',link_kind='model_response')
        self.assertEqual(len(self.ledger.task_messages(bridge.task_id)),1)

    def test_pending_command_status_is_readable_but_not_completion_or_fresh_desktop(self):
        console,bridge=self.setup_bridge();bridge.call('plan','create_plan',plan())
        action=console.control.submit({'vm_id':VM_ID,'kind':'command','script':'Start-Sleep -Seconds 1','_acma_identity':bridge.action_identity()},bridge.task_id)
        console.control.claim();bridge.engine.agent.command_jobs[action]={'operation':'wait','signature':'fixture'}
        console.control.set_mode('unknown');bridge.needs_observation=True
        result=bridge.call('status','command_status',{'action_id':action})
        self.assertEqual(result['state'],'running');self.assertTrue(bridge.needs_observation)
        completion=bridge.call('complete','update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'still running'})
        self.assertIn('error',completion)


class EventLoopSDKTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def model(self,callback):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        class Model(BaseChatModel):
            @property
            def _llm_type(self):return 'event-loop-fixture'
            def bind_tools(self,tools,**kwargs):return self
            def _generate(self,messages,**kwargs):
                return ChatResult(generations=[ChatGeneration(message=callback(messages,AIMessage))])
        return Model()

    def console(self):
        c=Console(self.ledger,AutoStore(self.path/'control'));c.control.set_mode('running');c.worker_ready=True
        return c

    def state(self,messages):
        for message in reversed(messages):
            if message.type=='human' and isinstance(message.content,list):
                text=message.content[0].get('text','')
                if text.startswith(('当前对话状态','当前执行状态')):return json.JSONDecoder().raw_decode(text[text.index('{'):])[0]
        raise AssertionError('No authoritative event state')

    def test_wait_releases_model_and_auto_wake_reuses_run_and_deadline(self):
        states=[]
        def callback(messages,AI):
            if '用中文简述' in messages[0].text:return AI(content='{"progress_summary":"等待结束，仍需后续核对。"}')
            state=self.state(messages);states.append(state)
            if state['plan']['revision']==0:return AI(content='',tool_calls=[{'id':'plan-1','name':'create_plan','args':{'plan':plan()}}])
            if state['trigger_event']['type']=='web.message':return AI(content='',tool_calls=[{'id':'wait-1','name':'wait_for_event','args':{'kind':'timer.due','key':'timer','step_id':'observe','reason':'等待片刻再观察','timeout_seconds':1}}])
            return AI(content='等待条件已结束，未执行电脑操作。')
        console=self.console();task=console.submit('观察任务')
        with patch('acma.deep_agent.provider_model',return_value=self.model(callback)):
            self.assertTrue(console.dispatch_once(wait=True))
            self.assertEqual(self.ledger.task(task)['state'],'waiting_event')
            self.assertEqual(len(states),2)
            original=console.runtime.latest_snapshot(task)
            with self.ledger.db() as db:db.execute("UPDATE event_waits SET deadline=? WHERE task_id=?",(time.time()-1,task))
            self.assertTrue(console.dispatch_once(wait=True))
        final=console.runtime.latest_snapshot(task)
        self.assertEqual(original['run_id'],final['run_id'])
        self.assertAlmostEqual(original['expires_at'],final['expires_at'],delta=.2)
        self.assertEqual(states[-1]['trigger_event']['type'],'task.wake')
        with console.control.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],0)

    def test_ignore_has_no_reply_plan_or_screenshot(self):
        def callback(messages,AI):return AI(content='',tool_calls=[{'id':'ignore-1','name':'route_event','args':{'action':'ignore','reason':'用户要求不要回复'}}])
        console=self.console();task=console.submit('这条不用回复')
        with patch('acma.deep_agent.provider_model',return_value=self.model(callback)):console.dispatch_once(wait=True)
        self.assertEqual(self.ledger.task(task)['state'],'ignored')
        self.assertEqual(len(self.ledger.task_messages(task)),1)
        self.assertFalse(self.ledger.task(task)['milestones'])

    def test_model_can_route_explicit_amendment_without_starting_or_resuming_target(self):
        console=self.console();target=console.submit('原观察目标')
        event=console.runtime.claim_task(target,'test-owner');run=console.runtime.begin(target,event['id'],300)
        console.runtime.finish(target,run,'budget_exhausted');console.runtime.acknowledge(event['id'])
        route=console.runtime.route(target)
        def callback(messages,AI):return AI(content='',tool_calls=[{'id':'amend-1','name':'route_event','args':{'action':'amend_task','target_task_id':target,'target_version':route['version'],'reason':'明确补充原目标','reply_text':'补充已保存，等待你继续原任务。'}}])
        source=console.submit('给原目标补充一条')
        with patch('acma.deep_agent.provider_model',return_value=self.model(callback)):console.dispatch_once(wait=True)
        self.assertEqual(self.ledger.task(source)['state'],'answered')
        self.assertEqual(console.runtime.route(target)['state'],'waiting_continue')
        self.assertEqual(len(console.runtime.supplements(target)),1)
        self.assertEqual(len([m for m in self.ledger.messages() if m['role']=='user']),2)
