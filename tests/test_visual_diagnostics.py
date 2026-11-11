from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import io
import json
import threading
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.control import VM_ID
from acma.model_session import ModelSession
from acma.p2_feedback import ActionResultError
from test_agent_error_recovery import Decisions
import test_model_session as support


class VisionModel(Decisions):
    vision=True
    def __init__(self,replies):super().__init__(replies);self.images=[]
    def complete_with_images(self,system,context,shape,images):
        self.images.append(images)
        return self.complete(system,context,shape)


class VisualDiagnosticsTests(unittest.TestCase):
    def test_observation_can_finish_while_controller_is_unknown(self):
        from acma.control import Store,Worker
        from acma.p2 import QueueDispatcher
        class Backend:
            def cua(self,tool,args):return {'windows':[]}
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);store.set_mode('unknown');dispatcher=QueueDispatcher(store)
            identifier=dispatcher.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_windows','arguments':{}},'diagnosis')
            def work():time.sleep(.05);Worker(store,Backend()).tick()
            thread=threading.Thread(target=work);thread.start()
            try:self.assertEqual(dispatcher.wait(identifier,time.time()+2)['state'],'succeeded')
            finally:thread.join()
            self.assertEqual(store.mode(),'unknown')

    def test_image_reaches_real_http_request_after_text_and_not_the_json_audit(self):
        from acma.control import ROOT
        from acma.p2_deepseek_model import DeepSeekChatModel
        from acma.p2_desktop_agent import tool_schema
        from unittest.mock import MagicMock
        directory=ROOT/'runtime/p1-control';directory.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            path=Path(temporary)/'capture.png';path.write_bytes(__import__('base64').b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='))
            with patch('acma.p2_deepseek_model.load_api_key',return_value='test-only'):
                model=DeepSeekChatModel(vision=True)
            data={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'decision':{'tool':'finish','arguments':{}}})}}]}
            opener=MagicMock();opener.open.return_value=io.BytesIO(json.dumps(data).encode())
            context={'attached_image':{'kind':'guest_desktop'},'tools':[{'name':'finish'}]}
            with patch('acma.p2_deepseek_model.build_opener',return_value=opener):
                result=model.complete_with_images('system',context,tool_schema(),[str(path)])
            blocks=json.loads(opener.open.call_args.args[0].data)['messages'][1]['content']
            self.assertEqual([b['type'] for b in blocks],['text','image_url','text'])
            self.assertTrue(blocks[1]['image_url']['url'].startswith('data:image/png;base64,'))
            self.assertNotIn('base64',json.dumps(context));self.assertEqual(result['usage']['image_count'],1)

    def test_first_unknown_input_gets_text_only_readonly_turn_without_replay(self):
        c=support.contract();c['apps']=['msedge.exe']
        with tempfile.TemporaryDirectory() as directory:
            store=support.AutoStore(directory)
            model=VisionModel([support.reply('prepare_task',c),support.reply('describe_tool',{'name':'click'}),
                support.reply('click',{'pid':1,'window_id':2,'element_token':'s1:0'}),support.reply('ask_human',{})])
            events=[];session=ModelSession(store,model,events.append);session.send('只操作测试页')
            calls=[]
            def click(agent,tool,args,deadline):
                calls.append(tool)
                spec={'vm_id':VM_ID,'kind':'desktop','tool':tool,'arguments':args}
                identifier=store.submit(spec,session.session)
                result={'effect':'unknown','error':'foreground result ambiguous','diagnostic_snapshot':{
                    'available':True,'image_path':'diagnostic-fixture.png','read_only':True}}
                store.finish(identifier,'unknown',result)
                raise ActionResultError(identifier,'unknown',result,tool,args)
            try:
                with patch('acma.model_session.DesktopAgent.call',click):result=session.run()
                self.assertEqual(result['state'],'needs_review')
                self.assertEqual(calls,['click']);self.assertEqual(store.mode(),'unknown')
                self.assertEqual(model.images,[])
                context=model.contexts[-1]
                self.assertTrue(context['diagnostic_only']);self.assertIsNone(context['attached_image'])
                names={branch['properties']['tool']['enum'][0] for branch in context['response_schema']['properties']['decision']['anyOf']}
                self.assertNotIn('click',names);self.assertNotIn('prepare_task',names);self.assertNotIn('finish',names)
                self.assertIn('ask_human',names)
                self.assertEqual(context['history'][-1]['result']['state'],'unknown')
            finally:
                for f in session.path.iterdir():f.unlink()
                session.path.rmdir()

    def test_execution_failure_escalates_on_second_occurrence_and_reads_do_not_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            session=ModelSession(support.AutoStore(directory),VisionModel([]))
            target={'pid':1,'window_id':2}
            failure={'error':'Pointer validation failed','effect':'refused'}
            try:
                with patch.object(session.dispatcher,'submit',return_value='capture') as submit, patch.object(session.dispatcher,'wait',return_value={'state':'succeeded','result':{'image_path':'second.png'}}):
                    session.diagnostic_snapshot(failure,time.time()+10,'click',target)
                    submit.assert_not_called();self.assertIsNone(session.pending_diagnostic_image)
                    session.diagnostic_snapshot({'elements':[]},time.time()+10,'get_window_state',target)
                    session.diagnostic_snapshot(failure,time.time()+10,'click',target)
                    submit.assert_called_once();self.assertEqual(session.pending_diagnostic_image['image_path'],'second.png')
                    session.pending_diagnostic_image=None
                    session.diagnostic_snapshot({'verification':{'status':'confirmed'}},time.time()+10,'click',target)
                    session.diagnostic_snapshot(failure,time.time()+10,'click',target)
                    self.assertIsNone(session.pending_diagnostic_image);self.assertEqual(session.diagnostic_failure_count,1)
            finally:
                for f in session.path.iterdir():f.unlink()
                session.path.rmdir()

    def test_worker_does_not_capture_first_execution_refusal(self):
        from acma.control import Store,Worker
        class Backend:
            diagnostic_screenshots=True
            def cua(self,*args):raise AssertionError('First refusal must not capture a screenshot')
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);store.set_mode('running');worker=Worker(store,Backend())
            identifier=store.submit({'vm_id':VM_ID,'kind':'desktop','tool':'click','arguments':{'pid':1,'window_id':2,'element_token':'s1:0'}})
            with patch.object(worker,'execute',return_value=('refused',{'effect':'refused','error':'target not visible'})):
                worker.tick()
            self.assertNotIn('diagnostic_snapshot',store.get(identifier)['result'])

    def test_mismatch_does_not_capture_and_different_failures_do_not_accumulate(self):
        with tempfile.TemporaryDirectory() as directory:
            session=ModelSession(support.AutoStore(directory),VisionModel([]))
            try:
                with patch.object(session.dispatcher,'submit') as submit:
                    for _ in range(3):session.diagnostic_snapshot({'verification':{'status':'mismatch'}},time.time()+10,'replace_field',{'pid':1,'window_id':2})
                    session.diagnostic_snapshot({'error':'not active'},time.time()+10,'click',{'pid':1,'window_id':2})
                    session.diagnostic_snapshot({'error':'outside viewport'},time.time()+10,'click',{'pid':1,'window_id':2})
                    session.diagnostic_snapshot({'error':'outside viewport'},time.time()+10,'click',{'pid':1,'window_id':3})
                    submit.assert_not_called();self.assertIsNone(session.pending_diagnostic_image)
            finally:
                for f in session.path.iterdir():f.unlink()
                session.path.rmdir()

    def test_explicit_screenshot_and_verified_window_transition_bypass_failure_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            session=ModelSession(support.AutoStore(directory),VisionModel([]))
            try:
                session.diagnostic_snapshot({'image_path':'explicit.png'},time.time()+10,'get_desktop_state',{})
                self.assertEqual(session.pending_diagnostic_image['image_path'],'explicit.png')
                session.pending_diagnostic_image=None
                session.diagnostic_snapshot({'window_transition':{'status':'verified'},'diagnostic_snapshot':{'available':True,'image_path':'transition.png'}},time.time()+10,'click',{})
                self.assertEqual(session.pending_diagnostic_image['image_path'],'transition.png')
            finally:
                for f in session.path.iterdir():f.unlink()
                session.path.rmdir()
