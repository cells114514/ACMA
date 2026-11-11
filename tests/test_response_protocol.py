"""Protocol must be present in actual model messages, with actionable repair paths."""
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.model_session import ModelSession,schema,SESSION_SYSTEM
from acma.response_protocol import prompt_schema,correction_feedback
from acma.p2_desktop_agent import tool_definitions
from acma.task_contract import ModelTaskPolicy,TOOLS
from acma.p2_deepseek_model import DeepSeekChatModel,DeepSeekProtocolError,validate_json
import test_model_session as support
from test_agent_error_recovery import Decisions


def expand(schema):
    def walk(value):
        if isinstance(value,list):return [walk(v) for v in value]
        if not isinstance(value,dict):return value
        if '$ref' in value:
            node=schema
            for part in value['$ref'][2:].split('/'):node=node[part]
            return walk(node)
        return {k:walk(v) for k,v in value.items() if k!='$defs'}
    return walk(schema)


class ProtocolTests(unittest.TestCase):
    def test_diagnostic_finish_refusal_is_not_reported_as_missing_documentation(self):
        error=DeepSeekProtocolError('$.decision.tool: value outside allowed enum',support.reply('finish',{}),{})
        feedback=correction_feedback(error,diagnostic_only=True)
        self.assertEqual(feedback['repair_actions'][0]['operation'],'choose_readonly_diagnostic_tool')
        self.assertIn('不是说明未加载',feedback['instruction'])
        self.assertFalse(any(a.get('operation')=='load_tool_documentation' for a in feedback['repair_actions']))

    def session(self,model):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        s=ModelSession(support.AutoStore(d.name),model,tool_loading='eager')
        def cleanup():
            for f in s.path.iterdir():f.unlink()
            s.path.rmdir()
        self.addCleanup(cleanup);s.send('只读查看应用');return s

    def test_compact_schema_keeps_every_constraint_and_argument_branch(self):
        original=schema(tool_definitions());compact=prompt_schema(original)
        self.assertEqual(expand(compact),original)
        self.assertLess(len(json.dumps(compact)),len(json.dumps(original)))
        self.assertEqual(set(compact['$defs']['acma_working_context']['required']),{'summary','plan','retain_event_ids','observation'})

    def test_full_schema_reaches_real_http_body_and_matches_audit_context(self):
        with patch('acma.p2_deepseek_model.load_api_key',return_value='test-only-placeholder'):
            model=DeepSeekChatModel()
        s=self.session(model);s._messages();s.request_count=0
        context,tools=s.context(True);shape=schema(tools,True)
        response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'decision':support.reply('prepare_task',support.contract())['decision']})}}]}
        opener=MagicMock();opener.open.return_value=io.BytesIO(json.dumps(response).encode())
        with patch('acma.p2_deepseek_model.build_opener',return_value=opener):model.complete(SESSION_SYSTEM,context,shape)
        body=json.loads(opener.open.call_args.args[0].data)
        sent=json.loads(body['messages'][1]['content'])
        self.assertEqual(sent,context)
        self.assertEqual(expand(sent['response_schema']),shape)
        self.assertEqual(sent['response_protocol']['memory_output_path'],'$.decision.working_context')
        self.assertFalse(any('parameters' in t for t in sent['tools']))
        self.assertEqual(set(sent['response_schema']['properties']),{'decision'})

    def test_all_tools_context_fits_existing_collection_budget(self):
        s=self.session(support.FakeModel([]));s._messages();s.request_count=0
        c=support.contract();c.update(apps=['explorer.exe'],tools=list(TOOLS));policy=ModelTaskPolicy(c)
        tools=[t for t in tool_definitions() if t['name'] in TOOLS]
        s.agent=SimpleNamespace(policy=policy,available_tools=lambda:tools,current_capture=None,current_operation=None,pending_input={},observation=None,history=[],focus={})
        context,exposed=s.context(False)
        self.assertLessEqual(len(json.dumps(context,ensure_ascii=False).encode()),44000)
        self.assertEqual(len(context['response_schema']['properties']['decision']['anyOf']),len(exposed))
        self.assertEqual(exposed[0]['name'],'prepare_task')

    def test_wrong_root_memory_gets_specific_move_without_silent_normalization(self):
        result={'decision':{'tool':'prepare_task','arguments':support.contract(),'message':'test'},'working_context':{'summary':'PRIVATE VALUE'}}
        error=DeepSeekProtocolError('$: unexpected fields working_context',result,{})
        feedback=correction_feedback(error)
        self.assertIn({'operation':'move','from':'$.working_context','to':'$.decision.working_context'},feedback['repair_actions'])
        self.assertNotIn('PRIVATE VALUE',json.dumps(feedback))
        self.assertNotIn('working_context',result['decision'])
        self.assertFalse(feedback['action_dispatched'])

    def test_duplicate_root_memory_is_removed_not_overwritten(self):
        result={'decision':{'working_context':{}},'working_context':{}}
        f=correction_feedback(DeepSeekProtocolError('extra',result,{}))
        self.assertEqual(f['repair_actions'],[{'operation':'remove_duplicate','path':'$.working_context'}])

    def test_nonempty_conditions_are_validated_by_kind_before_task_preparation(self):
        c=support.contract();c.update(apps=['notepad.exe'],tools=['list_windows','get_window_state'])
        shape=schema([],True)
        for kind,label,value,allowed in [('element_exists','','QQ',False),('element_geometry','','',False),
                                         ('field_equals','','hello',True),('title_contains','','QQ',True),('title_contains','','',False)]:
            c['completion']=[{'kind':kind,'app':'notepad.exe','label':label,'value':value}]
            response={'decision':support.reply('prepare_task',c)['decision']}
            if allowed:validate_json(response,shape)
            else:
                with self.assertRaises(ValueError) as caught:validate_json(response,shape)
                self.assertIn('$.decision.arguments.completion[0]',str(caught.exception))
                if kind.startswith('element'):
                    f=correction_feedback(DeepSeekProtocolError(str(caught.exception),response,{}))
                    self.assertEqual(f['repair_actions'][0]['operation'],'fix_completion_condition')

    def test_specific_move_is_visible_on_next_retry_request(self):
        wrong={'decision':{'tool':'prepare_task','arguments':support.contract(),'message':'test'},'working_context':{}}
        model=Decisions([DeepSeekProtocolError('$: unexpected fields working_context',wrong,{}),
            support.reply('prepare_task',support.contract()),support.reply('list_apps',{}),support.reply('finish',{})])
        s=self.session(model);s.dispatcher=support.FakeDispatcher(s.store)
        self.assertTrue(s.run()['verified'])
        f=model.contexts[1]['protocol_feedback']
        self.assertEqual(f['repair_actions'][0]['to'],'$.decision.working_context')
        self.assertEqual(len(s.dispatcher.calls),2) # one model read and independent final read


    def test_scope_argument_errors_have_specific_repairs(self):
        for field,value,operation in [('files',['C:\\temp\\x.txt'],'use_basename_only')]:
            c=support.contract();c[field]=value
            response={'decision':support.reply('prepare_task',c)['decision']}
            with self.assertRaises(ValueError) as caught:validate_json(response,schema([],True))
            f=correction_feedback(DeepSeekProtocolError(str(caught.exception),response,{}),planning=True)
            self.assertEqual(f['repair_actions'][0]['operation'],operation)

    def test_unavailable_known_tool_requests_scope_revision_without_dispatch(self):
        error=DeepSeekProtocolError('$.decision.tool: value outside allowed enum',{'decision':{'tool':'replace_field','arguments':{}}},{})
        self.assertEqual(correction_feedback(error)['repair_actions'][0]['operation'],'load_tool_documentation')
        for invalid in ({'private':'value'},['private'],'private-tool'):
            e=DeepSeekProtocolError('invalid',{'decision':{'tool':invalid}},{})
            self.assertNotIn('requested_tool',e.diagnostic)

    def test_scope_revision_preserves_evidence_and_original_budget(self):
        c=support.contract();c.update(max_calls=8,seconds=60)
        revised=copy.deepcopy(c);revised.update(tools=['list_apps','list_windows'],max_calls=40,seconds=900)
        model=support.FakeModel([support.reply('prepare_task',c),support.reply('list_apps',{}),support.reply('prepare_task',revised),support.reply('finish',{})])
        s=self.session(model);s.dispatcher=support.FakeDispatcher(s.store)
        self.assertTrue(s.run()['verified'])
        self.assertEqual(s.max_calls,9);self.assertEqual(s.seconds,60)
        self.assertEqual(len(s.dispatcher.calls),2)
        self.assertEqual(s.ledger[0]['call']['tool'],'list_apps')
        self.assertIn('list_windows',s.contract['tools'])

    def test_duplicate_scope_gets_execution_feedback_and_stops_before_budget_loop(self):
        c=support.contract()
        model=support.FakeModel([support.reply('prepare_task',c)]*4)
        s=self.session(model);s.dispatcher=support.FakeDispatcher(s.store)
        self.assertEqual(s.run()['state'],'paused_no_progress')
        self.assertEqual(len(model.contexts),4);self.assertEqual(s.dispatcher.calls,[])
        self.assertEqual(model.contexts[1]['phase'],'act')
        self.assertEqual(model.contexts[1]['task_scope']['status'],'accepted')
        self.assertEqual(model.contexts[2]['task_scope']['feedback']['status'],'unchanged')

    def test_duplicate_scope_feedback_allows_real_tool_without_repreparing(self):
        c=support.contract()
        model=support.FakeModel([support.reply('prepare_task',c),support.reply('prepare_task',c),support.reply('list_apps',{}),support.reply('finish',{})])
        s=self.session(model);s.dispatcher=support.FakeDispatcher(s.store)
        self.assertTrue(s.run()['verified'])
        self.assertEqual(len(s.dispatcher.calls),2)

    def test_empty_element_reference_is_correctable_before_dispatch(self):
        from acma.p2_desktop_agent import DesktopAgent
        from types import SimpleNamespace
        args={'pid':1,'window_id':2,'element_token':'','text':'test'}
        shape=schema(tool_definitions())
        with self.assertRaises(ValueError) as caught:
            validate_json({'decision':support.reply('replace_field',args)['decision']},shape)
        f=correction_feedback(DeepSeekProtocolError(str(caught.exception),{'decision':{'tool':'replace_field'}},{}))
        self.assertEqual(f['repair_actions'][0]['operation'],'read_fresh_element')
        a=DesktopAgent(None,None,SimpleNamespace(elements={}), 'test',lambda e:None)
        for token in ['', 'old-token']:
            with self.assertRaisesRegex(ValueError,'stale_element_token'):
                a.call('replace_field',{**args,'element_token':token},0)
            self.assertEqual(a.current_operation['text_dispatch_status'],'not_dispatched')

    def test_repeated_unchanged_read_is_reported_despite_new_tokens(self):
        c=support.contract();c['tools']=['list_apps','get_window_state']
        model=support.FakeModel([support.reply('prepare_task',c),support.reply('get_window_state',{'pid':1,'window_id':2}),support.reply('get_window_state',{'pid':1,'window_id':2,'force_refresh':True}),support.reply('ask_human',{})])
        s=self.session(model)
        calls=[]
        def read(agent,tool,args,deadline):
            calls.append(tool)
            return {'elements':[{'role':'Button','label':'Save','enabled':True,'element_token':'s'+str(len(calls))+':0','frame':{'x':1,'y':2,'w':3,'h':4}}],'elements_complete':True}
        with patch('acma.model_session.DesktopAgent.call',read):s.run()
        self.assertFalse(s.ledger[0]['result']['read_guidance']['unchanged_since_same_read'])
        self.assertTrue(s.ledger[1]['result']['read_guidance']['unchanged_since_same_read'])
        self.assertTrue(model.contexts[3]['history'][-1]['result']['read_guidance']['unchanged_since_same_read'])

    def test_contract_repair_reports_all_bad_enums_and_full_allowed_lists(self):
        c=support.contract();c.update(keys=['a','ctrl','Ctrl+Shift+S','PRIVATE_REJECTED_DATA'],tools=['list_apps','prepare_task','set_value'])
        r={'decision':{'tool':'prepare_task','arguments':c}}
        e=DeepSeekProtocolError('$.decision.arguments.keys[1]: value outside allowed enum',r,{})
        f=correction_feedback(e,planning=True)
        actions={a['operation']:a for a in f['repair_actions']}
        self.assertIn('remove_legacy_key_declaration',actions)
        self.assertEqual(len(actions['use_supported_tools_only']['invalid_items']),2)
        self.assertNotIn('set_value',actions['use_supported_tools_only']['allowed_values'])
        self.assertNotIn('PRIVATE_REJECTED_DATA',json.dumps(e.diagnostic))
        self.assertNotIn('prepare_before_act',actions)

    def test_bad_task_tool_enum_is_not_mistaken_for_unavailable_decision_tool(self):
        c=support.contract();c['tools']=['prepare_task']
        e=DeepSeekProtocolError('$.decision.arguments.tools[0]: value outside allowed enum',{'decision':{'tool':'prepare_task','arguments':c}},{})
        f=correction_feedback(e,planning=True)
        self.assertEqual([a['operation'] for a in f['repair_actions']],['use_supported_tools_only'])

    def test_full_tool_schema_is_lossless_idempotent_and_deduplicates_contract(self):
        from acma.model_session import CONTRACT
        original=schema([{'name':'prepare_task','parameters':CONTRACT}]+tool_definitions())
        compact=prompt_schema(original)
        self.assertEqual(expand(compact),original)
        self.assertEqual(prompt_schema(compact),compact)
        self.assertEqual(compact['$defs']['acma_task_contract'],CONTRACT)

    def test_full_tool_session_has_room_for_command_result_and_current_browser_state(self):
        from acma.p2_acceptance import AcceptanceCase
        c=support.contract();c.update(apps=['msedge.exe'],texts=['content'],files=['p2-summary.txt'])
        s=self.session(support.FakeModel([]));s._messages();s.request_count=4
        s.acceptance=AcceptanceCase.from_request('[P2验收:A3]',s.session)
        policy=ModelTaskPolicy(c);policy.task_session=s.session
        tools=[t for t in tool_definitions() if t['name'] in TOOLS]
        result={'state':'succeeded','readback':{'content':'content','exists':True},'stdout':'{"content":"content","exists":true}'}
        s.memory['summary']='A3 file independently read back; continue with local file selection.'
        s.agent=SimpleNamespace(policy=policy,available_tools=lambda:tools,current_capture=None,current_operation=None,pending_input={},
            observation={'pid':1,'window_id':2,'fresh':True,'tokens_valid':True,'elements':[{'role':'Button','label':'button'+str(i),'enabled':True,'element_token':'s1:'+str(i),'frame':{'x':i,'y':0,'w':10,'h':10}} for i in range(80)]},
            history=[{'call':{'tool':'run_command','arguments':{'operation':'read_text','file':'p2-summary.txt'}},'result':result}],focus={})
        context,_=s.context(False)
        self.assertLessEqual(len(json.dumps(context,ensure_ascii=False).encode()),44000)
        self.assertEqual(context['history'][-1]['result']['readback'],result['readback'])
        self.assertEqual(context['acceptance']['required_completion'],s.acceptance.context()['required_completion'])
        self.assertEqual(context['policy']['contract']['tools'],policy.contract['tools'])


if __name__=='__main__':unittest.main()
