"""Migration checks. Fake model/backend tests are not VM acceptance."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.conversation import ConversationStore
from acma.control import Store
from acma.model_session import RequestSettings
from acma.deep_agent import ToolBridge


def bind_bridge(console,bridge):
    console.runtime.ensure_task(bridge.task_id)
    event=console.runtime.claim_task(bridge.task_id,'test-owner')
    run=console.runtime.begin(bridge.task_id,event['id'],bridge.budget_seconds)
    bridge.attach_runtime(console.runtime,event,run)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)
        self.ledger=ConversationStore(self.path/'conversation')
        # Never let a test ledger fall back to the machine config: that path
        # points at the live index, and a different conversation generation would
        # purge it. Tests that need retrieval inject their own Knowledge/models.
        from acma.knowledge import Knowledge
        self.ledger._knowledge=Knowledge(self.ledger,{'enabled':False,'database':str(self.path/'knowledge-test.sqlite3')})

    def test_test_ledger_never_uses_the_machine_knowledge_database(self):
        knowledge=self.ledger.knowledge()
        self.assertFalse(knowledge.enabled)
        self.assertTrue(Path(knowledge.config['database']).resolve().is_relative_to(self.path.resolve()))

    def test_fixed_conversation_separate_tasks_and_restart(self):
        a=self.ledger.create_task('目标A')
        self.ledger.task_state(a,'verified',{'verified':True})
        b=self.ledger.create_task('目标B')
        again=ConversationStore(self.path/'conversation')
        self.assertEqual(again.conversation_id,self.ledger.conversation_id)
        self.assertNotEqual(a,b)
        self.assertEqual(len(again.snapshot()['messages']),2)
        self.assertEqual(again.history_search('目标A')[0]['state'],'verified')

    def test_replay_finished_returns_result_unfinished_refuses(self):
        task=self.ledger.create_task('任务')
        self.assertIsNone(self.ledger.tool_begin('x',task,'click'))
        with self.assertRaisesRegex(RuntimeError,'unresolved'):self.ledger.tool_begin('x',task,'click')
        self.ledger.tool_finish('x',{'action_id':'real-action','verification':{'status':'confirmed'}})
        self.assertEqual(self.ledger.tool_begin('x',task,'click')['action_id'],'real-action')
        with self.assertRaises(ValueError):self.ledger.tool_begin('x','other','click')

    def test_projection_and_stream_keep_original_task(self):
        task=self.ledger.create_task('任务')
        self.ledger.event(task,{'kind':'plan_updated','value':{'revision':1,'steps':[{'id':'s1','title':'观察','status':'pending'}]}})
        self.ledger.event(task,{'kind':'session_finished','result':{'state':'error','error':'stop'}})
        snap=self.ledger.snapshot()
        self.assertEqual(snap['tasks'][0]['milestones'][0]['id'],'s1')
        self.assertEqual(snap['tasks'][0]['state'],'error')
        self.assertEqual(len(self.ledger.events(after=1)),1)
        self.assertEqual(self.ledger.events()[0]['task_id'],task)

    def test_artifact_rejects_unregistered_host_file(self):
        file=self.path/'private.png';file.write_bytes(b'not-an-image')
        with self.assertRaises(ValueError):self.ledger.add_artifact('t','s',file)

    def test_legacy_import_readonly_and_idempotent(self):
        directory=self.path/'legacy/chat-old';directory.mkdir(parents=True)
        events=[{'kind':'user_message','text':'旧任务','time':'2026-01-01'},
                {'kind':'session_finished','result':{'state':'verified','verified':True}}]
        (directory/'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events),encoding='utf-8')
        self.assertEqual(self.ledger.import_legacy(directory.parent),1)
        self.assertEqual(self.ledger.import_legacy(directory.parent),0)
        self.assertEqual(self.ledger.snapshot()['tasks'][0]['legacy_session'],'chat-old')

    def bridge(self):
        control=Store(self.path/'control');control.set_mode('running')
        task=self.ledger.create_task('只读任务')
        return ToolBridge(control,self.ledger,task,'只读任务',RequestSettings())

    def test_bridge_requires_plan_and_blocks_stopped_dispatch(self):
        bridge=self.bridge()
        result=bridge.call('c1','list_apps',{})
        self.assertFalse(result['dispatched'])
        self.assertIn('create_plan',result['error'])
        from test_p3 import plan
        bridge.call('plan-before-pause','create_plan',plan())
        bridge.control.set_mode('paused')
        self.assertIn('未运行',bridge.call('c2','describe_tool',{'name':'list_apps'})['error'])

    def test_bridge_cached_replay_does_not_dispatch(self):
        bridge=self.bridge()
        first=bridge.call('c1','history_search',{'query':''})
        with patch.object(bridge,'_call',side_effect=AssertionError('must not replay')):
            second=bridge.call('c1','history_search',{'query':''})
        self.assertTrue(second['replayed_result_only'])
        self.assertEqual(first['tasks'],second['tasks'])

    def test_replay_different_arguments_is_rejected(self):
        bridge=self.bridge()
        bridge.call('c1','history_search',{'query':'A'})
        with self.assertRaisesRegex(ValueError,'arguments mismatch'):
            bridge.call('c1','history_search',{'query':'B'})

    def test_error_after_dispatch_is_not_reported_unsent(self):
        bridge=self.bridge()
        def fail(*args):
            bridge.dispatch_count+=1
            raise ValueError('readback parsing failed after dispatch')
        with patch.object(bridge,'_call',side_effect=fail):result=bridge.call('x','click',{})
        self.assertTrue(result['dispatched'])
        self.assertEqual(result['verification']['status'],'unknown')

    def test_old_messages_and_task_details_are_readonly(self):
        task=self.ledger.create_task('older')
        first=self.ledger.messages()[0]
        self.ledger.message(task,'assistant','answer')
        last=self.ledger.messages()[-1]
        self.assertEqual(self.ledger.messages(last['id'])[0]['id'],first['id'])
        self.assertEqual(self.ledger.task(task)['goal'],'older')

    def test_actual_bridge_reuses_plan_and_links_read_evidence(self):
        from test_p3 import plan
        from test_model_session import FakeDispatcher
        bridge=self.bridge()
        bridge.engine.dispatcher=FakeDispatcher(bridge.control)
        self.assertTrue(bridge.call('plan','create_plan',plan())['accepted'])
        self.assertIn('request_planning',bridge.call('repeat','create_plan',plan())['error'])
        self.assertIn('新',bridge.call('replan','request_planning',{'reason':'无新证据'})['error'])
        observed=bridge.call('read','list_apps',{})
        self.assertEqual(observed['event_id'],1)
        self.assertEqual(bridge.engine.plan_state.data['feedback']['1']['tool'],'list_apps')
        result=bridge.call('step','update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'实际清单返回'})
        self.assertNotIn('error',result)
        self.assertEqual(self.ledger.task(bridge.task_id)['milestones'][0]['status'],'completed')
        # Missing screenshot stays explicit; the read is not repeated for a picture.
        self.assertTrue(any(e['kind']=='milestone_capture_unavailable' for e in self.ledger.events()))

    def test_replanning_inserts_nodes_without_recoloring_baseline(self):
        task=self.ledger.create_task('路线')
        def update(revision,ids):self.ledger.event(task,{'kind':'plan_updated','value':{'revision':revision,'steps':[{'id':i,'title':i,'status':'pending'} for i in ids]}})
        update(1,['a','b']);update(2,['a','x','y','b']);update(2,['a','x','y','b'])
        steps=sorted(self.ledger.task(task)['milestones'],key=lambda s:s['route_order'])
        self.assertEqual([s['id'] for s in steps],['a','x','y','b'])
        self.assertEqual([s['created_revision'] for s in steps],[1,2,2,1])

    def test_changed_route_definition_requires_a_new_node_id(self):
        from test_p3 import plan
        bridge=self.bridge();bridge.call('plan','create_plan',plan())
        bridge.engine.ledger=[{'event_id':1,'call':{'tool':'list_apps','arguments':{}},'result':{}}]
        bridge.call('request','request_planning',{'reason':'观察后更改路线'})
        revised=plan();revised['steps'][0]['title']='新路线步骤'
        self.assertIn('新步骤ID',bridge.call('invalid','create_plan',revised)['error'])
        revised['steps'][0]['id']='new_observe'
        self.assertTrue(bridge.call('valid','create_plan',revised)['accepted'])
        self.assertEqual(bridge.engine.plan_state.data['steps'][-1]['status'],'replaced')

    def test_rejected_replan_exits_when_model_returns_to_execution(self):
        from test_p3 import plan
        from test_model_session import FakeDispatcher
        from acma.console_service import Console
        bridge=self.bridge();bridge.engine.dispatcher=FakeDispatcher(bridge.control)
        bridge.call('plan','create_plan',plan())
        bridge.reasoning_policy={'execution':'low','verification':'max','reason':'test adaptive choices'}
        self.ledger.task_state(bridge.task_id,'running')
        console=Console(self.ledger,bridge.control);console.active=bridge
        bind_bridge(console,bridge)
        bridge.vm_review={'status':'awaiting_model'}
        console.submit('更正保存位置',supplement=True,target_task_id=bridge.task_id)
        bridge.consume_supplements()
        self.assertIsNone(bridge.vm_review)
        self.assertEqual(bridge.model_settings()['reasoning_effort'],'high')
        old=__import__('copy').deepcopy(bridge.engine.plan_state.data['steps'])
        invalid=plan();invalid['steps'][0]['title']='changed without a new ID'
        self.assertIn('新步骤ID',bridge.call('bad-plan','create_plan',invalid)['error'])
        self.assertEqual(bridge.engine.plan_state.data['steps'],old)
        # Retrying a genuine plan still uses high. Choosing actual work ends
        # planning; no model/API or guest input is needed to reproduce this.
        self.assertEqual(bridge.phase(),'plan')
        result=bridge.call('observe-after-rejection','list_apps',{})
        self.assertNotIn('error',result)
        self.assertEqual(bridge.phase(),'act')
        self.assertEqual(bridge.model_settings(),{'thinking':'enabled','reasoning_effort':'low'})
        bridge.engine.completion_review={'status':'awaiting_model'}
        self.assertEqual(bridge.phase(),'verify')
        self.assertEqual(bridge.model_settings()['reasoning_effort'],'max')
        self.assertEqual(bridge.dispatch_count,1)

    def test_verification_has_priority_over_pending_planning(self):
        from test_p3 import plan
        bridge=self.bridge();bridge.call('plan','create_plan',plan())
        bridge.planning=True;bridge.reasoning_policy['verification']='low'
        bridge.engine.completion_review={'status':'awaiting_model'}
        self.assertEqual(bridge.phase(),'verify')
        self.assertEqual(bridge.model_settings()['reasoning_effort'],'low')
        bridge.engine.completion_review=None
        bridge.vm_review={'status':'awaiting_model'}
        self.assertEqual(bridge.phase(),'verify')

    def test_stale_decision_does_not_consume_new_planning_request(self):
        from test_p3 import plan
        bridge=self.bridge();bridge.call('plan','create_plan',plan())
        bridge.planning=True;bridge.engine.user_requests.append('new request')
        bridge.decision_epoch=bridge.engine.control_epoch();bridge.decision_revision=1
        result=bridge.call('old-read','list_apps',{})
        self.assertIn('失效',result['error'])
        self.assertTrue(bridge.planning)
        self.assertEqual(bridge.dispatch_count,0)

    def test_usage_totals_deduplicate_provider_events_and_keep_unknown_cache_unknown(self):
        task=self.ledger.create_task('用量')
        def event(kind,run,inputs,outputs,cache=None):
            usage={'input_tokens':inputs,'output_tokens':outputs,'total_tokens':inputs+outputs}
            if cache is not None:usage['input_token_details']={'cache_read':cache}
            self.ledger.event(task,{'kind':kind,'run_id':run,'usage':usage})
        event('model_response','old',100,10,30);event('task_summary','old',10,2,0)
        event('model_usage','new',50,5,20);event('model_response','new',50,5,20)
        event('model_usage','new',10,2,0);event('task_summary','new',10,2,0)
        event('model_response','unknown',20,3)
        total=self.ledger.usage_totals()
        self.assertEqual(total['total_tokens'],212)
        self.assertEqual(total['model_calls'],5)
        self.assertEqual(total['cached_input_tokens'],50)
        self.assertEqual(total['cache_measured_input_tokens'],170)
        self.assertAlmostEqual(total['cache_hit_rate'],50/170)
        self.assertEqual(total,self.ledger.usage_totals())
        self.ledger.clear_history()
        self.assertEqual(self.ledger.usage_totals()['total_tokens'],0)
        self.assertIsNone(self.ledger.usage_totals()['cache_hit_rate'])

    def test_usage_separates_learning_from_main_and_weights_measured_inputs(self):
        task=self.ledger.create_task('分类计量')
        def emit(kind,run,inputs,cache=None,source=None):
            usage={'input_tokens':inputs,'output_tokens':2,'total_tokens':inputs+2}
            if cache is not None:usage['input_token_details']={'cache_read':cache}
            self.ledger.event(task,{'kind':kind,'run_id':run,'usage':usage,'source':source})
        emit('model_usage','main',100,90)
        emit('model_response','main',100,90) # duplicate UI projection
        emit('task_summary','legacy-summary',50,30)
        emit('model_usage','same-run',200,10,'experience_candidate')
        emit('model_usage','same-run',50,40) # main usage must not be swallowed
        emit('model_response','learning-legacy',100,5)
        emit('model_usage','learning-unknown',25)
        total=self.ledger.usage_totals();main=total['main_task'];learning=total['skill_learning']
        self.assertEqual(main['model_calls'],3)
        self.assertEqual(learning['model_calls'],3)
        self.assertEqual(learning['cache_measured_calls'],2)
        self.assertEqual(main['input_tokens'],200)
        self.assertEqual(learning['input_tokens'],325)
        self.assertAlmostEqual(main['cache_hit_rate'],160/200)
        self.assertAlmostEqual(learning['cache_hit_rate'],15/300)
        for key in ('input_tokens','output_tokens','total_tokens','model_calls','cached_input_tokens'):
            self.assertEqual(total[key],main[key]+learning[key])
        self.ledger.clear_history()
        for key in ('main_task','skill_learning'):
            self.assertIsNone(self.ledger.usage_totals()[key]['cache_hit_rate'])

    def test_neighbors_follow_task_conversation_time_without_executing(self):
        ids=[self.ledger.create_task(str(i)) for i in range(3)]
        with self.ledger.db() as db:
            for index,identifier in enumerate(ids):db.execute('UPDATE tasks SET created=? WHERE id=?',(f'2026-01-0{index+1}',identifier))
        self.assertIsNone(self.ledger.neighbors(ids[0])['previous'])
        self.assertEqual(self.ledger.neighbors(ids[1])['previous']['id'],ids[0])
        self.assertEqual(self.ledger.neighbors(ids[1])['next']['id'],ids[2])
        self.assertIsNone(self.ledger.neighbors(ids[2])['next'])
        with self.ledger.db() as db:db.execute("UPDATE tasks SET created='same'")
        ordered=sorted(ids)
        self.assertEqual(self.ledger.neighbors(ordered[1])['previous']['id'],ordered[0])
        self.assertEqual(self.ledger.neighbors(ordered[1])['next']['id'],ordered[2])

    def test_countdown_blocks_admission_and_retires_undispatched_queue(self):
        import time
        from acma.control import VM_ID
        bridge=self.bridge()
        spec={'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{}}
        identifier=bridge.control.submit(spec,bridge.task_id)
        bridge.runtime_started=True # This scenario has already entered computer execution.
        bridge.control.set_task_deadline(bridge.task_id,time.time()-1)
        with self.assertRaisesRegex(ValueError,'countdown'):bridge.control.submit(spec,bridge.task_id)
        self.assertIsNone(bridge.control.claim())
        self.assertEqual(bridge.control.get(identifier)['state'],'cancelled')
        bridge.expires=time.monotonic()-1
        from acma.deep_agent import BudgetExpired
        with self.assertRaises(BudgetExpired):bridge.check_budget()
        # 2C-B1c：预算耗尽只结束本目标这一轮，不再暂停全局控制器。
        self.assertIn(bridge.control.mode(),{'running','resume_requested'})
        bridge.renew()
        self.assertGreater(bridge.remaining(),299)
        self.assertTrue(bridge.needs_observation)


try:
    import deepagents
    HAS_SDK=True
except ImportError: HAS_SDK=False


@unittest.skipUnless(HAS_SDK,'isolated console SDK required')
class NativeRuntimeTests(unittest.TestCase):
    setUp=LedgerTests.setUp
    bridge=LedgerTests.bridge

    def test_positive_capture_registration_and_typed_finish_complete_once(self):
        import base64
        from test_p3 import plan
        from test_model_session import FakeDispatcher
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage,HumanMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        from langgraph.checkpoint.sqlite import SqliteSaver
        from acma.deep_agent import build_graph
        bridge=self.bridge();capture=self.path/'runtime/p1-control/capture.png';capture.parent.mkdir(parents=True)
        capture.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aWQAAAABJRU5ErkJggg=='))
        class Captures(FakeDispatcher):
            screenshots=0
            def submit(self,spec,task):
                if spec.get('tool')!='get_desktop_state':return super().submit(spec,task)
                self.screenshots+=1
                identifier=self.store.submit(spec,task);self.store.finish(identifier,'succeeded',{'image_path':str(capture)})
                return identifier
        dispatcher=Captures(bridge.control);bridge.engine.dispatcher=dispatcher
        with patch('acma.conversation.ROOT',self.path),patch('acma.control.ROOT',self.path):
            bridge.call('plan','create_plan',plan());bridge.call('read','list_apps',{})
            bridge.call('step','update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'清单已读取'})
            self.assertEqual(len(self.ledger.task(bridge.task_id)['artifacts']),1)
            first=bridge.call('prepare','finish',{})
            self.assertEqual(first['verification']['status'],'awaiting_model_review')
            count=dispatcher.screenshots
            again=bridge.call('prepare-again','finish',{})
            self.assertEqual(again['completion_review']['review_id'],first['completion_review']['review_id'])
            self.assertEqual(dispatcher.screenshots,count)
            review=first['completion_review']
            class VerdictModel(BaseChatModel):
                @property
                def _llm_type(self):return 'typed-finish-fixture'
                def bind_tools(self,tools,**kwargs):
                    schema=next(t.tool_call_schema.model_json_schema() for t in tools if t.name=='finish')
                    self.assert_enum(schema)
                    return self
                @staticmethod
                def assert_enum(schema):
                    if 'insufficient_evidence' not in json.dumps(schema):raise AssertionError('Verdict enum not exposed')
                def _generate(self,messages,stop=None,run_manager=None,**kwargs):
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(content='',tool_calls=[{'id':'verdict','name':'finish','args':{'review':{'review_id':review['review_id'],'verdict':'passed','reason':'已读截图及真实清单证据','evidence_ids':review['evidence_ids']}}}]))])
            with SqliteSaver.from_conn_string(str(self.path/'finish.db')) as checkpoint:
                graph=build_graph(bridge,VerdictModel(),checkpoint)
                graph.invoke({'messages':[HumanMessage(content='在原对话核验')]},{'configurable':{'thread_id':'finish-test'}})
            self.assertTrue(bridge.finished)
            self.assertTrue(all(a['step_id']=='observe' for a in self.ledger.task(bridge.task_id)['artifacts']))

    def test_capture_recovery_and_nonfatal_index_failure(self):
        from acma.control import VM_ID
        bridge=self.bridge();image=self.path/'runtime/p1-control/old.png';image.parent.mkdir(parents=True);image.write_bytes(b'fixture')
        action=bridge.control.submit({'vm_id':VM_ID,'kind':'observe','tool':'get_desktop_state','arguments':{}},bridge.task_id)
        bridge.control.finish(action,'succeeded',{'image_path':str(image)})
        self.ledger.event(bridge.task_id,{'kind':'milestone_capture_unavailable','step_id':'s1'})
        with patch('acma.conversation.ROOT',self.path):
            self.assertEqual(self.ledger.recover_captures(bridge.control),1)
            self.assertEqual(self.ledger.recover_captures(bridge.control),0)
        self.assertEqual(self.ledger.task(bridge.task_id)['artifacts'][0]['step_id'],'s1')
        with patch.object(self.ledger,'add_artifact',side_effect=OSError('index failed')):
            self.assertIsNone(bridge.register_capture(str(image),'diagnostic'))

    def test_supplements_work_while_running_or_waiting_without_starting_task(self):
        from acma.console_service import Console
        bridge=self.bridge();console=Console(self.ledger,bridge.control);console.active=bridge
        bind_bridge(console,bridge)
        self.ledger.task_state(bridge.task_id,'running')
        self.assertEqual(console.submit('补充甲',True,target_task_id=bridge.task_id),bridge.task_id)
        self.assertNotIn('补充甲',bridge.engine.user_requests)
        bridge.consume_supplements()
        self.assertIn('补充甲',bridge.engine.user_requests)
        console.active=None
        console.runtime.finish(bridge.task_id,bridge.run_id,'budget_exhausted',bridge.snapshot())
        self.ledger.task_state(bridge.task_id,'budget_exhausted')
        console.submit('补充乙',True,target_task_id=bridge.task_id)
        self.assertNotIn('补充乙',bridge.engine.user_requests)
        self.assertEqual(len(console.runtime.supplements(bridge.task_id)),1)
        with bridge.control.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],0)
        restarted=Console(self.ledger,bridge.control)
        before=len(self.ledger.snapshot()['tasks'])
        route=restarted.runtime.route(bridge.task_id)
        self.assertEqual(restarted.continue_task(bridge.task_id,route['version'],'resume-after-restart')['task_id'],bridge.task_id)
        self.assertEqual(len(self.ledger.snapshot()['tasks']),before)
    def test_native_tool_loop_fixed_thread_checkpoint(self):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage,HumanMessage,ToolMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        from langgraph.checkpoint.sqlite import SqliteSaver
        from acma.deep_agent import build_graph
        class FakeModel(BaseChatModel):
            seen_tools: list = []
            @property
            def _llm_type(self):return 'offline-test'
            def bind_tools(self,tools,**kwargs):
                self.seen_tools[:]=[t.name if hasattr(t,'name') else t['name'] for t in tools]
                return self
            def _generate(self,messages,stop=None,run_manager=None,**kwargs):
                prior=messages[-2] if len(messages)>1 else None
                if isinstance(prior,ToolMessage):reply=AIMessage(content='只读历史结果已返回')
                else:reply=AIMessage(content='查询任务账本',tool_calls=[{'id':'call-x','name':'history_search','args':{'query':'目标A'}}])
                return ChatResult(generations=[ChatGeneration(message=reply)])
        model=FakeModel()
        bridge=self.bridge()
        bridge.engine.request_count=45 # Only wall-clock countdown limits this runtime.
        with SqliteSaver.from_conn_string(str(self.path/'checkpoints.db')) as checkpoint:
            graph=build_graph(bridge,model,checkpoint)
            config={'configurable':{'thread_id':self.ledger.conversation_id},'max_concurrency':1}
            out=graph.invoke({'messages':[HumanMessage(content='查询目标A')]},config)
            self.assertTrue(any(isinstance(m,ToolMessage) for m in out['messages']))
            for forbidden in ['task','write_file','ls','execute_shell','write_todos']:
                self.assertNotIn(forbidden,model.seen_tools)
            self.assertIn('create_plan',model.seen_tools)
            self.assertIn('call_guest_tool',model.seen_tools)
            self.assertNotIn('execute',model.seen_tools)
            self.assertFalse(graph.get_state(config).next)
            self.assertGreater(len(graph.get_state(config).values['messages']),1)
            self.assertGreater(bridge.engine.request_count,45)
            count=len(graph.get_state(config).values['messages'])
            second=ToolBridge(bridge.control,self.ledger,self.ledger.create_task('目标B'),'目标B',RequestSettings())
            graph2=build_graph(second,model,checkpoint)
            graph2.invoke({'messages':[HumanMessage(content='当前新任务目标B')]},config)
            self.assertGreater(len(graph2.get_state(config).values['messages']),count)
            # Terminal checkpoint repair appends metadata, never executes the pending tool.
            from acma.deep_agent import archive_checkpoint
            graph2.update_state(config,{'messages':[AIMessage(content='',tool_calls=[{'id':'never-dispatch','name':'call_guest_tool','args':{'name':'click','arguments':{}}}])]},as_node='model')
            self.assertTrue(graph2.get_state(config).next)
            archive_checkpoint(graph2,config,'中断已归档，不重放')
            self.assertFalse(graph2.get_state(config).next)
            with self.ledger.db() as db:
                self.assertFalse(db.execute("SELECT 1 FROM tool_requests WHERE call_id LIKE '%never-dispatch%'").fetchone())

    def test_local_api_readonly_mutation_requires_cookie(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console,create_app
        console=Console(self.ledger,Store(self.path/'control'))
        with TestClient(create_app(console,start_worker=False)) as client:
            self.assertEqual(client.get('/api/state').status_code,200)
            self.assertEqual(client.post('/api/control/pause').status_code,403)
            self.assertEqual(client.get('/api/artifacts/missing').status_code,404)
            self.assertEqual(client.get('/api/state',headers={'host':'evil.example'}).status_code,403)

    def test_workbench_handoff_requires_a_run_from_the_matching_wake(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console,create_app
        console=Console(self.ledger,Store(self.path/'control'))
        source=console.submit('核对清单')
        target=console.submit('核验网页')
        generation=self.ledger.conversation_id
        with self.ledger.db() as db:
            console.runtime._insert(db,'handoff-wake',generation,'task.wake',target,'switch',
                                    'resume:'+target+':test-switch',{})
            db.execute("""INSERT INTO orchestration_switches
                          (switch_id,source_goal_id,target_goal_id,phase,settled,settlement,created_at,updated_at)
                          VALUES (?,?,?,'switch_committed',1,?,'2026-01-01','2026-01-01')""",
                       ('test-switch',source,target,json.dumps({'wake':{'event':'handoff-wake'}})))
        with TestClient(create_app(console,start_worker=False)) as client:
            def handoff():
                response=client.get('/api/state')
                self.assertEqual(response.status_code,200)
                return response.json()['scheduling']['latest_handoff']
            pending=handoff()
            self.assertEqual((pending['source_goal_id'],pending['target_goal_id'],pending['wake_state']),
                             (source,target,'received'))
            self.assertIsNone(pending['target_run_id'])
            # A regular task run for B does not prove that B handled this switch.
            unrelated=console.runtime.route(target)['event_id']
            def insert_run(identifier,event):
                with self.ledger.db() as db:
                    db.execute("INSERT INTO task_runs(id,task_id,event_id,state,started,budget_seconds) VALUES(?,?,?,'running','2026-01-01',60)",
                               (identifier,target,event))
            insert_run('unrelated',unrelated)
            self.assertIsNone(handoff()['target_run_id'])
            insert_run('handoff-run','handoff-wake')
            self.assertEqual(handoff()['target_run_id'],'handoff-run')

    def test_workbench_pause_rejects_a_previous_run_of_the_same_task(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console,create_app
        bridge=self.bridge()
        console=Console(self.ledger,bridge.control)
        bind_bridge(console,bridge)
        console.active=bridge
        client=TestClient(create_app(console,start_worker=False,token='test-token'),
                          cookies={'acma_console':'test-token'})
        state=client.get('/api/state').json()
        self.assertEqual(state['active_run'],bridge.run_id)
        stale=client.post('/api/control/pause',json={'target_task_id':bridge.task_id,'run_id':'old-run'})
        self.assertEqual(stale.status_code,409)
        self.assertEqual(bridge.control.mode(),'running')
        current=client.post('/api/control/pause',json={'target_task_id':bridge.task_id,'run_id':bridge.run_id})
        self.assertEqual(current.status_code,200,current.text)
        self.assertEqual(bridge.control.mode(),'pause_requested')

    def test_workbench_can_pause_and_resume_an_idle_controller(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console, create_app
        console = Console(self.ledger, self.bridge().control)
        self.addCleanup(console.close)
        console.worker_ready = True
        client = TestClient(create_app(console, start_worker=False, token='test-token'),
                            cookies={'acma_console':'test-token'})
        pause = client.post('/api/control/pause', json={})
        self.assertEqual(pause.json()['controller'], 'pause_requested')
        console.control.set_mode('paused')
        resume = client.post('/api/control/resume_controller', json={})
        self.assertEqual(resume.json()['controller'], 'resume_requested')
        self.assertEqual(client.post('/api/control/resume_controller', json={}).status_code, 409)

    def test_message_retry_is_idempotent_and_stop_invalidates_queued_generation(self):
        from acma.console_service import Console
        console=Console(self.ledger,Store(self.path/'control'));console.worker_ready=True
        a=console.submit('排队目标',client_id='browser-request')
        b=console.submit('排队目标',client_id='browser-request')
        self.assertEqual(a,b)
        self.assertEqual(console.runtime.status()['pending_events'],1)
        with self.assertRaises(ValueError):console.submit('不同目标',client_id='browser-request')
        console.command('stop')
        self.assertFalse(console.dispatch_once())
        self.assertEqual(self.ledger.task(a)['state'],'cancelled')

    def test_provider_retains_private_protocol_field_without_ui_logging(self):
        from acma.deepseek_native import ACMADeepSeek
        from langchain_core.messages import AIMessage,ToolMessage
        model=ACMADeepSeek(model='deepseek-flash',api_key='test-only')
        message=AIMessage(content='',additional_kwargs={'reasoning_content':'private-protocol-fixture'},
            tool_calls=[{'name':'history_search','args':{'query':''},'id':'c1'}])
        payload=model._get_request_payload([message,ToolMessage(content='{}',tool_call_id='c1')])
        self.assertEqual(payload['messages'][0]['reasoning_content'],'private-protocol-fixture')
        self.assertNotIn('private-protocol-fixture',message.text)

    def test_pause_during_inference_discards_old_tool_decision(self):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage,HumanMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        from langgraph.checkpoint.sqlite import SqliteSaver
        from acma.deep_agent import build_graph
        bridge=self.bridge()
        class InterruptedModel(BaseChatModel):
            calls:int=0
            @property
            def _llm_type(self):return 'pause-fixture'
            def bind_tools(self,tools,**kwargs):return self
            def _generate(self,messages,stop=None,run_manager=None,**kwargs):
                self.calls+=1
                if self.calls==1:
                    bridge.control.control('pause_requested');bridge.control.set_mode('running')
                    reply=AIMessage(content='过期动作',tool_calls=[{'id':'discard-me','name':'call_guest_tool','args':{'name':'click','arguments':{}}}])
                else:reply=AIMessage(content='已重新观察任务状态，尚未执行任何输入')
                return ChatResult(generations=[ChatGeneration(message=reply)])
        model=InterruptedModel()
        with SqliteSaver.from_conn_string(str(self.path/'pause.db')) as checkpoint:
            graph=build_graph(bridge,model,checkpoint)
            graph.invoke({'messages':[HumanMessage(content='测试推理中暂停')]},{'configurable':{'thread_id':self.ledger.conversation_id}})
        self.assertEqual(model.calls,2)
        self.assertTrue(bridge.needs_observation)
        with self.ledger.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM tool_requests').fetchone()[0],0)

    def test_sdk_guest_entry_is_visible_and_really_dispatches(self):
        from test_p3 import plan
        from test_model_session import FakeDispatcher
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage,HumanMessage,ToolMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        from langgraph.checkpoint.sqlite import SqliteSaver
        from acma.deep_agent import build_graph
        bridge=self.bridge();dispatcher=FakeDispatcher(bridge.control);bridge.engine.dispatcher=dispatcher
        bridge.call('plan','create_plan',plan())
        document=bridge.call('doc','describe_tool',{'name':'list_apps'})
        self.assertIn('call_guest_tool',document['instruction'])
        class GuestModel(BaseChatModel):
            @property
            def _llm_type(self):return 'guest-entry-fixture'
            def bind_tools(self,tools,**kwargs):
                names=[t.name for t in tools]
                if 'call_guest_tool' not in names:raise AssertionError('Guest executor was hidden')
                return self
            def _generate(self,messages,stop=None,run_manager=None,**kwargs):
                if isinstance(messages[-2],ToolMessage):reply=AIMessage(content='已读取真实回执')
                else:reply=AIMessage(content='',tool_calls=[{'id':'guest-read','name':'call_guest_tool','args':{'name':'list_apps','arguments':{}}}])
                return ChatResult(generations=[ChatGeneration(message=reply)])
        with SqliteSaver.from_conn_string(str(self.path/'guest.db')) as checkpoint:
            graph=build_graph(bridge,GuestModel(),checkpoint)
            graph.invoke({'messages':[HumanMessage(content='只读枚举应用')]},{'configurable':{'thread_id':'guest-test'}})
        self.assertEqual(len(dispatcher.calls),1)
        self.assertEqual(dispatcher.calls[0]['tool'],'list_apps')
        self.assertEqual(bridge.engine.ledger[0]['event_id'],1)

    def test_thinking_only_for_planning_and_verification(self):
        from test_p3 import plan
        bridge=self.bridge();bridge.engine.request_settings.update(True,'high')
        self.assertEqual(bridge.phase(),'plan')
        self.assertEqual(bridge.model_settings()['thinking'],'enabled')

    def test_configured_countdown_is_pinned_then_refreshes_on_continue(self):
        from acma.console_settings import update_preferences,public_settings
        from test_p3 import plan
        from acma.task_report import facts,render
        update_preferences(self.ledger,{'task_budget_seconds':1800})
        bridge=self.bridge()
        self.assertEqual(bridge.budget_seconds,1800)
        self.assertAlmostEqual(bridge.remaining(),1800,delta=1)
        self.assertTrue(bridge.call('long-plan','create_plan',plan())['accepted'])
        update_preferences(self.ledger,{'task_budget_seconds':45},active=True)
        self.assertEqual(public_settings(self.ledger)['task_budget_seconds'],45)
        self.assertEqual(bridge.state()['budget_seconds'],1800)
        bridge.renew();self.assertEqual(bridge.engine.seconds,45)
        self.assertAlmostEqual(bridge.remaining(),45,delta=1)
        bridge.expires=__import__('time').monotonic()-1
        from acma.deep_agent import BudgetExpired
        with self.assertRaisesRegex(BudgetExpired,'45秒'):bridge.check_budget()
        expiry=next(e for e in self.ledger.events() if e['kind']=='budget_expired')
        self.assertEqual(expiry['seconds'],45)
        report=facts({'state':'budget_exhausted'},[],45,True,[],[],budget_seconds=45)
        self.assertIn('本轮45秒',render(report));self.assertNotIn('300秒',render(report))
        for bad in (True,0,-1,86401,1.2,'600'):
            with self.assertRaises(ValueError):update_preferences(self.ledger,{'task_budget_seconds':bad})

    def test_manual_thinking_resumes_after_verification_and_new_plan(self):
        from test_p3 import plan
        bridge=self.bridge();bridge.engine.request_settings.update(True,'high')
        bridge.call('plan','create_plan',plan())
        self.assertEqual(bridge.phase(),'act')
        self.assertEqual(bridge.model_settings()['thinking'],'disabled')
        bridge.engine.completion_review={'status':'awaiting_model'}
        self.assertEqual(bridge.phase(),'verify')
        self.assertEqual(bridge.model_settings()['reasoning_effort'],'high')
        bridge.engine.completion_review={'status':'not_passed'}
        self.assertEqual(bridge.model_settings()['thinking'],'disabled')
        bridge.engine.ledger=[{'event_id':1,'call':{'tool':'list_apps','arguments':{}},'result':{}}]
        self.assertEqual(bridge.call('new-plan','request_planning',{'reason':'新清单改变路线'})['phase'],'plan')
        self.assertEqual(bridge.model_settings()['thinking'],'enabled')

    def test_preferences_never_return_or_store_plaintext_key(self):
        from acma.console_settings import update_preferences,public_settings
        with patch('acma.console_settings.load_api_key',return_value='secret-fixture'):
            public=update_preferences(self.ledger,{'appearance':{'dark':False,'accent':'#7da9ee','map_ratio':.7}})
        self.assertFalse(public['appearance']['dark'])
        self.assertNotIn('secret-fixture',json.dumps(public))
        with self.assertRaises(ValueError):update_preferences(self.ledger,{'api':{'base_url':'https://other.example'}})
        with self.assertRaises(ValueError):update_preferences(self.ledger,{'api':{'model':'m'}},active=True)
        with self.assertRaises(ValueError):update_preferences(self.ledger,{'appearance':{'accent':'bad'}})
        with patch('acma.console_settings.protect_key') as protect,patch('acma.console_settings.load_api_key',return_value='secret-fixture'):
            updated=update_preferences(self.ledger,{'api':{'model':'test-model','key':'new-secret-fixture'}})
            protect.assert_called_once_with('new-secret-fixture')
        self.assertEqual(updated['api']['model'],'test-model')
        self.assertNotIn('new-secret-fixture',self.ledger.path.read_bytes().decode('latin1'))

    def test_route_appearance_validates_and_persists_styles(self):
        from acma.console_settings import update_preferences
        settings={'route_width':4.2,'route_color':'#113355','route_style':'dotted','route_background':'#fffddd',
                  'route_pattern':'grid','route_pattern_color':'auto','route_pattern_size':32,'route_pattern_opacity':.22}
        with patch('acma.console_settings.load_api_key',return_value='fixture-secret'):
            result=update_preferences(self.ledger,{'appearance':settings})
            for key,value in settings.items():self.assertEqual(result['appearance'][key],value)
            for invalid in [{'route_width':0},{'route_width':True},{'route_width':float('nan')},{'route_color':'red'},
                            {'route_style':'other'},{'route_pattern':'url(remote)'},{'route_pattern_opacity':2}]:
                with self.assertRaises(ValueError):update_preferences(self.ledger,{'appearance':invalid})

    @unittest.skipUnless(sys.platform=='win32','DPAPI requires Windows')
    def test_settings_key_roundtrip_uses_temporary_dpapi_store(self):
        from acma.console_settings import protect_key
        from acma.p2_deepseek_model import load_api_key
        path=self.path/'test-key.dpapi'
        with patch.dict('os.environ',{},clear=True),patch('acma.console_settings.key_path',return_value=path),patch('acma.p2_deepseek_model.key_path',return_value=path):
            protect_key('fixture-key-not-real')
            self.assertNotIn('fixture-key-not-real',path.read_text())
            self.assertEqual(load_api_key(),'fixture-key-not-real')

    def test_clear_history_requires_confirmation_and_preserves_preferences(self):
        from acma.console_service import Console
        console=Console(self.ledger,Store(self.path/'control'))
        old_id=self.ledger.conversation_id
        self.ledger.create_task('清除目标');self.ledger.setting('api',value={'model':'keep-me'})
        with self.assertRaises(ValueError):console.clear_history(False)
        console.active=object()
        with self.assertRaises(ValueError):console.clear_history(True)
        console.active=None
        self.assertTrue(console.clear_history(True)['cleared'])
        self.assertEqual(self.ledger.snapshot()['tasks'],[])
        self.assertEqual(self.ledger.messages(),[])
        self.assertNotEqual(self.ledger.conversation_id,old_id)
        self.assertEqual(self.ledger.setting('api')['model'],'keep-me')
        self.assertTrue(self.ledger.setting('legacy_import_disabled'))
        self.assertEqual(self.ledger.import_legacy(),0)

    def test_expiration_generates_summary_without_execution_inference(self):
        import time
        from acma.console_service import Console
        from acma.deep_agent import ToolBridge
        from test_model_session import AutoStore
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        class SummaryOnly(BaseChatModel):
            @property
            def _llm_type(self):return 'summary-only'
            def bind_tools(self,tools,**kwargs):return self
            def _generate(self,messages,stop=None,run_manager=None,**kwargs):
                if '用中文简述' not in messages[0].text:raise AssertionError('No execution inference allowed after expiry')
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content='时间已到，暂无已确认结果，等待用户继续。'))])
        console=Console(self.ledger,AutoStore(self.path/'auto'));console.worker_ready=True
        task=self.ledger.create_task('倒计时测试')
        def expired(bridge):bridge.expires=time.monotonic()-1
        with patch.object(ToolBridge,'start_watch',expired),patch('acma.deep_agent.provider_model',return_value=SummaryOnly()):console.run_task(task,'倒计时测试')
        self.assertEqual(self.ledger.task(task)['state'],'budget_exhausted')
        self.assertFalse(console.budget_hold)
        route=console.runtime.route(task)
        self.assertEqual(route['state'],'waiting_continue')
        self.assertIn('是否继续',self.ledger.task_messages(task)[-1]['text'])
        self.assertEqual(console.continue_task(task,route['version'],'continue-expired')['task_id'],task)
        self.assertFalse(console.budget_hold)
        self.assertEqual(console.runtime.status()['pending_events'],1)

    def test_provider_gate_also_covers_sdk_compaction_calls(self):
        from acma.deepseek_native import ACMADeepSeek
        from acma.deep_agent import BudgetExpired
        from langchain_core.messages import HumanMessage
        model=ACMADeepSeek(model='deepseek-flash',api_key='fixture-not-real')
        def expired():raise BudgetExpired('expired')
        model.acma_budget_guard=expired
        with patch('langchain_deepseek.ChatDeepSeek._generate') as parent:
            with self.assertRaises(BudgetExpired):model._generate([HumanMessage(content='summary fixture')])
            parent.assert_not_called()
        model.acma_budget_guard=lambda:7
        with patch('langchain_deepseek.ChatDeepSeek._generate') as parent:
            model._generate([HumanMessage(content='fixture')])
            self.assertEqual(parent.call_args.kwargs['timeout'],7)

    def test_full_task_summary_retains_task_soul_after_library_edit(self):
        from types import SimpleNamespace
        from acma.console_service import Console
        from test_model_session import AutoStore
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        lib=self.ledger.library();doc=lib.get('soul')
        lib.save('soul',{**doc,'body':'PINNED_SUMMARY_PERSONA 主人'},doc['version'])
        seen=[]
        class SummaryModel(BaseChatModel):
            @property
            def _llm_type(self):return 'summary-persona-test'
            def _generate(self,messages,**kwargs):
                seen.append(messages[0].text)
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content=json.dumps({'progress_summary':'主人，本轮已经确认结果啦。'},ensure_ascii=False)))])
        task=self.ledger.create_task('专用收尾测试');console=Console(self.ledger,AutoStore(self.path/'summary-auto'));console.worker_ready=True
        def graph_factory(bridge,model,saver):
            class Graph:
                def get_state(self,config):return SimpleNamespace(next=())
                def invoke(self,inputs,config):
                    current=lib.get('soul');lib.save('soul',{**current,'body':'LATER_PERSONA_MUST_NOT_REPLACE_TASK'},current['version'])
                    self_result={'state':'verified','verified':True}
                    self_ledger=bridge.history
                    self_ledger.tool_begin('finish-fixture',task,'finish',{})
                    self_ledger.tool_finish('finish-fixture',self_result)
                    bridge.finished=True
                    return {'messages':[]}
            return Graph()
        with patch('acma.deep_agent.provider_model',return_value=SummaryModel()),patch('acma.deep_agent.build_graph',side_effect=graph_factory),patch('acma.deep_agent.archive_checkpoint'):
            console.run_task(task,'专用收尾测试')
        self.assertEqual(len(seen),1)
        self.assertIn('PINNED_SUMMARY_PERSONA',seen[0]);self.assertNotIn('LATER_PERSONA_MUST_NOT_REPLACE_TASK',seen[0])
        result=self.ledger.task(task)['result'];self.assertIn('主人',result['summary'])
        self.assertIn('任务已完成。停止原因',result['summary'])
        events=self.ledger.events(task_id=task)
        self.assertEqual(next(e for e in events if e['kind']=='task_summary_request')['soul_version'],2)
        self.assertEqual(next(e for e in events if e['kind']=='task_summary')['soul_version'],2)
        self.assertFalse(any(e['kind']=='summary_fallback' for e in events))

    def test_provider_reports_each_real_call_once_and_audit_failure_does_not_retry(self):
        from acma.deepseek_native import ACMADeepSeek
        from langchain_core.messages import AIMessage,HumanMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        model=ACMADeepSeek(model='deepseek-flash',api_key='fixture-not-real')
        usage={'input_tokens':10,'output_tokens':2,'total_tokens':12,'input_token_details':{'cache_read':3}}
        result=ChatResult(generations=[ChatGeneration(message=AIMessage(content='fixture',usage_metadata=usage))])
        reports=[];model.acma_usage_callback=reports.append
        with patch('langchain_deepseek.ChatDeepSeek._generate',return_value=result) as parent:
            model._generate([HumanMessage(content='fixture')]);self.assertEqual(parent.call_count,1)
        self.assertEqual(reports,[usage])
        def broken(report):raise OSError('audit unavailable')
        model.acma_usage_callback=broken
        with patch('langchain_deepseek.ChatDeepSeek._generate',return_value=result) as parent:
            self.assertIs(model._generate([HumanMessage(content='fixture')]),result)
            self.assertEqual(parent.call_count,1)


if __name__=='__main__':unittest.main()
