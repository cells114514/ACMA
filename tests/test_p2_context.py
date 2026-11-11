import copy
import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_context import bounded_context, focus_unknown, summarize
from acma.p2_desktop_agent import DesktopAgent, BrowserSearchPolicy


class ContextTests(unittest.TestCase):
    def test_evidence_dedup_keeps_latest_inline_and_does_not_merge_different_results(self):
        from acma.p2_context import compact_session_base,deduplicate_context_evidence
        call={'tool':'click','arguments':{}}
        old={'call':call,'result':{'error':'first'}};new={'call':call,'result':{'error':'second','verification':{'status':'refused'}}}
        base={'retained_evidence':[{'event_id':1,**old},{'event_id':2,**new}],
              'recent_plan_feedback':[{'evidence_id':2,'tool':'click','error':'second'}]}
        original=copy.deepcopy(base)
        base=compact_session_base(base,{'event_id':2,**new})
        view,_=bounded_context(base,[old,new],None,{},object(),'system',transform=deduplicate_context_evidence)
        self.assertEqual(view['history'][-1]['result'],new['result'])
        self.assertEqual(view['retained_evidence'][0]['result']['error'],'first')
        self.assertEqual(view['retained_evidence'][1]['evidence_ref'],'history.latest')
        self.assertEqual(view['recent_plan_feedback'][0]['evidence_ref'],2)
        self.assertEqual(original['retained_evidence'][1]['result']['error'],'second')
        self.assertEqual(base['last_action_evidence_id'],2)

    def test_nested_transition_proof_is_shared_exactly_and_raw_trace_is_unchanged(self):
        from acma.p2_context import deduplicate_context_evidence
        proof={'status':'verified','input_replayed':False,'source':{'pid':1,'window_id':2},
               'next_target':{'pid':3,'window_id':4},'native_evidence':{'candidate':{'exe_path':'C:/Example.exe','session_id':1}},
               'windows':[{'pid':i,'window_id':i+100,'title':'Window '+str(i)} for i in range(20)]}
        result={'verification':{'status':'confirmed'},'window_transition':copy.deepcopy(proof),
                'post_readback':{'window_transition':copy.deepcopy(proof)}}
        original=copy.deepcopy(result)
        view=deduplicate_context_evidence({'history':[{'call':{'tool':'click'},'result':result}], 'retained_evidence':[]})
        top=view['history'][0]['result']['window_transition'];post=view['history'][0]['result']['post_readback']['window_transition']
        self.assertEqual(top,post);self.assertEqual(len(view['evidence_details']),1)
        shared=view['evidence_details'][top['detail_ref']]
        for key in ('status','input_replayed','source','next_target','native_evidence'):self.assertEqual(shared[key],proof[key])
        self.assertEqual(shared['observed_window_count'],20)
        self.assertEqual(shared['unrelated_windows_omitted'],20)
        self.assertEqual(view['history'][0]['result']['verification'],{'status':'confirmed'})
        self.assertEqual(original['window_transition'],proof)
        self.assertEqual(deduplicate_context_evidence(copy.deepcopy(view)),view)
        different=copy.deepcopy(proof);different['native_evidence']['candidate']['session_id']=2
        separate=deduplicate_context_evidence({'history':[{'result':{'window_transition':proof}},
                                                        {'result':{'window_transition':different}}]})
        self.assertNotEqual(separate['history'][0]['result']['window_transition'],separate['history'][1]['result']['window_transition'])

    def test_small_window_keeps_actions_and_state_with_honest_collection_status(self):
        obs={'fresh':True,'tokens_valid':True,'elements_complete':False,'elements':[
            {'role':'Document','value':'app://login'},
            {'role':'CheckBox','selected':True,'actions':['toggle'],'element_token':'s:1'},
            {'role':'Button','label':'登录','enabled':True,'actions':['invoke'],'element_token':'s:2'}]}
        c,_=bounded_context({},[],obs,{},object(),'system')
        v=c['current_observation']
        self.assertEqual(v['elements'],obs['elements'])
        self.assertEqual(v['displayed_element_count'],3)
        self.assertTrue(v['presentation_complete']);self.assertFalse(v['complete'])
        self.assertFalse(v['collection_complete'])

    def test_large_window_prioritizes_target_and_actions_over_document_prose(self):
        obs={'fresh':True,'tokens_valid':True,'elements_complete':True,'elements':
             [{'role':'Text','label':'paragraph '+str(i)} for i in range(100)]+
             [{'role':'Button','label':'Continue','actions':['invoke'],'element_token':'s:100'},
              {'role':'Document','value':'x'*5000}]}
        c,_=bounded_context({},[],obs,{},object(),'system')
        v=c['current_observation']
        self.assertIn('Continue',[e.get('label') for e in v['elements']])
        self.assertEqual(v['elements_omitted_count'],22)
        self.assertEqual(v['collected_element_count'],102)
        self.assertFalse(v['presentation_complete']);self.assertFalse(v['complete'])
        self.assertTrue(v['expansion_hint'])

    def test_long_document_fields_are_clipped_without_claiming_full_content(self):
        obs={'elements_complete':True,'elements':[{'role':'Document','value':'x'*5000}]}
        c,_=bounded_context({},[],obs,{},object(),'system')
        v=c['current_observation']
        self.assertTrue(v['elements'][0]['value']['truncated'])
        self.assertEqual(v['clipped_field_count'],1)
        self.assertTrue(v['presentation_complete']);self.assertFalse(v['content_complete'])
        self.assertFalse(v['complete'])

    def test_compaction_retains_usable_app_and_launch_window_results(self):
        e={'call':{'tool':'launch_app','arguments':{}},'result':{'pid':42,
            'windows':[{'window_id':7,'title':'fixture'}],'response_file':'private'}}
        result=summarize(e)['result']
        self.assertEqual(result['pid'],42)
        self.assertEqual(result['windows'][0]['window_id'],7)
        apps=summarize({'call':{'tool':'list_apps','arguments':{}},
                        'result':{'apps':[{'pid':42,'name':'notepad','active':True}]}})['result']
        self.assertEqual(apps['apps'][0]['name'],'notepad')
    def test_long_history_is_bounded_and_keeps_refusals_and_latest_state(self):
        history=[{'call':{'tool':'click','arguments':{'element_token':'s'+str(i)}},
                  'result':{'error':'refused '+str(i),'response_file':'private-path'*200}} for i in range(100)]
        observation={'fresh':False,'tokens_valid':False,'elements':[{'role':'Edit','label':'address','value':'current'}]}
        c,b=bounded_context({'goal':'test'},history,observation,focus_unknown(),object(),'system')
        self.assertEqual(len(c['history']),4)
        self.assertEqual(c['history_summary']['older_call_count'],96)
        self.assertEqual(c['history'][-1]['result']['error'],'refused 99')
        self.assertEqual(c['current_observation']['elements'],observation['elements'])
        self.assertFalse(c['current_observation']['fresh'])
        self.assertNotIn('private-path',json.dumps(c))
        self.assertLess(b['context_bytes'],24000)

    def test_actual_token_budget_trims_before_inference_and_marks_omissions(self):
        class Tokenizer:
            input_token_limit=3500
            def count_prompt_tokens(self,system,context):
                return len(json.dumps(context))//2
        elements=[{'role':'Edit' if i==0 else 'Button','label':'x'*200,'value':'y'*500} for i in range(100)]
        observation={'fresh':True,'elements':elements}
        c,b=bounded_context({'goal':'test'},[],observation,focus_unknown(),Tokenizer(),'system')
        self.assertLessEqual(b['prompt_tokens_counted'],3500)
        self.assertGreater(c['current_observation']['elements_omitted_count'],0)
        self.assertEqual(c['current_observation']['elements'][0]['role'],'Edit')
        self.assertEqual(len(observation['elements']),100)

    def test_essential_goal_is_not_silently_cut(self):
        with self.assertRaises(ValueError):
            bounded_context({'goal':'x'*25000},[],None,focus_unknown(),object(),'system')

    def test_last_verification_is_pinned_under_pressure_before_chrome(self):
        class Tokenizer:
            input_token_limit=1800
            def count_prompt_tokens(self,system,context):return len(json.dumps(context,ensure_ascii=False))//2
        action={'call':{'tool':'replace_field','arguments':{'pid':1,'window_id':2,'text':'奇麒麟'}},
                'result':{'execution':{'operation':'replace_field','substeps':[{'tool':'read','diagnostic':'x'*400}]*20},
                          'post_readback':{'field_value':'奇麒麟'},
                          'verification':{'status':'confirmed','expected':'奇麒麟','actual':'奇麒麟'}}}
        history=[{'call':{'tool':'list_windows','arguments':{}},'result':{'windows':[{'title':'x'*150}]*12}}]*3+[action]
        obs={'fresh':True,'capture_coverage':{'diagnostic':'x'*5000},'elements':[
            {'role':'Button','label':'irrelevant chrome '+str(i),'frame':{'x':i,'y':i,'w':10,'h':10}} for i in range(70)]}
        obs['elements'].append({'role':'Edit','label':'地址和搜索栏','value':'奇麒麟','element_token':'fresh'})
        c,b=bounded_context({'goal':'search'},history,obs,focus_unknown(),Tokenizer(),'system')
        self.assertTrue(c['history'])
        self.assertTrue(b['last_action_pinned'])
        self.assertEqual(c['history'][-1]['call']['tool'],'replace_field')
        self.assertEqual(c['history'][-1]['result']['verification'],action['result']['verification'])
        self.assertEqual(c['history'][-1]['result']['post_readback']['field_value'],'奇麒麟')
        self.assertNotIn('capture_coverage',c['current_observation'])
        self.assertLess(len(c['current_observation']['elements']),len(obs['elements']))
        self.assertLessEqual(b['prompt_tokens_counted'],1800)

    def test_budget_fails_instead_of_erasing_last_outcome(self):
        history=[{'call':{'tool':'replace_field','arguments':{}},'result':{
            'verification':{'status':'mismatch','actual':'x'*25000}}}]
        with self.assertRaisesRegex(ValueError,'last action'):
            bounded_context({'goal':'test'},history,None,focus_unknown(),object(),'system')

    def test_window_state_survives_click_with_values_but_no_actionable_tokens(self):
        class Model:
            def __init__(self): self.index=0
            def complete(self,system,context,schema):
                calls=[{'tool':'get_window_state','arguments':{'pid':1,'window_id':2}},
                       {'tool':'click','arguments':{'pid':1,'window_id':2,'element_token':'fresh'}},
                       {'tool':'ask_human','arguments':{}}]
                if self.index==2:
                    state=context['current_observation']
                    assert state['fresh'] is False
                    assert state['elements'][0]['value']=='old address'
                    assert 'element_token' not in state['elements'][0]
                    assert context['current_focus']['control_focus']['status']=='unknown'
                call=calls[self.index];self.index+=1
                return {'decision':call}
        class Dispatcher:
            def mode(self): return 'running'
        class Agent(DesktopAgent):
            def call(self,tool,args,deadline):
                if tool=='get_window_state':
                    result={'window_title':'ACMA Browser Control Test - Edge','elements':[
                        {'role':'Edit','label':'地址和搜索栏','value':'old address','enabled':True,'element_token':'fresh'}]}
                    self.policy.accept(tool,args,result)
                    return result
                return {'effect':'unverifiable'}
        policy=BrowserSearchPolicy('test')
        policy.accept('list_windows',{}, {'windows':[{'pid':1,'window_id':2,'app_name':'msedge.exe','title':'ACMA Browser Control Test - Edge'}]})
        policy.accept('bring_to_front',{'pid':1,'window_id':2},{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        result=Agent(Model(),Dispatcher(),policy,'test',lambda e:None).run('test')
        self.assertEqual(result['state'],'needs_human')


if __name__=='__main__': unittest.main()
