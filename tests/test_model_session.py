import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.control import Store
from acma.model_session import ModelSession,clean_display,schema
from acma.task_contract import ModelTaskPolicy,validate_contract
from acma.p2_deepseek_model import validate_json
from acma.p2_deepseek_model import DeepSeekProtocolError, DeepSeekResponseError


def contract():
    return {'goal':'只读列出正在运行的应用','apps':[],'tools':['list_apps'],'texts':[],'files':[],'keys':[],
            'allow_submit':False,'completion':[{'kind':'apps_observed','app':'','label':'','value':''}],'max_calls':5,'seconds':60}


def reply(tool,args,summary='已观察应用',retain=None):
    return {'decision':{'tool':tool,'arguments':args,'message':'只读检查应用状态',
                        'working_context':{'summary':summary,'plan':['观察后结束'],'retain_event_ids':retain or [],'observation':'full'}},'usage':{'prompt_tokens':10,'completion_tokens':5}}


class AutoStore(Store):
    def control(self,mode):
        super().control(mode)
        if mode=='resume_requested':self.set_mode('running')
        elif mode=='pause_requested':self.set_mode('paused')


class FakeDispatcher:
    def __init__(self,store):self.store=store;self.calls=[]
    def mode(self):return self.store.mode()
    def submit(self,spec,task):
        self.calls.append(spec);identifier=self.store.submit(spec,task)
        self.store.finish(identifier,'succeeded',{'apps':[{'name':'Edge','running':True}]})
        return identifier
    def wait(self,identifier,deadline):return self.store.get(identifier)


class FakeModel:
    def __init__(self,replies):self.replies=iter(replies);self.contexts=[];self.callback=None
    def complete(self,system,context,shape):
        self.contexts.append(copy.deepcopy(context));r=next(self.replies);validate_json({'decision':r['decision']},shape)
        if self.callback:self.callback()
        return r


class ModelSessionTests(unittest.TestCase):
    def session(self,replies):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        store=AutoStore(temporary.name);model=FakeModel(replies);events=[]
        session=ModelSession(store,model,events.append,tool_loading='eager');session.dispatcher=FakeDispatcher(store)
        def cleanup():
            for p in session.path.iterdir():p.unlink()
            session.path.rmdir()
        self.addCleanup(cleanup)
        session.send('只读查看应用，不操作界面')
        return session,model,events

    def test_screenshot_survives_document_discovery_then_expires_on_real_tool(self):
        import time
        session,model,events=self.session([reply('prepare_task',contract()),
            reply('describe_tool',{'name':'list_apps'}),reply('list_apps',{}),reply('ask_human',{})])
        session.tool_loading='on_demand'
        model.vision=True;seen=[]
        original=model.complete
        def complete(system,context,shape):
            result=original(system,context,shape)
            if len(model.contexts)==1:
                session.pending_diagnostic_image={'image_path':'test-capture.png','capture':'test','queued_at':time.monotonic()}
            return result
        model.complete=complete
        def vision(system,context,shape,images):
            seen.append((context,images));return complete(system,context,shape)
        model.complete_with_images=vision
        result=session.run()
        self.assertEqual(result['state'],'needs_human',result)
        self.assertEqual(len(seen),2)
        self.assertTrue(all(images==['test-capture.png'] for _,images in seen))
        self.assertIn('age_seconds',seen[1][0]['attached_image'])
        self.assertIsNone(model.contexts[-1]['attached_image'])
        self.assertEqual(len(session.dispatcher.calls),1)

    def test_screenshot_survives_automatic_missing_tool_documentation(self):
        import time
        session,model,events=self.session([]);session.tool_loading='on_demand';model.vision=True
        decisions=iter([reply('prepare_task',contract()),None,reply('ask_human',{})]);pictures=[]
        def complete(system,context,shape):
            model.contexts.append(copy.deepcopy(context));r=next(decisions)
            if r is None:
                raise DeepSeekProtocolError('$.decision.tool: value outside allowed enum',reply('click',{'element_token':'old'}),{})
            if r['decision']['tool']=='prepare_task':
                session.pending_diagnostic_image={'image_path':'test.png','queued_at':time.monotonic()}
            return r
        model.complete=complete
        def vision(system,context,shape,images):
            pictures.append(images);return complete(system,context,shape)
        model.complete_with_images=vision
        result=session.run()
        self.assertEqual(result['state'],'needs_human',result)
        self.assertEqual(pictures,[['test.png'],['test.png']])
        self.assertEqual(session.dispatcher.calls,[])
        self.assertTrue(any(e['kind']=='tool_documentation_required' for e in events))

    def test_model_prepares_scope_and_maintains_next_context(self):
        session,model,events=self.session([reply('prepare_task',contract(),'只需要只读权限'),reply('list_apps',{},'已取得应用清单',[1]),reply('finish',{},'准备结束',[1])])
        result=session.run();self.assertTrue(result['verified']);self.assertEqual(session.store.mode(),'paused')
        self.assertEqual(model.contexts[1]['working_context']['summary'],'只需要只读权限')
        self.assertEqual(model.contexts[2]['retained_evidence'][0]['event_id'],1)
        self.assertEqual(len(session.dispatcher.calls),2) # model read + fresh final read
        self.assertTrue(any(e['kind']=='task_contract' for e in events))
        from acma.task_contract import TOOLS
        self.assertEqual(set(session.contract['tools']),set(TOOLS))

    def test_terminal_response_failure_is_logged_with_metadata_and_never_retried(self):
        session,model,events=self.session([])
        calls=[]
        def fail(*args):
            calls.append(args)
            raise DeepSeekResponseError('output_limit_reached','模型输出达到长度上限',
                {'finish_reason':'length','max_tokens':4096,'usage':{'completion_tokens':4096}})
        model.complete=fail
        result=session.run()
        self.assertEqual(len(calls),1);self.assertEqual(session.dispatcher.calls,[])
        self.assertEqual(result['state'],'error');self.assertEqual(session.store.mode(),'paused')
        failed=[e for e in events if e['kind']=='model_response_failed']
        self.assertEqual(len(failed),1);self.assertEqual(failed[0]['diagnostic']['finish_reason'],'length')
        self.assertEqual(result['diagnostic'],failed[0]['diagnostic'])
        self.assertFalse(failed[0]['action_dispatched'])
        self.assertFalse(any(e['kind']=='model_response_rejected' for e in events))

    def test_invalid_model_scope_never_dispatches(self):
        bad=contract();bad['completion']=[]
        session,model,events=self.session([reply('prepare_task',bad),reply('ask_human',{})])
        result=session.run();self.assertEqual(result['state'],'needs_human');self.assertEqual(session.dispatcher.calls,[])
        self.assertTrue(any(e['kind']=='preparation_refused' for e in events))

    def test_cancellation_during_model_request_does_not_dispatch(self):
        session,model,events=self.session([reply('prepare_task',contract())]);model.callback=session.cancel
        result=session.run();self.assertFalse(result['verified']);self.assertEqual(session.dispatcher.calls,[])

    def test_pause_and_resume_during_request_discards_old_decision(self):
        session,model,events=self.session([reply('prepare_task',contract()),reply('prepare_task',contract()),reply('list_apps',{}),reply('finish',{})])
        def interrupt_once():
            model.callback=None;session.store.control('pause_requested');session.store.control('resume_requested')
        model.callback=interrupt_once;result=session.run()
        self.assertTrue(result['verified']);self.assertEqual(len(model.contexts),4)
        self.assertTrue(any(e['kind']=='decision_discarded' for e in events))

    def test_pause_after_scope_acceptance_discards_decision_without_repreparing(self):
        session,model,events=self.session([reply('prepare_task',contract()),reply('list_apps',{}),reply('list_apps',{}),reply('finish',{})])
        def interrupt_once():
            if len(model.contexts)==2:
                session.agent.policy.activated=(1,2)
                session.pending_diagnostic_image={'image_path':'stale-before-pause.png','queued_at':0}
                session.store.control('pause_requested');session.store.control('resume_requested')
        model.callback=interrupt_once
        self.assertTrue(session.run()['verified'])
        self.assertEqual(model.contexts[2]['task_scope']['status'],'accepted')
        self.assertEqual(model.contexts[2]['resume_feedback']['status'],'observation_required')
        self.assertEqual(sum(e['kind']=='task_contract' for e in events),1)
        self.assertEqual(len(session.dispatcher.calls),2)
        self.assertIsNone(session.agent.policy.activated)
        self.assertIsNone(session.pending_diagnostic_image)

    def test_app_summary_preserves_running_and_installed_distinction(self):
        from acma.p2_context import summarize
        result=summarize({'call':{'tool':'list_apps','arguments':{}},'result':{'apps':[{'name':'Edge','pid':12,'running':True},{'name':'QQ','pid':0,'running':False}]}})
        self.assertTrue(result['result']['apps'][0]['running']);self.assertFalse(result['result']['apps'][1]['running'])

    def test_no_unobserved_window_or_unlisted_text_input(self):
        c=contract();c.update(apps=['notepad.exe'],tools=['list_apps','type_text','bring_to_front','get_window_state','list_windows'],texts=['allowed'],keys=['a'])
        policy=ModelTaskPolicy(c)
        with self.assertRaises(ValueError):policy.validate('type_text',{'pid':1,'window_id':2,'text':'allowed'})
        policy.accept('list_windows',{}, {'windows':[{'pid':1,'window_id':2,'app_name':'notepad.exe','title':'无标题'}]})
        policy.accept('bring_to_front',{'pid':1,'window_id':2},{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        policy.validate('type_text',{'pid':1,'window_id':2,'text':'allowed'})
        with self.assertRaises(ValueError):policy.validate('type_text',{'pid':1,'window_id':2,'text':'other'})
        with self.assertRaises(ValueError):policy.validate('press_key',{'pid':1,'window_id':2,'key':'enter','modifiers':[]})

    def test_hard_limits_and_file_escape_rejected(self):
        for changes in [{'seconds':901},{'max_calls':41},{'files':['../result.txt']},{'completion':[]}]:
            with self.assertRaises(ValueError):validate_contract({**contract(),**changes})

    def test_completion_cannot_omit_required_read_capability(self):
        c=contract();c['completion']=[{'kind':'field_equals','app':'notepad.exe','label':'文本编辑器','value':'hello'}];c['apps']=['notepad.exe']
        self.assertIn('get_window_state',validate_contract(c)['tools'])
        self.assertIn('list_windows',validate_contract(c)['tools'])

    def test_file_write_echo_does_not_satisfy_independent_read(self):
        c=contract();c.update(tools=['run_command','command_status'],texts=['hello'],files=['result.txt'],completion=[{'kind':'file_equals','app':'','label':'result.txt','value':'hello'}])
        p=ModelTaskPolicy(c);p.command_results['write']={'operation':'write_text','file':'result.txt','state':'succeeded','readback':{'content':'hello'}}
        self.assertFalse(p.verified({}));p.command_results['read']={**p.command_results['write'],'operation':'read_text'};self.assertTrue(p.verified({}))

    def test_generic_field_readback_is_not_test_page_label_dependent(self):
        p=ModelTaskPolicy(contract());p.focus_label='文本编辑器'
        from acma.p2_feedback import field_value
        self.assertEqual(field_value(p,{'elements':[{'role':'Edit','enabled':True,'label':'文本编辑器','value':'hello'}]}),'hello')

    def test_unnamed_field_completion_requires_unique_readable_editor(self):
        c=contract();c.update(apps=['notepad.exe'],tools=['get_window_state','list_windows'],completion=[{'kind':'field_equals','app':'notepad.exe','label':'','value':'hello'}])
        p=ModelTaskPolicy(c);p.app_ids[(1,2)]='notepad.exe'
        p.states[(1,2)]={'elements':[{'role':'Edit','enabled':True,'label':'正文','value':'hello'}]}
        self.assertTrue(p.verified({}))
        p.states[(1,2)]['elements'].append({'role':'Edit','enabled':True,'label':'搜索','value':'hello'})
        self.assertFalse(p.verified({}))

    def test_notepad_empty_launch_arguments_fit_existing_bridge_contract(self):
        from acma.p2_desktop_agent import DesktopAgent
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup);store=AutoStore(temporary.name);store.set_mode('running')
        c=contract();c.update(apps=['notepad.exe'],tools=['list_apps','launch_app'])
        d=FakeDispatcher(store);a=DesktopAgent(None,d,ModelTaskPolicy(c),'unit',lambda e:None)
        a._call_once('launch_app',{'name':r'C:\Windows\System32\notepad.exe','additional_arguments':[]},__import__('time').time()+10)
        self.assertNotIn('additional_arguments',d.calls[0]['arguments'])

    def test_trace_redacts_credentials_and_embedded_images(self):
        value={'Authorization':'secret','nested':{'api_key':'key'},'screenshot_b64':'bytes','body':{'goal':'公开内容'}}
        self.assertNotIn('secret',json.dumps(clean_display(value)));self.assertEqual(clean_display(value)['body'],value['body'])

    def test_tool_schema_failure_identifies_the_argument_path(self):
        from acma.p2_desktop_agent import tool_definitions
        bad=reply('list_windows',{})
        with self.assertRaisesRegex(ValueError,r'\$\.decision\.arguments: missing fields app'):
            validate_json({'decision':bad['decision']},schema(tool_definitions()))

    def test_invalid_response_is_corrected_without_replaying_a_tool(self):
        session,model,events=self.session([reply('prepare_task',contract()),reply('list_apps',{}),reply('list_apps',{}),reply('finish',{})])
        original=model.complete;calls=[0]
        def complete(system,context,shape):
            calls[0]+=1
            if calls[0]==2:
                next(model.replies)
                raise DeepSeekProtocolError('$.decision: missing fields working_context',{'decision':{'tool':'list_apps','arguments':{}}},{'prompt_tokens':20})
            return original(system,context,shape)
        model.complete=complete
        self.assertTrue(session.run()['verified']);self.assertEqual(len(session.dispatcher.calls),2)
        self.assertTrue(any(e['kind']=='model_response_rejected' and e['action_dispatched'] is False for e in events))
        self.assertIsNotNone(model.contexts[1]['protocol_feedback'])

    def test_three_invalid_responses_stop_without_any_desktop_action(self):
        session,model,events=self.session([])
        def invalid(*args):raise DeepSeekProtocolError('$.decision: missing fields tool',{'decision':{}},{})
        model.complete=invalid
        self.assertEqual(session.run()['state'],'protocol_error');self.assertEqual(session.dispatcher.calls,[])
        self.assertEqual(len([e for e in events if e['kind']=='model_response_rejected']),3)

    def test_transport_failure_is_not_a_format_correction_retry(self):
        session,model,events=self.session([]);calls=[0]
        def failure(*args):calls[0]+=1;raise RuntimeError('transport timeout; no retry')
        model.complete=failure
        self.assertEqual(session.run()['state'],'error');self.assertEqual(calls[0],1)
        self.assertEqual(session.dispatcher.calls,[])

    def test_session_prompt_does_not_contain_legacy_response_example(self):
        from acma.model_session import SESSION_SYSTEM
        self.assertNotIn('返回JSON：{"decision":{"tool":"工具名","arguments":{}}}',SESSION_SYSTEM)


if __name__=='__main__':unittest.main()
