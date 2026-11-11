import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.model_session import ModelSession,SESSION_SYSTEM
from acma.p2_deepseek_model import DeepSeekChatModel,DeepSeekProtocolError
from acma.p2_desktop_agent import tool_schema
from acma.prompt_layout import STABLE_KEYS,cache_ordered_context
from acma.tool_library import ToolLibrary
from acma.viewer import cache_usage_caption
import test_model_session as support
from test_agent_error_recovery import Decisions


class ProgressiveToolTests(unittest.TestCase):
    def session(self,replies):
        directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        events=[];s=ModelSession(support.AutoStore(directory.name),Decisions(replies),events.append)
        s.dispatcher=support.FakeDispatcher(s.store)
        def cleanup():
            for f in s.path.iterdir():f.unlink()
            s.path.rmdir()
        self.addCleanup(cleanup);s.send('只读列出运行应用');return s,events

    def test_default_describes_then_executes_without_a_documentation_action(self):
        s,events=self.session([support.reply('prepare_task',support.contract()),
            support.reply('describe_tool',{'name':'list_apps'}),support.reply('list_apps',{}),support.reply('finish',{})])
        self.assertTrue(s.run()['verified'])
        before=s.model.contexts[1];after=s.model.contexts[2]
        names=lambda c:{b['properties']['tool']['enum'][0] for b in c['response_schema']['properties']['decision']['anyOf']}
        self.assertNotIn('list_apps',names(before));self.assertIn('list_apps',names(after))
        self.assertIn('list_apps',{t['name'] for t in before['tools']})
        self.assertTrue(all(set(t)=={'name','description'} for t in before['tools']))
        self.assertEqual(len(s.dispatcher.calls),2) # real read and independent final read
        self.assertEqual([r['call']['tool'] for r in s.ledger],['list_apps'])
        self.assertEqual(len([e for e in events if e['kind']=='tool_documentation']),1)
        self.assertTrue(all(before[k]==after[k] for k in STABLE_KEYS))

    def test_missing_documentation_correction_loads_it_without_replaying_actions(self):
        error=DeepSeekProtocolError('$.decision.tool: value outside allowed enum',{'decision':{'tool':'list_apps'}},{})
        s,_=self.session([support.reply('prepare_task',support.contract()),error,
            support.reply('describe_tool',{'name':'list_apps'}),support.reply('list_apps',{}),support.reply('finish',{})])
        self.assertTrue(s.run()['verified'])
        self.assertEqual(s.model.contexts[2]['protocol_feedback']['repair_actions'][0]['operation'],'use_loaded_documentation')
        self.assertEqual(len(s.dispatcher.calls),2)

    def test_three_missing_docs_are_not_three_protocol_errors_and_never_execute(self):
        errors=[DeepSeekProtocolError('$.decision.tool: value outside allowed enum',{'decision':{'tool':name,'arguments':{'ignored':'never replay'}}},{})
                for name in ['bring_to_front','get_window_state','health_report']]
        s,events=self.session([support.reply('prepare_task',support.contract()),*errors,support.reply('ask_human',{})])
        self.assertEqual(s.run()['state'],'needs_human')
        self.assertEqual(s.dispatcher.calls,[]);self.assertEqual(s.ledger,[])
        loaded=[e for e in events if e['kind']=='tool_documentation_required']
        self.assertEqual(len(loaded),3)
        self.assertTrue(all(not e['action_dispatched'] and not e['counts_as_protocol_failure'] and e['original_arguments_discarded'] for e in loaded))
        self.assertFalse(any(e['kind']=='model_response_rejected' for e in events))
        self.assertEqual(set(s.tool_library.loaded),{'bring_to_front','get_window_state','health_report'})

    def test_loaded_tool_argument_errors_still_stop_without_dispatch(self):
        error=DeepSeekProtocolError('$.decision.arguments.name: value outside allowed enum',{'decision':{'tool':'launch_app'}},{})
        s,events=self.session([support.reply('prepare_task',support.contract()),support.reply('describe_tool',{'name':'launch_app'}),error,error,error])
        self.assertEqual(s.run()['state'],'protocol_error');self.assertEqual(s.dispatcher.calls,[])
        self.assertEqual(len([e for e in events if e['kind']=='model_response_rejected']),3)

    def test_documentation_keeps_last_execution_evidence(self):
        s,_=self.session([support.reply('prepare_task',support.contract()),support.reply('describe_tool',{'name':'list_apps'}),
            support.reply('list_apps',{}),support.reply('describe_tool',{'name':'health_report'}),support.reply('finish',{})])
        self.assertTrue(s.run()['verified'])
        self.assertEqual(s.model.contexts[-1]['history'][-1]['call']['tool'],'list_apps')
        self.assertEqual(s.model.contexts[-1]['policy']['contract'],s.contract)

    def test_catalog_is_static_lru_eviction_does_not_reorder_remaining_documentation(self):
        library=ToolLibrary(capacity=2);catalog=library.catalog()
        library.describe('list_apps');library.describe('get_window_state')
        order=[t['name'] for t in library.active()]
        library.touch('list_apps')
        self.assertEqual([t['name'] for t in library.active()],order)
        d=library.describe('click')
        self.assertEqual(d['evicted_documentation'],['get_window_state'])
        self.assertEqual(library.catalog(),catalog)
        self.assertIn('get_window_state',{t['name'] for t in library.catalog()})
        self.assertFalse(d['action_dispatched']);self.assertFalse(d['references_invalidated'])
        with self.assertRaises(ValueError):library.describe('set_value')

    def test_layout_places_fixed_catalog_and_schema_before_live_observation_and_counters(self):
        one={'response_protocol':{'json_only':True},'tools':[{'name':'click','description':'Click'}],
             'task_request':'Open workspace','response_schema':{'fixed':True},'loaded_tool_documentation':[],
             'policy':{'observed_window_inventory':{'old':True},'hard_boundary':'guest','contract':{'goal':'Open workspace'}},
             'current_observation':{'snapshot_id':'one'},'budget_remaining':100}
        two=copy.deepcopy(one);two['policy']['observed_window_inventory']={'new':True}
        two['current_observation']={'snapshot_id':'two'};two['budget_remaining']=99
        ordered=cache_ordered_context(one);keys=list(ordered)
        self.assertLess(keys.index('response_schema'),keys.index('policy'))
        self.assertLess(keys.index('loaded_tool_documentation'),keys.index('current_observation'))
        self.assertLess(keys.index('current_observation'),keys.index('budget_remaining'))
        raw_one=json.dumps(ordered,ensure_ascii=False).encode();raw_two=json.dumps(cache_ordered_context(two),ensure_ascii=False).encode()
        shared=next((i for i,(a,b) in enumerate(zip(raw_one,raw_two)) if a!=b),min(len(raw_one),len(raw_two)))
        self.assertGreater(shared,raw_one.index(b'"response_schema"'))
        self.assertEqual(cache_ordered_context(ordered),ordered)

    def test_real_http_serialization_keeps_static_prefix_and_preserves_actual_usage(self):
        with patch('acma.p2_deepseek_model.load_api_key',return_value='test-only'):
            model=DeepSeekChatModel()
        response={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'decision':{'tool':'finish','arguments':{}}})}}],
                  'usage':{'prompt_tokens':100,'prompt_cache_hit_tokens':80,'prompt_cache_miss_tokens':20}}
        raw=json.dumps(response).encode();opener=MagicMock();opener.open.side_effect=[io.BytesIO(raw),io.BytesIO(raw)]
        first={'controller':'running','current_observation':{'value':'old'},'tools':[{'name':'list_apps','description':'List apps.'}],
               'response_protocol':{'json_only':True},'observation_guidance':{'rule':'stable'}}
        second=copy.deepcopy(first);second['current_observation']['value']='new'
        with patch('acma.p2_deepseek_model.build_opener',return_value=opener):
            one=model.complete(SESSION_SYSTEM,first,tool_schema());two=model.complete(SESSION_SYSTEM,second,tool_schema())
        payload=json.loads(opener.open.call_args_list[-1].args[0].data)
        context=json.loads(payload['messages'][1]['content'])
        self.assertLess(list(context).index('tools'),list(context).index('current_observation'))
        self.assertLess(list(context).index('response_schema'),list(context).index('current_observation'))
        self.assertEqual(one['usage']['common_prompt_prefix_bytes'],0)
        self.assertGreater(two['usage']['common_prompt_prefix_bytes'],len(SESSION_SYSTEM.encode()))
        self.assertEqual(two['usage']['prompt_cache_hit_tokens'],80)
        self.assertIn('80.0%',cache_usage_caption({'cache_hit_tokens':80,'cache_miss_tokens':20}))


if __name__=='__main__':unittest.main()
