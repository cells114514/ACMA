"""Command v2/Shell protocol contracts; no guest process or SSH is started."""
import json
import time
import unittest
from unittest.mock import patch,Mock
import test_console as support
from test_model_session import AutoStore
from test_p3 import plan
from acma.control import Store,Worker,VM_ID,validate
from acma.deep_agent import ToolBridge,BudgetDispatcher
from acma.console_service import Console
from acma.model_session import RequestSettings
from acma.guest_commands import GuestCommands,validate_parameters,shells


class Backend:
    def __init__(self):self.calls=[];self.jobs={};self.version=2
    def request(self,op,tool=None,arguments=None):
        return {'response_file':'fixture.json',**self._request(op,tool,arguments)}
    def _request(self,op,tool=None,arguments=None):
        self.calls.append((op,arguments));args=arguments or {}
        if op=='command_capabilities':return {'command_api_version':self.version}
        if op=='command_start':
            self.jobs[args['job_id']]={'persistent':args.get('persistent',False),'stopped':False}
            return {'command':{'state':'starting'},'computer':'guest','user_sid':'S-1'}
        job=self.jobs[args['job_id']]
        if op=='command_cancel':job['stopped']=True;return {'command':{'state':'stop_requested'}}
        return {'command':{'state':'stopped' if job['stopped'] else 'running' if job['persistent'] else 'succeeded',
            'stdout':'{"exists":true,"value":"中文"}','stderr':'','exit_code':None if job['persistent'] and not job['stopped'] else 0,
            'computer':'guest','user_sid':'S-1','exit_confirmed':job['stopped'] or not job['persistent'],'tree_terminated':job['stopped'] or not job['persistent'],
            'stdout_next_offset':31,'stderr_next_offset':0,'process_started':True,'dispatched':True}}


class Immediate:
    def __init__(self,store,backend):self.store=store;self.backend=backend
    def submit(self,spec,task):
        action=self.store.submit(spec,task);claimed=self.store.claim();assert claimed[0]==action
        state,result=Worker(self.store,self.backend).execute(action,claimed[1]);self.store.finish(action,state,result)
        return action
    def wait(self,action,deadline):return self.store.get(action)


class GuestCommandTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def bridge(self,control=None):
        control=control or AutoStore(self.path/'control');control.set_mode('running')
        console=Console(self.ledger,control);task=console.submit('命令测试')
        event=console.runtime.claim_task(task,'test');run=console.runtime.begin(task,event['id'],300)
        b=ToolBridge(control,self.ledger,task,'命令测试',RequestSettings());b.attach_runtime(console.runtime,event,run)
        backend=Backend();b.engine.dispatcher=BudgetDispatcher(b,Immediate(control,backend));b.engine.plan_state.save()
        p=plan();p['completion']=[];self.assertTrue(b.call('plan-'+task,'create_plan',p)['accepted'])
        return b,backend

    def call(self,b,name,args,serial='1'):
        return b.call(name+serial,name,args,action_context={'step_id':'observe','step_updates':[],'readback':[]})

    @staticmethod
    def mark_unknown(b,action_id):
        """模拟"派发中主机重启"：动作被登记为 unknown。

        不能用 finish(succeeded→unknown) 来造这个夹具：真实终态不允许被降级改写，
        那样构造出来的是"迟到结果覆盖了已确认结果"，不是"结果未知"。
        """
        with b.control.db() as db:
            db.execute("UPDATE actions SET state='unknown',result=? WHERE id=?",
                       (json.dumps({'error':'host restart'}),action_id))
        b.control.set_mode('unknown')

    def test_generic_schema_and_parameters_accept_script_but_not_host_cwd(self):
        validate_parameters({'command':'$x=1\n$x','cwd':r'C:\Users\guestuser','env':{'HELLO':'中文'}})
        for args in [{'command':'x','cwd':'relative'},{'command':'x','cwd':r'\\server\share'}, {'command':'x','env':{'A;exit':'x'}},{'command':'x','env':{'A':1}},{'command':'x','env':{'A':'1','a':'2'}},{'command':'x','timeout_seconds':True},{'command':'x','wait_seconds':float('nan')},{'command':'x','output_limit_bytes':True}]:
            with self.assertRaises(ValueError):validate_parameters(args)
        validate_parameters({'command':'x','timeout_seconds':None},True)
        with self.assertRaises(ValueError):validate_parameters({'command':'x','timeout_seconds':None})

    def test_old_recipe_schema_preserved_and_new_tools_discoverable(self):
        from acma.tool_library import ToolLibrary
        from acma.p2_deepseek_model import validate_json
        lib=ToolLibrary()
        validate_json({'operation':'read_text','file':'a.txt'},lib.definitions['run_command']['parameters'])
        validate_json({'command':'Get-Date','env':{'X':'Y'}},lib.definitions['run_command']['parameters'])
        validate_json({'command':'loop','timeout_seconds':None},lib.definitions['shell_start']['parameters'])
        for name in ['shell_start','shell_status','shell_stop']:self.assertIn(name,[t['name'] for t in lib.catalog()])

    def test_run_command_returns_actual_json_and_origin_without_gui(self):
        b,backend=self.bridge();r=self.call(b,'run_command',{'command':'query','cwd':r'C:\Windows','env':{'X':'Y'},'wait_seconds':3})
        self.assertEqual(r.get('state'),'succeeded',r);self.assertEqual(r['result_json']['value'],'中文')
        self.assertEqual(r['origin']['task_id'],b.task_id);self.assertEqual(r['origin']['run_id'],b.run_id)
        self.assertEqual(r['target']['cwd'],r'C:\Windows');self.assertTrue(b.command_mode)
        sent=next(a for op,a in backend.calls if op=='command_start');self.assertEqual(sent['env'],{'X':'Y'})
        self.assertFalse(any(op=='cua' for op,_ in backend.calls))

    def test_no_command_dispatch_if_guest_protocol_not_upgraded(self):
        b,backend=self.bridge();backend.version=1
        r=self.call(b,'run_command',{'command':'must not execute'})
        self.assertEqual(r['state'],'refused');self.assertFalse(r['dispatch']['dispatched'])
        self.assertFalse(any(op=='command_start' for op,_ in backend.calls))

    def test_protocol_probe_failure_is_known_not_dispatched(self):
        b,backend=self.bridge()
        backend.request=Mock(side_effect=RuntimeError('old transport'))
        r=self.call(b,'run_command',{'command':'must not execute'})
        self.assertEqual(r['state'],'refused');self.assertFalse(r['dispatch']['dispatched'])

    def test_guest_preflight_refusal_does_not_become_unknown_execution(self):
        b,backend=self.bridge();original=backend.request
        def request(op,*args,**kwargs):
            if op=='command_start':return {'outcome':'rejected_before_dispatch','dispatched':False,'error':'invalid cwd'}
            return original(op,*args,**kwargs)
        backend.request=request
        result=self.call(b,'run_command',{'command':'query'})
        self.assertEqual(result['state'],'refused');self.assertFalse(result['dispatch']['dispatched'])

    def test_async_normal_status_and_cancel_keep_original_id(self):
        b,_=self.bridge()
        class Queue:
            store=b.control
            def submit(self,spec,task):return self.store.submit(spec,task)
        b.engine.dispatcher=BudgetDispatcher(b,Queue())
        first=self.call(b,'run_command',{'command':'wait','wait_seconds':0})
        self.assertEqual(first.get('state'),'queued',first);self.assertFalse(first['dispatch']['started'])
        again=self.call(b,'run_command',{'command':'wait','wait_seconds':0},'2');self.assertIn('error',again)
        r=self.call(b,'command_status',{'action_id':first['action_id']});self.assertEqual(r['action_id'],first['action_id'])
        cancelled=self.call(b,'command_cancel',{'action_id':first['action_id']});self.assertEqual(cancelled['state'],'cancelled')
        self.assertEqual(b.control.get(first['action_id'])['state'],'cancelled')

    def test_completed_command_can_be_independently_reread(self):
        b,backend=self.bridge();first=self.call(b,'run_command',{'command':'read file'})
        second=self.call(b,'run_command',{'command':'read file'},'2')
        self.assertNotEqual(first['action_id'],second['action_id']);self.assertEqual(second['state'],'succeeded')

    def test_long_shell_survives_task_cleanup_and_status_stop_are_separate(self):
        b,backend=self.bridge();started=self.call(b,'shell_start',{'command':'long loop','env':{'X':'Y'}})
        sid=started['shell_id'];self.assertEqual(started['verification']['status'],'waiting')
        self.assertEqual(next(a for op,a in backend.calls if op=='command_start')['timeout_ms'],0)
        state=self.call(b,'shell_status',{'shell_id':sid});self.assertEqual(state['shell_state'],'running')
        stop=self.call(b,'shell_stop',{'shell_id':sid});self.assertEqual(stop['shell_state'],'stop_requested');self.assertEqual(stop['verification']['status'],'waiting')
        ended=self.call(b,'shell_status',{'shell_id':sid},'2');self.assertEqual(ended['shell_state'],'stopped');self.assertTrue(ended['exit_confirmed'])
        b.engine.cleanup_execution()
        self.assertFalse(b.control.command_cancel_requested(sid));self.assertEqual(shells(b.control)[0]['last_observed_state'],'stopped')

    def test_unknown_shell_start_can_be_read_but_not_restarted(self):
        b,backend=self.bridge();start=self.call(b,'shell_start',{'command':'loop'});sid=start['shell_id']
        b.control.finish(sid,'unknown',{'error':'lost start response'})
        state=self.call(b,'shell_status',{'shell_id':sid});self.assertEqual(state['shell_state'],'running')
        again=self.call(b,'shell_start',{'command':'loop'},'2');self.assertIn('error',again)
        self.assertEqual(sum(op=='command_start' for op,_ in backend.calls),1)

    def test_shell_registration_immutable_when_queried_from_another_task(self):
        b,backend=self.bridge();sid=self.call(b,'shell_start',{'command':'loop'})['shell_id']
        original=b.control.get(sid)['identity']
        other,_=self.bridge(b.control);other.engine.dispatcher=BudgetDispatcher(other,Immediate(b.control,backend))
        state=self.call(other,'shell_status',{'shell_id':sid})
        self.assertEqual(state['origin_task_id'],b.task_id);self.assertEqual(b.control.get(sid)['identity'],original)
        self.assertEqual(b.control.get(state['query_action_id'])['task_id'],other.task_id)

    def test_shell_id_never_accepts_plain_command_or_unregistered_handle(self):
        b,_=self.bridge();ordinary=self.call(b,'run_command',{'command':'query'})
        for sid in ['../bad',ordinary['action_id']]:
            r=self.call(b,'shell_status',{'shell_id':sid},sid);self.assertIn('error',r)

    def test_command_completion_review_has_no_screenshot(self):
        b,backend=self.bridge();r=self.call(b,'run_command',{'command':'read independent evidence'})
        b.call('step','update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[r['event_id']],'reason':'实际命令输出已核对'})
        first=b.call('review','finish',{});review=first['completion_review']
        self.assertEqual(review['source'],'guest_command_evidence');self.assertEqual(b.phase(),'verify')
        result=b.call('finish','finish',{'review_id':review['review_id'],'verdict':'passed','reason':'已独立核对输出','evidence_ids':review['evidence_ids']})
        self.assertTrue(result['verified']);self.assertFalse(any(op=='cua' for op,_ in backend.calls))

    def test_active_normal_command_cannot_be_declared_finished(self):
        b,_=self.bridge()
        class Queue:
            store=b.control
            def submit(self,spec,task):return self.store.submit(spec,task)
        b.engine.dispatcher=BudgetDispatcher(b,Queue())
        self.call(b,'run_command',{'command':'wait','wait_seconds':0})
        result=b.call('finish','finish',{});self.assertIn('error',result)

    def test_mixed_desktop_task_does_not_bypass_visual_review_with_last_command(self):
        b,_=self.bridge();self.call(b,'run_command',{'command':'query'})
        b.desktop_used=True
        with patch.object(b,'finish_commands') as command_review,patch.object(b.engine,'finish_request',return_value=True):
            self.assertTrue(b.call('finish','finish',{})['verified']);command_review.assert_not_called()

    def test_command_timeout_clamps_after_queue_and_protocol_probe(self):
        store=AutoStore(self.path/'raw');store.set_mode('running');backend=Backend()
        action=store.submit({'vm_id':VM_ID,'kind':'command','script':'x','command_v2':True,'background':False,'timeout_ms':30000},'task')
        store.claim();store.set_task_deadline('task',time.time()+1)
        state,_=Worker(store,backend).execute(action,store.get(action)['spec'])
        sent=next(a for op,a in backend.calls if op=='command_start');self.assertLessEqual(sent['timeout_ms'],1000);self.assertEqual(state,'succeeded')

    def test_shell_start_receipt_and_stop_ack_cannot_complete_plan_steps(self):
        b,_=self.bridge();start=self.call(b,'shell_start',{'command':'loop'})
        result=b.call('bad-step','update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[start['event_id']],'reason':'仅启动请求'})
        self.assertIn('error',result)

    def test_controller_rejects_bad_command_modes_and_output_cursors(self):
        base={'vm_id':VM_ID,'kind':'command','script':'x','command_v2':True}
        for extra in [{'timeout_ms':'x'},{'timeout_ms':True},{'cwd':123},{'background':'true'},{'timeout_ms':0}]:
            with self.assertRaises(ValueError):validate({**base,**extra})
        with self.assertRaises(ValueError):validate({'vm_id':VM_ID,'kind':'observe','tool':'shell_status','arguments':{'shell_id':'a'*32,'stdout_offset':-1}})

    def test_unknown_normal_command_reconciles_live_receipt_without_resending(self):
        b,backend=self.bridge();first=self.call(b,'run_command',{'command':'read data'});action=first['action_id']
        self.mark_unknown(b,action)
        recovered=self.call(b,'command_status',{'action_id':action})
        self.assertEqual(recovered['state'],'succeeded');self.assertEqual(b.control.get(action)['state'],'succeeded')
        self.assertEqual(sum(op=='command_start' for op,_ in backend.calls),1)

    def test_unknown_running_command_can_be_stopped_after_live_probe(self):
        b,backend=self.bridge();first=self.call(b,'run_command',{'command':'wait'});action=first['action_id']
        backend.jobs[action]['persistent']=True # simulate a still-running bounded command
        self.mark_unknown(b,action)
        self.assertEqual(self.call(b,'command_status',{'action_id':action})['state'],'running')
        self.assertEqual(self.call(b,'command_cancel',{'action_id':action})['state'],'cancel_requested')
        ended=self.call(b,'command_status',{'action_id':action},'2')
        self.assertEqual(ended['state'],'stopped');self.assertTrue(ended['termination']['exit_confirmed'])

    def test_unknown_stop_survives_host_handshake_without_desktop_reads(self):
        store=Store(self.path/'host-stop');store.set_mode('running');backend=Backend()
        spec={'vm_id':VM_ID,'kind':'command','script':'wait','command_v2':True,'background':False,'timeout_ms':1000}
        original=store.submit(spec,'task');store.claim();backend.jobs[original]={'persistent':True,'stopped':False}
        store.finish(original,'unknown',{'last_shell_state':'running'})
        store.set_mode('unknown')
        action=store.submit({'vm_id':VM_ID,'kind':'shell_control','tool':'shell_stop','arguments':{'shell_id':original,'resource_kind':'command'}},'query-task')
        worker=Worker(store,backend,host_control=True)
        self.assertTrue(worker.tick());self.assertEqual(store.get(action)['state'],'succeeded')
        self.assertEqual(backend.calls[0][0],'command_cancel')

    def test_background_start_rechecks_task_deadline_after_protocol_probe(self):
        store=AutoStore(self.path/'raw');store.set_mode('running');backend=Backend()
        action=store.submit({'vm_id':VM_ID,'kind':'command','script':'loop','command_v2':True,'background':True,'timeout_ms':0},'task');store.claim()
        original=backend.request
        def probe(op,*args,**kwargs):
            if op=='command_capabilities':store.set_task_deadline('task',time.time()-1)
            return original(op,*args,**kwargs)
        backend.request=probe
        state,result=Worker(store,backend).execute(action,store.get(action)['spec'])
        self.assertEqual(state,'refused');self.assertFalse(result['dispatched'])
        self.assertFalse(any(op=='command_start' for op,_ in backend.calls))
