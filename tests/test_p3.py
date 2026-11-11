import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path[:0]=[str(Path(__file__).resolve().parents[1]/'src')]
from acma.p3_state import PlanState
from acma.p3_policy import AgentPolicy
from acma.p3_session import PlannedSession
from acma.p2_deepseek_model import validate_json
from acma.task_contract import completion_requirements
from test_model_session import AutoStore,FakeDispatcher,reply


def step(i='observe',dependencies=None):
    return {'id':i,'title':'观察应用','entry_condition':'控制器运行','completion_condition':'获得实际应用清单','depends_on':dependencies or []}


def plan():
    return {'goal':'读取运行应用','steps':[step()],'revision_reason':'首次规划',
            'completion':[{'kind':'apps_observed','app':'','label':'','value':''}],'max_calls':12,'seconds':60}


class Model:
    def __init__(self,replies,summary_error=False):self.replies=iter(replies);self.contexts=[];self.systems=[];self.summary_error=summary_error;self.summary_calls=0;self.vision=True;self.review_seen=set();self.image_requests=[];self.options=('disabled','none');self.auto_review=True
    def complete(self,system,context,schema):
        self.contexts.append(copy.deepcopy(context))
        self.systems.append(system)
        if 'authoritative_result' in context:
            self.summary_calls+=1
            if self.summary_error:raise RuntimeError('offline')
            result={'decision':{'summary':'任务状态已核对；没有额外执行操作。'}}
        elif self.auto_review and context.get('completion_review',{} ) and context['completion_review'].get('status')=='awaiting_model' and context['completion_review']['review_id'] not in self.review_seen:
            review=context['completion_review'];self.review_seen.add(review['review_id'])
            result=reply('finish',{'review_id':review['review_id'],'verdict':'passed','reason':'Actual screenshot and evidence show requested state','evidence_ids':review['evidence_ids']})
        else:
            result=next(self.replies)
            if isinstance(result,Exception):raise result
        validate_json({'decision':result['decision']},schema)
        return result

    def configure_request_options(self,thinking,reasoning_effort):self.options=(thinking,reasoning_effort)

    def complete_with_images(self,system,context,schema,images):
        self.image_requests.append({'settings':self.options,'images':images,'context':copy.deepcopy(context)})
        return self.complete(system,context,schema)


class ReviewDispatcher(FakeDispatcher):
    def submit(self,spec,task):
        if spec.get('tool')!='get_desktop_state':return super().submit(spec,task)
        self.calls.append(spec);identifier=self.store.submit(spec,task)
        self.store.finish(identifier,'succeeded',{'image_path':str(self.store.directory/'review.png')})
        return identifier


class P3Tests(unittest.TestCase):
    def session(self,replies,summary_error=False):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        model=Model(replies,summary_error);events=[]
        s=PlannedSession(AutoStore(d.name),model,events.append,tool_loading='eager');s.dispatcher=ReviewDispatcher(s.store)
        self.addCleanup(lambda: __import__('shutil').rmtree(s.plan_state.path.parent))
        self.addCleanup(lambda: __import__('shutil').rmtree(s.path))
        s.send('读取运行应用');return s,model,events

    def test_summary_keeps_latest_observation_separate_from_unknown_action(self):
        from types import SimpleNamespace
        from acma.control import VM_ID
        for offline in (False,True):
            s,m,events=self.session([],summary_error=offline)
            s.user_requests=['Open workspace'];s.result={'state':'needs_review','verified':False,'error':'action not reconciled'}
            s.agent=SimpleNamespace(observation={'app_name':'Example.exe','pid':7,'window_id':8,'window_title':'Workspace',
                'fresh':True,'tokens_valid':True,'elements':[{'role':'Document','value':'app://workspace'},
                    {'role':'Button','label':'Messages','selected':True,'enabled':True}]})
            s.ledger=[{'event_id':2,'call':{'tool':'get_window_state','arguments':{'pid':7,'window_id':8}},'result':{}}]
            action=s.store.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_windows','arguments':{}},s.session)
            s.store.finish(action,'unknown',{'error':'unknown click'})
            s.finalize_summary()
            facts=m.contexts[-1]
            self.assertEqual(facts['latest_observation']['documents'][0]['value'],'app://workspace')
            self.assertEqual(facts['latest_observation']['latest_read_evidence_id'],2)
            self.assertEqual(facts['status_dimensions']['action_reconciliation'],'unresolved')
            self.assertFalse(facts['status_dimensions']['task_acceptance'])
            self.assertEqual(facts['unresolved_actions'][0]['id'],action)
            self.assertFalse(s.result['verified']);self.assertEqual(s.store.mode(),'unknown')
            self.assertEqual(s.dispatcher.calls,[])
            if offline:self.assertIn('app://workspace',s.result['summary']['text'])

    def test_complete_context_is_bounded_after_plan_additions_and_keeps_latest_error(self):
        from types import SimpleNamespace
        from acma.p2_context import summarize
        s,m,events=self.session([]);s.tool_loading='on_demand'
        s.user_requests=['Open workspace'];s.contract=plan();s.request_count=0
        for tool in ('list_apps','list_windows','health_report','launch_app','get_window_state','click'):
            s.tool_library.describe(tool)
        action={'call':{'tool':'click','arguments':{'element_token':'old'}},
                'result':{'effect':'refused','error':'provider inconsistent','verification':{'status':'refused'}}}
        read={'call':{'tool':'get_window_state','arguments':{'pid':7,'window_id':8}},'result':{'elements':[]}}
        s.ledger=[{'event_id':1,**summarize(action)},{'event_id':2,**summarize(read)}]
        s.memory={'summary':'Latest read after refusal','plan':['Open workspace'],'retain_event_ids':[1,2],'observation':'compact'}
        s.agent=SimpleNamespace(policy=SimpleNamespace(describe=lambda:{}),
            current_capture=None,current_operation=None,pending_input={},focus={},history=[action,read],
            observation={'pid':7,'window_id':8,'fresh':True,'tokens_valid':True,'elements_complete':True,
                'elements':[{'role':'Button','label':'Open workspace','enabled':True,'actions':['invoke'],'element_token':'fresh'}]})
        counts=[];m.input_token_limit=15000
        def count(system,context):
            counts.append(context['current_plan']['steps'][0]['completion_condition'])
            return len(json.dumps(context,ensure_ascii=False))//4
        m.count_prompt_tokens=count
        normal=s.extend_context
        def extend(base,tools,planning):
            base,tools=normal(base,tools,planning)
            base['current_plan']['steps']=[{'id':'s1','title':'Open workspace','status':'in_progress','completion_condition':'x'*20000}]
            return base,tools
        s.extend_context=extend
        context,tools=s.context(False)
        self.assertLessEqual(len(json.dumps(context,ensure_ascii=False).encode()),44000)
        self.assertEqual(context['current_plan']['steps'][0]['completion_condition'],'x'*20000)
        self.assertEqual(context['current_observation']['elements'][0]['label'],'Open workspace')
        self.assertEqual(next(e for e in context['retained_evidence'] if e['event_id']==1)['result']['error'],'provider inconsistent')
        self.assertIn('click',[t['name'] for t in tools]);self.assertIn('get_window_state',[t['name'] for t in tools])
        self.assertTrue(s.last_context_budget['evicted_documentation'])
        self.assertTrue(counts);self.assertTrue(all(value=='x'*20000 for value in counts))
        self.assertLessEqual(s.last_context_budget['prompt_tokens_counted'],15000)
        self.assertEqual(s.dispatcher.calls,[])

    def test_p3_tool_directory_is_stable_across_document_loading(self):
        from types import SimpleNamespace
        s,m,events=self.session([]);s.tool_loading='on_demand';s.request_count=0
        s.agent=SimpleNamespace(policy=SimpleNamespace(describe=lambda:{}),history=[],observation=None,
                                current_capture=None,current_operation=None,pending_input={},focus={})
        one,_=s.context(False)
        s.tool_library.describe('click');s.tool_library.describe('get_window_state')
        two,_=s.context(False)
        self.assertEqual(one['tools'],two['tools'])
        self.assertEqual(len(two['tools']),len({t['name'] for t in two['tools']}))
        self.assertTrue(all(set(t)=={'name','description'} for t in two['tools']))
        self.assertNotEqual(one['response_schema'],two['response_schema'])
        self.assertEqual(s.dispatcher.calls,[])

    def test_plan_requires_real_new_feedback_not_documentation_metadata_or_refusal(self):
        first=plan();revised=copy.deepcopy(first);revised['revision_reason']='new plan'
        s,m,events=self.session([reply('create_plan',first),reply('describe_tool',{'name':'list_apps'}),
            reply('create_plan',revised),reply('list_apps',{}),reply('create_plan',revised),reply('ask_human',{})])
        s.tool_loading='on_demand'
        self.assertEqual(s.run()['state'],'needs_human')
        self.assertEqual(s.plan_state.data['revision'],2)
        refusal=next(e for e in events if e['kind']=='preparation_refused')
        self.assertIn('plan_requires_new_evidence',refusal['reason'])
        self.assertEqual([c['tool'] for c in s.dispatcher.calls],['list_apps'])
        s.ledger=[{'event_id':1,'call':{'tool':'update_plan_step'},'result':{}},
                  {'event_id':2,'call':{'tool':'click'},'result':{'effect':'refused','dispatched':False}},
                  {'event_id':3,'call':{'tool':'get_window_state'},'result':{'readback_source':'cached_observation'}}]
        self.assertEqual(s.evidence_watermark(),0)
        s.ledger.append({'event_id':4,'call':{'tool':'get_window_state'},'result':{}})
        self.assertEqual(s.evidence_watermark(),4)

    def test_visual_review_uses_same_settings_and_accepts_goal_without_guessed_title(self):
        from acma.model_session import RequestSettings
        p=plan();p['completion']=[]
        finish=reply('finish',{});finish['decision']['working_context']['step_updates']=[{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'actual read'}]
        s,m,events=self.session([reply('create_plan',p),reply('list_apps',{}),finish])
        s.request_settings=RequestSettings();s.request_settings.update(True,'high')
        result=s.run();self.assertTrue(result['verified'],result)
        self.assertEqual(len(m.image_requests),1)
        request=m.image_requests[0]
        self.assertEqual(request['settings'],('enabled','high'))
        self.assertEqual(request['context']['request_settings'],m.contexts[0]['request_settings'])
        self.assertEqual(request['context']['phase'],'verify')
        self.assertEqual(request['context']['task_request'],'读取运行应用')
        self.assertTrue(request['context']['history'])
        self.assertTrue(s.plan_state.data['completion_assessment']['same_conversation'])
        self.assertEqual(s.plan_state.data['completion_assessment']['request_settings'],{'thinking':'enabled','reasoning_effort':'high'})
        self.assertEqual(len([c for c in m.contexts if 'authoritative_result' in c]),1)

    def test_model_negative_or_insufficient_review_continues_to_observe(self):
        for verdict in ('not_passed','insufficient_evidence'):
            s,m,events=self.session([reply('create_plan',plan()),reply('list_apps',{}),reply('finish',{}),reply('list_apps',{}),reply('ask_human',{})])
            original=m.complete;changed=[False]
            def complete(system,context,shape):
                review=context.get('completion_review')
                if review and review['status']=='awaiting_model' and not changed[0]:
                    changed[0]=True;m.contexts.append(copy.deepcopy(context));m.review_seen.add(review['review_id'])
                    return reply('finish',{'review_id':review['review_id'],'verdict':verdict,'reason':'Need another observation','evidence_ids':review['evidence_ids']})
                return original(system,context,shape)
            m.complete=complete
            self.assertEqual(s.run()['state'],'needs_human')
            self.assertEqual([c['tool'] for c in s.dispatcher.calls],['list_apps','list_apps','get_desktop_state','list_apps'])
            self.assertTrue(any(e['kind']=='completion_check' and e.get('verdict')==verdict for e in events))

    def test_capture_failure_is_feedback_and_does_not_end_execution(self):
        s,m,events=self.session([reply('create_plan',plan()),reply('list_apps',{}),reply('finish',{}),reply('list_apps',{}),reply('ask_human',{})])
        original=s.dispatcher.submit
        def submit(spec,task):
            if spec.get('tool')!='get_desktop_state':return original(spec,task)
            identifier=s.store.submit(spec,task);s.store.finish(identifier,'failed',{'error':'capture unavailable'});return identifier
        s.dispatcher.submit=submit
        self.assertEqual(s.run()['state'],'needs_human')
        self.assertEqual(sum(c['tool']=='list_apps' for c in s.dispatcher.calls),3)
        self.assertFalse(s.result['verified'])

    def test_review_rejects_unseen_stale_or_changed_control_and_unknown_action(self):
        import time
        from types import SimpleNamespace
        from acma.control import VM_ID
        s,m,events=self.session([]);s.store.set_mode('running');s.user_requests=['goal']
        s.agent=SimpleNamespace(model_seen_capture='different');s.plan_state.revise('goal',[step()],'start')
        s.plan_state.data['steps'][0]['status']='completed'
        review={'review_id':'review','status':'awaiting_model','created_monotonic':time.monotonic(),'capture':'seen',
            'control_epoch':s.control_epoch(),'plan_revision':s.plan_state.data['revision'],'goal':['goal'],
            'evidence_ids':[1],'capture_evidence_id':1,'image_age_at_request':0.2}
        s.completion_review=copy.deepcopy(review)
        args={'review_id':'review','verdict':'passed','reason':'looks done','evidence_ids':[1]}
        self.assertFalse(s.finish_request(args,time.time()+10))
        s.agent.model_seen_capture='seen';s.completion_review['created_monotonic']-=31;s.completion_review['image_age_at_request']=31
        self.assertFalse(s.finish_request(args,time.time()+10))
        s.completion_review=copy.deepcopy(review);s.store.control('pause_requested')
        self.assertFalse(s.finish_request(args,time.time()+10))
        s.store.set_mode('running');s.completion_review=copy.deepcopy(review);s.completion_review['control_epoch']=s.control_epoch()
        action=s.store.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_windows','arguments':{}},s.session)
        s.store.finish(action,'unknown',{'error':'unresolved'})
        self.assertFalse(s.finish_request(args,time.time()+10))
        self.assertFalse(next(c for c in s.last_completion_checks if c['requirement']=='no_unresolved_actions')['confirmed'])

    def test_completed_step_appends_readonly_evidence_without_rewriting_or_refocusing(self):
        with tempfile.TemporaryDirectory() as directory:
            state=PlanState(Path(directory)/'state.json','test');state.revise('goal',[step('a'),step('b',['a'])],'start')
            state.data['feedback'].update({'1':{'tool':'launch_app'},'2':{'tool':'get_window_state'},'3':{'tool':'get_desktop_state'},
                '4':{'tool':'run_command','operation':'read_text','state':'succeeded'}})
            state.update_step('a','completed',[1],'original completion')
            before=copy.deepcopy(state.data['steps'][0]);current=state.data['current_step_id'];revision=state.data['revision']
            state.update_step('a','completed',[2,3],'fresh visual evidence')
            completed=state.data['steps'][0]
            self.assertEqual(completed['evidence'],[1,2,3]);self.assertEqual(completed['reason'],before['reason'])
            self.assertEqual(state.data['current_step_id'],current);self.assertEqual(state.data['revision'],revision)
            state.update_step('a','completed',[3,2],'same evidence, different wording')
            self.assertEqual(len(completed['evidence_additions']),1)
            state.update_step('a','completed',[4],'disk readback')
            self.assertEqual(completed['evidence'],[1,2,3,4])
            self.assertNotIn('evidence_additions',state.context()['steps'][0])
            restored=PlanState.inspect(state.path)
            self.assertEqual(restored['steps'][0]['evidence_additions'][0]['evidence_ids'],[2,3])
            with self.assertRaises(ValueError):state.update_step('a','in_progress',[],'undo')

    def test_completed_step_supplement_rejects_writes_failures_and_unknown_refs_on_both_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            state=PlanState(Path(directory)/'state.json','test');state.revise('goal',[step('a')],'start')
            state.data['feedback']['1']={'tool':'list_apps'};state.update_step('a','completed',[1],'original')
            for evidence_id,record in enumerate([{'tool':'click'}, {'tool':'run_command','operation':'write_text'},
                {'tool':'get_window_state','error':'failed'}, {'tool':'get_desktop_state','available':False},
                {'tool':'get_focus_state','observed':False}, {'tool':'get_window_state','verification':{'status':'unknown'}}],2):
                state.data['feedback'][str(evidence_id)]=record
                with self.assertRaises(ValueError):state.update_step('a','completed',[evidence_id],'extra')
            with self.assertRaises(ValueError):state.update_step('a','completed',[999],'unknown')
            self.assertEqual(state.data['steps'][0]['evidence'],[1])
            state.data['feedback']['20']={'tool':'get_window_state'}
            revised={**step('a'),'status':'completed','evidence_ids':[20],'reason':'new supporting read'}
            state.revise('goal',[revised],'new observation')
            self.assertEqual(state.data['steps'][0]['evidence'],[1,20])
            self.assertEqual(state.data['steps'][0]['reason'],'original')

    def test_plan_persistence_revision_and_dependency_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            s=PlanState(Path(d)/'state.json','task')
            with self.assertRaises(ValueError):s.revise('x',[step('a',['b']),step('b',['a'])],'first')
            s.revise('x',[step('a'),step('b',['a'])],'first')
            with self.assertRaises(ValueError):s.update_step('b','in_progress',[],'')
            with self.assertRaises(ValueError):s.update_step('a','completed',[],'')
            s.data['feedback']['1']={'tool':'list_apps'};s.update_step('a','completed',[1],'actual apps')
            s.revise('x',[step('a'),step('alternative',['a'])],'b unavailable')
            self.assertEqual(next(x for x in s.data['steps'] if x['id']=='b')['status'],'replaced')
            self.assertEqual(next(x for x in s.data['steps'] if x['id']=='a')['status'],'completed')
            loaded=PlanState.inspect(s.path);self.assertFalse(loaded['automatic_replay']);self.assertEqual(loaded['revision'],2)
            with self.assertRaises(ValueError):s.revise('x',[{**step('a'),'title':'different'}],'overwrite')

    def test_global_policy_accepts_new_app_text_enter_and_file_but_retains_blacklist(self):
        p=AgentPolicy(plan());target={'pid':1,'window_id':2}
        p.validate('launch_app',{'name':'calc.exe','additional_arguments':[]})
        p.accept('list_windows',{'app':''},{'windows':[{**target,'app_name':'calc.exe','title':'Calculator'}]})
        p.accept('bring_to_front',target,{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        p.validate('type_text',{**target,'text':'not predeclared'})
        p.validate('press_key',{**target,'key':'enter','modifiers':[]})
        p.validate('run_command',{'operation':'write_text','file':'new.txt','text':'new text'})
        self.assertIn('new.txt',p.command_files)
        with self.assertRaises(ValueError):p.validate('run_command',{'operation':'read_text','file':'../escape.txt'})
        with patch('acma.application_policy.load_policy',return_value={'mode':'denylist','blocked_apps':['calc.exe']}):
            with self.assertRaisesRegex(ValueError,'blocked'):p.validate('bring_to_front',target)

    def test_window_assessment_has_no_app_specific_completion_rule(self):
        p=plan();p['goal']='打开QQ的聊天界面'
        p['completion']=[{'kind':'title_contains','app':'QQ.exe','label':'','value':'QQ'}]
        requirements=completion_requirements([p['goal']])
        self.assertEqual(set(requirements),{'element_geometry_required','source'})
        policy=AgentPolicy(p,requirements)
        self.assertEqual(policy.contract['completion'],[{**p['completion'][0],'app':'qq.exe'}])
        # Model-selected paths remain supported through the generic URL condition.
        p['completion']=[{'kind':'url_contains','app':'Example.exe','label':'','value':'/workspace'}]
        policy=AgentPolicy(p,requirements);policy.app_ids[(1,2)]='example.exe'
        policy.states[(1,2)]={'window_title':'Example','elements':[{'role':'Document','value':'app://renderer/login'}]}
        self.assertFalse(all(c['confirmed'] for c in policy.completion_results()))
        policy.states[(1,2)]['elements'][0]['value']='app://renderer/workspace'
        self.assertTrue(all(c['confirmed'] for c in policy.completion_results()))

    def test_diagnostic_catalog_and_schema_never_offer_write_or_finish(self):
        from acma.p2_desktop_agent import DesktopAgent
        from acma.model_session import DIAGNOSTIC_READ_TOOLS
        s,m,e=self.session([]);s.tool_loading='on_demand';s.agent=DesktopAgent(m,s.dispatcher,AgentPolicy(plan()),s.session,s.emit)
        s.diagnostic_only=True;s.request_count=1;s.store.set_mode('unknown')
        context,tools=s.context(False)
        allowed=DIAGNOSTIC_READ_TOOLS|{'ask_human','describe_tool'}
        self.assertTrue({t['name'] for t in context['tools']}<=allowed)
        self.assertTrue({t['name'] for t in tools}<=allowed)
        self.assertTrue(set(context['hard_envelope']['tools'])<=allowed)

    def test_step_updates_can_be_attached_to_next_decision_without_extra_model_turn(self):
        finish=reply('finish',{});finish['decision']['working_context']['step_updates']=[{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'actual apps'}]
        s,m,e=self.session([reply('create_plan',plan()),reply('list_apps',{}),finish])
        result=s.run();self.assertTrue(result['verified'],result)
        self.assertEqual(s.request_count,4);self.assertEqual(s.plan_state.data['steps'][0]['status'],'completed')
        self.assertEqual(m.contexts[2]['recent_plan_feedback'][0]['evidence_id'],1)

    def test_revision_roundtrip_status_and_evidence_are_supported(self):
        with tempfile.TemporaryDirectory() as d:
            s=PlanState(Path(d)/'state.json','x');s.revise('x',[step()],'first');s.data['feedback']['1']={'tool':'list_apps'}
            revised={**step(),'status':'completed','evidence_ids':[1],'reason':'actual list'}
            s.revise('x',[revised,step('new',['observe'])],'observed next route')
            self.assertEqual(s.data['steps'][0]['status'],'completed')
            self.assertEqual(s.context()['steps'][0]['evidence_ids'],[1])
            self.assertNotIn('evidence',s.context()['steps'][0])

    def test_invalid_inline_update_discards_action_instead_of_ending_task(self):
        bad=reply('launch_app',{'name':'calc.exe','additional_arguments':[]})
        bad['decision']['working_context']['step_updates']=[{'step_id':'observe','status':'completed','evidence_ids':[999],'reason':'unknown'}]
        finish=reply('finish',{});finish['decision']['working_context']['step_updates']=[{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'actual'}]
        s,m,e=self.session([reply('create_plan',plan()),bad,reply('list_apps',{}),finish])
        self.assertTrue(s.run()['verified']);self.assertFalse(any(c['tool']=='launch_app' for c in s.dispatcher.calls))
        self.assertTrue(any(x['kind']=='plan_update_refused' for x in e))

    def test_plan_then_read_evidence_step_completion_and_tool_free_summary(self):
        s,m,events=self.session([reply('create_plan',plan()),reply('list_apps',{}),
            reply('update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'received actual list'}),reply('finish',{})])
        result=s.run();self.assertTrue(result['verified'],result)
        self.assertEqual(result['summary']['source'],'model')
        self.assertEqual([c['tool'] for c in s.dispatcher.calls],['list_apps','list_apps','get_desktop_state'])
        self.assertEqual(s.store.mode(),'paused')
        final=m.contexts[-1];self.assertEqual(final['tools'],[]);self.assertTrue(final['authoritative_result']['verified'])
        self.assertIn('JSON',m.systems[-1]);self.assertIn('"decision":{"summary"',m.systems[-1])
        active=m.contexts[1];names={t['name'] for t in active['tools']}
        self.assertNotIn('prepare_task',names);self.assertIn('create_plan',names);self.assertIn('update_plan_step',names)
        self.assertNotIn('apps',active['response_schema']['properties']['decision']['anyOf'][0]['properties']['arguments']['properties'])
        state=PlanState.inspect(s.plan_state.path);self.assertEqual(state['state'],'verified');self.assertTrue(state['summary']['text'])
        self.assertTrue(all('step_id' in e for e in events if e['kind']=='submitted'))

    def test_model_failure_produces_summary_without_any_dispatch(self):
        s,m,e=self.session([])
        result=s.run();self.assertEqual(result['state'],'error');self.assertFalse(result['verified'])
        self.assertEqual(result['summary']['source'],'model');self.assertEqual(s.dispatcher.calls,[])
        self.assertEqual(m.contexts[-1]['authoritative_result']['state'],'error')

    def test_summary_failure_has_deterministic_fallback_and_preserves_state(self):
        s,m,e=self.session([reply('ask_human',{})],summary_error=True)
        result=s.run();self.assertEqual(result['state'],'needs_human')
        self.assertEqual(result['summary']['source'],'deterministic');self.assertEqual(result['summary']['model_error'],'offline')
        self.assertEqual(s.dispatcher.calls,[])

    def test_unfinished_steps_do_not_pass_even_if_goal_observation_matches(self):
        s,m,e=self.session([reply('create_plan',plan()),reply('list_apps',{}),reply('finish',{}),reply('ask_human',{})])
        self.assertFalse(s.run()['verified'])
        feedback=m.contexts[-2]['history'][-1]['result']['verification']
        self.assertIn('plan_steps_completed',{c.get('requirement') for c in feedback['unmet_checks']})

    def test_replanning_keeps_completed_steps_and_changes_only_remaining_path(self):
        first=plan();first['steps']=[step(),step('old',['observe'])]
        revised=copy.deepcopy(first);revised['steps']=[step(),step('alternative',['observe'])];revised['revision_reason']='original path blocked'
        s,m,e=self.session([reply('create_plan',first),reply('list_apps',{}),
            reply('update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'read'}),
            reply('create_plan',revised),reply('list_apps',{}),
            reply('update_plan_step',{'step_id':'alternative','status':'completed','evidence_ids':[3],'reason':'new read'}),reply('finish',{})])
        self.assertTrue(s.run()['verified'])
        steps={s['id']:s['status'] for s in s.plan_state.data['steps']}
        self.assertEqual(steps,{'observe':'completed','alternative':'completed','old':'replaced'})
        self.assertEqual(s.plan_state.data['revision'],2)

    def test_failed_or_unknown_evidence_cannot_complete_a_step(self):
        with tempfile.TemporaryDirectory() as d:
            s=PlanState(Path(d)/'state.json','x');s.revise('x',[step()],'first')
            for record in [{'tool':'click','error':'failed'},{'tool':'type_text','verification':{'status':'unknown'}},{'tool':'update_plan_step'}]:
                s.data['feedback']['1']=record
                with self.assertRaises(ValueError):s.update_step('observe','completed',[1],'claim')

    def test_late_action_result_keeps_original_step_and_plan_revision(self):
        s,m,events=self.session([])
        s.plan_state.revise('x',[step()],'first')
        s.emit({'kind':'submitted','tool':'run_command','action_id':'original'})
        s.plan_state.revise('x',[step('new_path')],'replan')
        s.emit({'kind':'tool_result','tool':'command_status','action_id':'original','result':{'state':'succeeded'}})
        self.assertEqual(events[-1]['step_id'],'observe');self.assertEqual(events[-1]['plan_revision'],1)

    def test_execution_budget_has_separate_summary_call(self):
        s,m,e=self.session([reply('create_plan',plan())]);s.max_calls=1
        result=s.run();self.assertEqual(result['state'],'budget_exhausted')
        self.assertEqual(result['summary']['source'],'model');self.assertEqual(s.request_count,1)
        self.assertEqual(len(m.contexts),2);self.assertEqual(s.dispatcher.calls,[])

    def test_default_progressive_tool_loading_and_plan_metadata_work_together(self):
        s,m,e=self.session([reply('create_plan',plan()),reply('describe_tool',{'name':'list_apps'}),reply('list_apps',{}),
            reply('update_plan_step',{'step_id':'observe','status':'completed','evidence_ids':[1],'reason':'actual apps'}),reply('finish',{})])
        s.tool_loading='on_demand'
        self.assertTrue(s.run()['verified'])
        self.assertIn('update_plan_step',{t['name'] for t in m.contexts[1]['tools']})
        self.assertNotIn('prepare_task',json.dumps(m.contexts,ensure_ascii=False))

    def test_cancelled_execution_still_gets_tool_free_summary(self):
        s,m,e=self.session([]);s.cancel()
        result=s.run();self.assertEqual(result['state'],'cancelled');self.assertEqual(result['summary']['source'],'model')
        self.assertEqual(s.dispatcher.calls,[]);self.assertEqual(len(m.contexts),1)

    def test_command_cleanup_error_does_not_skip_summary_or_pause(self):
        s,m,e=self.session([reply('create_plan',plan()),RuntimeError('model offline')])
        s.store.cancel_command=lambda *a: (_ for _ in ()).throw(RuntimeError('cleanup failed'))
        def handler(event):
            e.append(event)
            if event['kind']=='plan_updated':
                identifier=s.store.submit({'vm_id':__import__('acma.control',fromlist=['VM_ID']).VM_ID,'kind':'command','script':'Write-Output test','timeout_ms':1000,'output_limit':256},s.session)
                s.agent.command_jobs[identifier]={'operation':'wait'}
        s.emit_callback=handler
        result=s.run();self.assertEqual(result['state'],'error');self.assertEqual(result['cleanup_error'],'cleanup failed')
        self.assertEqual(result['summary']['source'],'model');self.assertEqual(s.store.mode(),'paused')
