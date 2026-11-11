import base64
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock,patch
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.control import Store,VM_ID,ROOT
from acma.p2 import QueueDispatcher
from acma.p2_desktop_agent import DesktopAgent,tool_definitions,tool_schema,BrowserSearchPolicy
from acma.p2_fixture_policy import FixturePolicy
from acma.p2_local_model import LocalChatModel
from acma.p2_vision import messages
from acma.p2_context import essential_last

TARGET={'pid':1,'window_id':2}


class CapabilityTests(unittest.TestCase):
    def agent(self,policy=None,store=None):
        p=policy or FixturePolicy()
        p.windows[(1,2)]='ACMA Browser Control Test - Edge'
        p.accept('bring_to_front',TARGET,{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        p.bounds[(1,2)]={'x':10,'y':20,'width':500,'height':400}
        return DesktopAgent(None,QueueDispatcher(store) if store else None,p,'unit-agent',lambda e:None)

    def capture(self,a,kind='window'):
        a.capture_records['capture-1']={'kind':kind,'target':(1,2),'width':800,'height':600,'time':time.monotonic(),
                                      'bounds':{(1,2):a.policy.bounds[(1,2)].copy()}}
        a.current_capture={'capture':'capture-1'}

    def test_set_value_absent_and_missing_mouse_tools_present(self):
        names={t['name'] for t in tool_definitions()}
        self.assertNotIn('set_value',names)
        self.assertTrue({'drag','double_click','right_click','move_cursor','get_cursor_position','health_report','hotkey','run_command','command_status','command_cancel'}<=names)
        with self.assertRaises(ValueError):self.agent().check_action('set_value',{**TARGET,'value':'no'})

    def test_pixel_requires_same_fresh_window_capture(self):
        a=self.agent();self.capture(a)
        args={**TARGET,'capture':'capture-1','coordinate_space':'screenshot_pixels','x':50,'y':100}
        a.check_action('click',args)
        a.capture_records['capture-1']['target']=(1,3)
        with self.assertRaises(ValueError):a.check_action('click',args)
        self.capture(a);a.capture_records['capture-1']['time']-=31
        with self.assertRaises(ValueError):a.check_action('click',args)
        self.capture(a);a.invalidate_references()
        with self.assertRaises(ValueError):a.check_action('click',args)

    def test_pixel_bounds_mixed_targets_and_drag_duration(self):
        a=self.agent();self.capture(a)
        for args in ({**TARGET,'capture':'capture-1','x':800,'y':0},
                     {**TARGET,'capture':'capture-1','x':10,'y':10,'element_token':'old'},
                     {**TARGET,'capture':'capture-1','x':10}):
            with self.assertRaises(ValueError):a.check_action('click',args)
        with self.assertRaises(ValueError):a.check_action('drag',{**TARGET,'capture':'capture-1','from_x':1,'from_y':1,'to_x':2,'to_y':2,'duration_ms':2001})

    def test_cursor_requires_desktop_and_captured_authorized_window(self):
        a=self.agent();self.capture(a,'desktop')
        args={**TARGET,'capture':'capture-1','coordinate_space':'screenshot_pixels','x':100,'y':100}
        a.check_action('move_cursor',args)
        with self.assertRaises(ValueError):a.check_action('move_cursor',{**args,'x':700})
        a.policy.bounds[(1,2)]['x']=11
        with self.assertRaises(ValueError):a.check_action('move_cursor',args)

    def test_desktop_drag_requires_screen_capture_and_authorized_endpoints(self):
        a=self.agent();self.capture(a,'desktop')
        args={**TARGET,'capture':'capture-1','coordinate_space':'screenshot_pixels','from_x':100,'from_y':100,'to_x':300,'to_y':100,'duration_ms':900}
        a.check_action('desktop_drag',args)
        with self.assertRaises(ValueError):a.check_action('desktop_drag',{**args,'to_x':700})
        self.capture(a,'window')
        with self.assertRaises(ValueError):a.check_action('desktop_drag',args)
        self.capture(a,'desktop');a.capture_records['capture-1']['time']-=31
        with self.assertRaises(ValueError):a.check_action('desktop_drag',args)

    def test_search_policy_not_widened_by_extra_tools(self):
        policy=BrowserSearchPolicy('test')
        for tool,args in [('drag',{**TARGET,'capture':'none','from_x':1,'from_y':1,'to_x':2,'to_y':2,'duration_ms':500}),
                          ('run_command',{'operation':'write_text','file':'result.txt','text':'test'})]:
            with self.assertRaises(ValueError):policy.validate(tool,args)

    def test_command_path_text_and_foreign_job_guards(self):
        a=self.agent()
        for tool,args in [('run_command',{'operation':'read_text','file':'../private.txt'}),
                          ('run_command',{'operation':'write_text','file':'result.txt','text':'not authorized'}),
                          ('run_command',{'operation':'list_files','script':'Get-Content secret'}),
                          ('command_cancel',{'action_id':'other-agent'})]:
            with self.assertRaises(ValueError):a.check_action(tool,args)

    def test_command_async_own_id_duplicate_write_and_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);store.set_mode('running');a=self.agent(store=store)
            args={'operation':'write_text','file':'result.txt','text':a.policy.query}
            def finished(identifier,deadline):
                store.finish(identifier,'succeeded',{'exit_code':0,'stdout':json.dumps({'exists':True,'content':a.policy.query})})
                return store.get(identifier)
            with patch.object(a.dispatcher,'wait',side_effect=finished):result=a.call('run_command',args,time.time()+10)
            identifier=result['action_id']
            self.assertEqual(store.get(identifier)['state'],'succeeded')
            with self.assertRaises(ValueError):a.call('run_command',args,time.time()+10)
            store.finish(identifier,'succeeded',{'exit_code':0,'stdout':json.dumps({'exists':True,'content':a.policy.query})})
            read=a.call('command_status',{'action_id':identifier},time.time()+10)
            self.assertEqual(read['readback']['content'],a.policy.query)
            self.assertEqual(len(store.recent()),1)

    def test_queued_command_cancel_no_backend_dispatch_and_owner_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);store.set_mode('running');a=self.agent(store=store)
            identifier=a.call('run_command',{'operation':'wait','seconds':10},time.time()+10)['action_id']
            with self.assertRaises(ValueError):store.cancel_command(identifier,'other-agent')
            result=a.call('command_cancel',{'action_id':identifier},time.time()+10)
            self.assertFalse(result['dispatched']);self.assertEqual(store.get(identifier)['state'],'cancelled')
            self.assertIsNone(store.claim())

    def test_running_cancel_is_idempotent_and_does_not_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);store.set_mode('running')
            identifier=store.submit({'vm_id':VM_ID,'kind':'command','script':'Start-Sleep -Seconds 5'},'mine');store.claim()
            store.set_mode('paused')
            for _ in range(2):self.assertEqual(store.cancel_command(identifier,'mine')['state'],'cancel_requested')
            self.assertTrue(store.command_cancel_requested(identifier));self.assertEqual(store.mode(),'paused')
            a=self.agent(store=store);a.session='mine';a.command_jobs[identifier]={'operation':'wait'}
            result=a.call('command_cancel',{'action_id':identifier},time.time()+10)
            self.assertEqual(result['verification']['status'],'unknown')

    def image(self):
        path=ROOT/'runtime/p1-control'/('unit-vision-'+uuid.uuid4().hex+'.png')
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'\x89PNG\r\n\x1a\n'+b'\0'*8+struct.pack('>II',800,600))
        self.addCleanup(lambda:path.unlink(missing_ok=True));return path

    def test_vision_wire_encodes_image_and_context_keeps_metadata_only(self):
        path=self.image();a=self.agent()
        result={'image_path':str(path)};a.record_capture('image-action','get_window_state',TARGET,result)
        context={'current_capture':a.current_capture}
        wire=messages('system',context,[str(path)])
        self.assertEqual(wire[1]['content'][1]['type'],'image_url')
        self.assertTrue(wire[1]['content'][1]['image_url']['url'].startswith('data:image/png;base64,'))
        self.assertNotIn('base64',json.dumps(context));self.assertNotIn(str(path),json.dumps(context))

    def test_vision_arbitrary_file_and_disabled_projector_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'private.png';path.write_bytes(b'\x89PNG\r\n\x1a\n')
            with self.assertRaises(ValueError):messages('system',{},[str(path)])
        model=LocalChatModel('http://127.0.0.1:12345/v1/chat/completions')
        with self.assertRaises(ValueError):model.complete_with_images('system',{},tool_schema(),[str(self.image())])

    def test_local_vision_request_is_multimodal_and_usage_preserved(self):
        opener=MagicMock();opener.open.return_value=io.BytesIO(json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'{"decision":{"tool":"finish","arguments":{}}}'}}],'usage':{'prompt_tokens':900}}).encode())
        with patch('acma.p2_local_model.build_opener',return_value=opener):
            model=LocalChatModel('http://127.0.0.1:12345/v1/chat/completions',vision=True)
            result=model.complete_with_images('system',{},tool_schema(),[str(self.image())])
        self.assertIsInstance(json.loads(opener.open.call_args.args[0].data)['messages'][1]['content'],list)
        self.assertEqual(result['usage']['prompt_tokens'],900)

    def test_visual_oracle_not_in_policy_or_tool_schema(self):
        a=self.agent();a.policy.requirements={'visual_read':True}
        self.assertNotIn(a.policy.visual_expected,json.dumps(a.policy.describe(),ensure_ascii=False))
        self.assertNotIn(a.policy.visual_expected,json.dumps(tool_schema()))
        state={'window_title':'ACMA Browser Control Test - Edge','elements':[{'label':'动作测试区','in_web_content':True}]}
        self.assertFalse(a.policy.verified(state))
        self.capture(a)
        result=a.call('visual_answer',{'value':'蓝色'},time.time()+10)
        self.assertEqual(result['verification']['status'],'confirmed');self.assertTrue(a.policy.verified(state))

    def test_visual_answer_requires_actual_fresh_capture(self):
        a=self.agent()
        with self.assertRaisesRegex(ValueError,'fresh screenshot'):a.call('visual_answer',{'value':'蓝色'},time.time()+10)
        self.capture(a);a.capture_records['capture-1']['time']-=31
        with self.assertRaises(ValueError):a.call('visual_answer',{'value':'蓝色'},time.time()+10)

    def test_post_readback_keeps_cursor_and_fixture_counters_when_pinned(self):
        entry={'call':{'tool':'move_cursor','arguments':{**TARGET,'x':100,'y':100}},
               'result':{'verification':{'status':'confirmed'},'post_readback':{'cursor':{'x':100,'y':100},'events':{'drop':1}}}}
        post=essential_last(entry)['result']['post_readback']
        self.assertEqual(post['cursor'],{'x':100,'y':100});self.assertEqual(post['events']['drop'],1)

    def test_empty_hotkey_is_policy_refusal_not_an_index_error(self):
        with self.assertRaises(ValueError):self.agent().check_action('hotkey',{**TARGET,'keys':[]})

    def test_delta_uses_one_fresh_full_read_without_native_since(self):
        a=self.agent();old={**TARGET,'snapshot_id':'old','window_title':'ACMA Browser Control Test - Edge','elements':[{'role':'Text','label':'before'}]}
        a.remember_read('get_window_state',TARGET,old)
        specs=[]
        class Fake:
            def submit(self,spec,session):specs.append(spec);return 'fresh-read'
            def wait(self,identifier,deadline):return {'state':'succeeded','result':{'snapshot_id':'new','window_title':'ACMA Browser Control Test - Edge','elements':[{'role':'Text','label':'after'}]}}
        a.dispatcher=Fake()
        result=a.call('get_window_state',{**TARGET,'since':'latest'},time.time()+10)
        self.assertEqual(len(specs),1);self.assertNotIn('since',specs[0]['arguments'])
        self.assertEqual(result['delta']['source'],'acma_full_read_diff')
        self.assertEqual(result['delta']['baseline_snapshot'],'old')
        self.assertEqual(result['delta']['added_count'],1)
        self.assertEqual(a.observation['snapshot_id'],'new')
        with self.assertRaises(ValueError):a.check_action('get_window_state',{**TARGET,'since':'unseen-snapshot'})

    def test_text_only_model_cannot_claim_it_saw_capture(self):
        a=self.agent();self.capture(a)
        a.model=type('TextModel',(),{'vision':False})()
        with self.assertRaisesRegex(ValueError,'vision-enabled'):a.check_action('visual_answer',{'value':'蓝色'})

    def test_normalized_coordinates_convert_using_bound_capture_size(self):
        a=self.agent();self.capture(a)
        args={**TARGET,'capture':'capture-1','coordinate_space':'normalized_1000','from_x':250,'from_y':500,'to_x':500,'to_y':800,'duration_ms':800}
        a.check_action('drag',args)
        mapped=a.pixel_arguments(args)
        self.assertEqual((mapped['from_x'],mapped['from_y'],mapped['to_x'],mapped['to_y']),(200,300,400,480))
        self.assertNotIn('coordinate_space',mapped)
        with self.assertRaises(ValueError):a.check_action('drag',{**args,'to_y':1001})


if __name__=='__main__':unittest.main()
