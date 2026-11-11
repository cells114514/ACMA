import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.task_contract import ModelTaskPolicy,completion_requirements,validate_contract
from acma.model_session import ModelSession,RequestSettings
from acma.p2_context import summarize
from acma.p2_deepseek_model import DeepSeekChatModel
from acma.p2_desktop_agent import tool_schema,tool_definitions
from test_model_session import AutoStore,FakeModel,FakeDispatcher,reply,contract


def geometry_contract():
    c=contract();c.update(apps=['explorer.exe'],tools=['list_windows','get_window_state'],
        completion=[{'kind':'element_geometry','app':'explorer.exe','label':'Microsoft Edge','value':''}])
    return c


def window(pid=10,hwnd=20,app='explorer.exe'):
    return {'pid':pid,'window_id':hwnd,'app_name':app,'title':'Program Manager','bounds':{'x':0,'y':0,'width':1920,'height':1080}}


class ObservationContractTests(unittest.TestCase):
    def policy(self):
        p=ModelTaskPolicy(geometry_contract());p.accept('list_windows',{'app':''},{'windows':[window()]});return p

    def test_explicit_geometry_goal_cannot_use_apps_observed(self):
        requirements=completion_requirements(['只读找到 Microsoft Edge，报告名称、位置和尺寸。不要移动位置和改变大小。'])
        self.assertTrue(requirements['element_geometry_required'])
        with self.assertRaisesRegex(ValueError,'element_geometry'):validate_contract(contract(),requirements)
        validate_contract(geometry_contract(),requirements)

    def test_negative_geometry_instruction_is_not_a_report_requirement(self):
        self.assertFalse(completion_requirements(['只读列出应用，不要改变位置和尺寸'])['element_geometry_required'])
        self.assertFalse(completion_requirements(['查看应用名称'])['element_geometry_required'])

    def test_geometry_requires_unique_exact_label_and_valid_frame(self):
        p=self.policy()
        valid={'label':'Microsoft Edge','frame':{'x':0,'y':302,'w':78,'h':89}}
        def observe(elements):
            p.accept('get_window_state',{'pid':10,'window_id':20},{'elements':elements,'snapshot_id':'new'})
            return p.completion_results()[0]
        result=observe([valid]);self.assertTrue(result['confirmed'])
        self.assertEqual(result['evidence'][0]['frame'],valid['frame'])
        for elements in ([valid,valid],[{**valid,'label':'Microsoft Edge Other'}],
                         [{**valid,'frame':{'x':0,'y':0,'w':0,'h':10}}],
                         [{**valid,'frame':{'x':True,'y':0,'w':10,'h':10}}],
                         [{**valid,'frame':{'x':float('nan'),'y':0,'w':10,'h':10}}],
                         [{**valid,'frame':{'x':0}}]):
            self.assertFalse(observe(elements)['confirmed'])

    def test_inventory_replaces_only_queried_scope_and_rejects_removed_ids(self):
        p=self.policy();p.accept('list_windows',{'app':'notepad'},{'windows':[window(11,21,'notepad.exe')]})
        self.assertEqual(len(p.describe()['observed_window_inventory']),2)
        p.accept('list_windows',{'app':'notepad.exe'},{'windows':[]})
        self.assertEqual(set(p.observed_windows),{(10,20)})
        p.accept('list_windows',{'app':''},{'windows':[]})
        self.assertFalse(p.windows)
        with self.assertRaisesRegex(ValueError,'inventory'):p.validate('get_window_state',{'pid':10,'window_id':20})

    def test_inventory_is_pinned_even_when_observation_and_retained_history_are_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            session=ModelSession(AutoStore(directory),FakeModel([]),tool_loading='eager')
            from types import SimpleNamespace
            session.agent=SimpleNamespace(policy=self.policy(),available_tools=lambda:[],current_capture=None,
                current_operation=None,pending_input={},history=[],observation=None,focus={})
            session.memory['observation']='none';session.request_count=0
            context,_=session.context(False)
            self.assertEqual(context['policy']['observed_window_inventory'][0]['window_id'],20)
            session.path.rmdir()

    def test_screenshot_tool_and_summary_explain_missing_uia(self):
        description=next(t['description'] for t in tool_definitions() if t['name']=='get_desktop_state')
        self.assertIn('不返回图标或UIA元素',description)
        item=summarize({'call':{'tool':'get_desktop_state','arguments':{}},'result':{'capabilities':{'uia_elements':False},'hint':'Use list_windows'}})
        self.assertFalse(item['result']['capabilities']['uia_elements'])

    def test_finish_geometry_performs_independent_window_read(self):
        with tempfile.TemporaryDirectory() as directory:
            store=AutoStore(directory);session=ModelSession(store,FakeModel([]),tool_loading='eager')
            from types import SimpleNamespace
            p=self.policy();calls=[]
            def call(tool,args,deadline):
                calls.append(tool)
                if tool=='list_windows':
                    result={'windows':[window()]};p.accept(tool,args,result);return result
                result={'elements':[{'label':'Microsoft Edge','frame':{'x':0,'y':302,'w':78,'h':89}}]}
                p.accept(tool,args,result);return result
            session.agent=SimpleNamespace(policy=p,call=call)
            self.assertTrue(session.verify_completion(9999999999))
            self.assertEqual(calls,['list_windows','get_window_state'])
            for f in session.path.iterdir():f.unlink()
            session.path.rmdir()


class RequestSettingsTests(unittest.TestCase):
    def test_settings_are_applied_again_at_next_model_request(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=RequestSettings();model=FakeModel([reply('prepare_task',contract()),reply('list_apps',{}),reply('finish',{})])
            applied=[];model.configure_request_options=lambda **options:applied.append(options)
            def change():settings.update(True,'max');model.callback=None
            model.callback=change
            session=ModelSession(AutoStore(directory),model,request_settings=settings,tool_loading='eager');session.dispatcher=FakeDispatcher(session.store)
            session.send('只读列出应用');self.assertTrue(session.run()['verified'])
            self.assertEqual(applied[0]['reasoning_effort'],'none')
            self.assertEqual(applied[1]['reasoning_effort'],'max')
            self.assertEqual(model.contexts[1]['request_settings'],applied[1])
            for f in session.path.iterdir():f.unlink()
            session.path.rmdir()

    def test_real_api_payload_uses_strength_and_records_inflight_snapshot(self):
        with patch('acma.p2_deepseek_model.load_api_key',return_value='fake'):
            model=DeepSeekChatModel(thinking='enabled',reasoning_effort='low')
        data={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'decision':{'tool':'finish','arguments':{}}})}}]}
        opener=MagicMock()
        def opened(*args,**kwargs):
            model.configure_request_options('enabled','max')
            return io.BytesIO(json.dumps(data).encode())
        opener.open.side_effect=opened
        with patch('acma.p2_deepseek_model.build_opener',return_value=opener):result=model.complete('test',{},tool_schema())
        self.assertEqual(json.loads(opener.open.call_args.args[0].data)['reasoning_effort'],'low')
        self.assertEqual(result['usage']['reasoning_effort'],'low')
        self.assertEqual(model.reasoning_effort,'max')


if __name__=='__main__':unittest.main()
