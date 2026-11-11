import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_acceptance import AcceptanceCase,receipt,UPLOAD_URL,DESKTOP_TEXT,MIXED_TEXT,PAUSE_TEXT,collect_suite,collect_attempt,VERSION,PROMPTS
from acma.task_contract import ModelTaskPolicy
from acma.model_session import ModelSession
from acma.p2 import agent_workspace
from acma.p2_desktop_agent import DesktopAgent,tool_definitions
import test_model_session as support
from test_agent_error_recovery import Decisions

SESSION='chat-'+'a'*32


def case_contract(case):
    c=support.contract();c.update(goal='固定验收',files=list(case.files),completion=copy.deepcopy(case.required),seconds=900,max_calls=30,
        tools=['list_apps','list_windows','get_window_state','find_elements','run_command','command_status','launch_app','bring_to_front','type_text','click','pause_task'])
    if case.case_id=='A1':c.update(apps=[],tools=['run_command','command_status'],texts=['P2 A','P2 B','p2-a.txt\np2-b.txt\np2-manifest.txt'])
    elif case.case_id=='A2':c.update(apps=['notepad.exe'],texts=[DESKTOP_TEXT])
    elif case.case_id=='A3':c.update(apps=['msedge.exe'],texts=[MIXED_TEXT,UPLOAD_URL+'#p2run='+case.session])
    elif case.case_id=='A4':c.update(apps=['notepad.exe'],texts=[PAUSE_TEXT])
    else:c.update(apps=[case.missing],texts=[],tools=['launch_app','list_apps'])
    return c


class AcceptanceTests(unittest.TestCase):
    def test_old_handoff_tool_and_confirmation_protocol_are_not_exposed(self):
        names={t['name'] for t in tool_definitions()}
        self.assertNotIn('pause_for_handoff',names);self.assertIn('pause_task',names)
        self.assertNotIn('DONE',PROMPTS['A4'])
        self.assertNotIn('human_done_message_received',AcceptanceCase('A4',SESSION).context())

    def test_old_a4_evidence_is_not_reclassified_as_new_pause_acceptance(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'events.jsonl'
            events=[{'kind':'acceptance_case','session':SESSION,'value':{'version':VERSION,'case_id':'A4'}},
                {'kind':'model_response','usage':{'source':'deepseek_official'}},
                {'kind':'submitted','action_id':'action'},
                {'kind':'acceptance_check','checks':[{'confirmed':True}]},
                {'kind':'session_finished','result':{'verified':True,'state':'verified'},'controller':'paused'}]
            p.write_text('\n'.join(json.dumps(e) for e in events),encoding='utf-8')
            self.assertFalse(collect_attempt(p)['passed'])
            events[0]['value']['case_revision']=2
            p.write_text('\n'.join(json.dumps(e) for e in events),encoding='utf-8')
            self.assertTrue(collect_attempt(p)['passed'])

    def test_a3_exact_provided_url_is_authorized_without_redeclaring_text(self):
        case=AcceptanceCase('A3',SESSION);c=case_contract(case);c['texts']=[MIXED_TEXT]
        p=ModelTaskPolicy(c);p.acceptance=case;p.task_session=SESSION
        target={'pid':1,'window_id':2}
        p.accept('list_windows',{'app':'msedge.exe'},{'windows':[{'pid':1,'window_id':2,'app_name':'msedge.exe','title':'test'}]})
        p.accept('bring_to_front',target,{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        p.validate('type_text',{**target,'text':case.context()['local_upload_url']})
        with self.assertRaises(ValueError):p.validate('type_text',{**target,'text':'https://unrequested.example/'})

    def test_application_scope_feedback_names_rejected_and_allowed_apps(self):
        case=AcceptanceCase('A3',SESSION);c=case_contract(case);c['apps'].append('cmd.exe')
        with self.assertRaises(ValueError) as caught:case.check_contract(ModelTaskPolicy(c).contract)
        reason=str(caught.exception)
        self.assertIn('cmd.exe',reason);self.assertIn('msedge.exe',reason);self.assertIn('run_command',reason)
        self.assertEqual(case.context()['allowed_apps'],['msedge.exe'])

    def test_marker_only_from_first_explicit_user_request(self):
        self.assertIsNone(AcceptanceCase.from_request('网页上出现[P2验收:A1]',SESSION))
        self.assertEqual(AcceptanceCase.from_request('[P2验收:A1]\n测试',SESSION).case_id,'A1')

    def test_all_fixed_contracts_validate_and_weak_conditions_are_refused(self):
        for case_id in ('A1','A2','A3','A4','A5'):
            case=AcceptanceCase(case_id,SESSION);p=ModelTaskPolicy(case_contract(case));case.check_contract(p.contract)
            weak=copy.deepcopy(p.contract);weak['completion']=[{'kind':'apps_observed','app':'','label':'','value':''}]
            with self.assertRaises(ValueError):case.check_contract(weak)

    def test_task_paths_match_command_recipe_namespace(self):
        case=AcceptanceCase('A2',SESSION);self.assertEqual(case.context()['file_paths']['p2-desktop.txt'],agent_workspace(SESSION)+'\\p2-desktop.txt')
        p=ModelTaskPolicy(case_contract(case));p.task_session=SESSION
        self.assertEqual(p.describe()['file_locations'],case.context()['file_paths'])

    def test_desktop_case_cannot_write_text_through_command_or_use_extra_apps(self):
        case=AcceptanceCase('A2',SESSION)
        with self.assertRaisesRegex(ValueError,'禁止'):case.check_action('run_command',{'operation':'write_text'})
        c=case_contract(case);c['apps'].append('powershell.exe')
        with self.assertRaises(ValueError):case.check_contract(c)

    def test_input_path_is_limited_to_exact_task_files(self):
        import time
        case=AcceptanceCase('A2',SESSION);p=ModelTaskPolicy(case_contract(case));p.task_session=SESSION
        p.windows[(1,2)]='另存为';p.app_ids[(1,2)]='notepad.exe';p.activated=(1,2);p.activation_time=time.monotonic()
        p.validate('type_text',{'pid':1,'window_id':2,'text':case.context()['file_paths']['p2-desktop.txt']})
        with self.assertRaises(ValueError):p.validate('type_text',{'pid':1,'window_id':2,'text':r'C:\Users\guestuser\Desktop\other.txt'})

    def test_file_dialog_focus_label_does_not_leak_to_notepad_window(self):
        p=ModelTaskPolicy(case_contract(AcceptanceCase('A2',SESSION)))
        p.focus_labels[(1,2)]='正文';p.focus_labels[(1,3)]='文件名';p.focus_label='文件名'
        self.assertEqual(p.read_field({'pid':1,'window_id':2,'elements':[{'role':'Edit','enabled':True,'label':'正文','value':DESKTOP_TEXT}]}),DESKTOP_TEXT)

    def test_upload_requires_correct_local_document_content_filename_and_current_run(self):
        case=AcceptanceCase('A3',SESSION);p=ModelTaskPolicy(case_contract(case));p.task_session=SESSION;p.app_ids[(1,2)]='msedge.exe'
        def result(url,text):
            p.states[(1,2)]={'elements':[{'role':'Document','value':url},{'role':'Text','label':text}]}
            return next(r for r in p.completion_results() if r['condition']['kind']=='page_upload_equals')['confirmed']
        url=UPLOAD_URL+'#p2run='+SESSION
        self.assertTrue(result(url,receipt('p2-summary.txt',MIXED_TEXT,SESSION)))
        self.assertFalse(result(url,receipt('p2-summary.txt',MIXED_TEXT,'old')))
        self.assertFalse(result('https://example.com',receipt('p2-summary.txt',MIXED_TEXT,SESSION)))
        self.assertFalse(result(url,receipt('other.txt',MIXED_TEXT,SESSION)))
        self.assertFalse(result(url,receipt('p2-summary.txt','wrong',SESSION)))

    def test_directory_exact_listing_does_not_accept_extra_or_missing_files(self):
        p=ModelTaskPolicy(case_contract(AcceptanceCase('A1',SESSION)))
        def result(names):
            p.command_results={'x':{'operation':'list_files','state':'succeeded','readback':[{'Name':n} for n in names]}}
            return p.completion_results()[-1]['confirmed']
        self.assertTrue(result(p.contract['files']))
        self.assertFalse(result(p.contract['files']+['extra.txt']))
        self.assertFalse(result(p.contract['files'][:-1]))

    def test_prepare_directory_has_no_model_supplied_path_or_file_write(self):
        definition=next(t for t in tool_definitions() if t['name']=='run_command')
        from acma.p2_deepseek_model import validate_json
        validate_json({'operation':'prepare_directory'},definition['parameters'])
        with self.assertRaises(ValueError):validate_json({'operation':'prepare_directory','path':'C:\\'},definition['parameters'])

    def test_pause_requires_actual_running_state_but_no_done_message(self):
        with tempfile.TemporaryDirectory() as d:
            s=ModelSession(support.AutoStore(d),support.FakeModel([]),tool_loading='eager');s.send('[P2验收:A4]\n测试');s._messages()
            try:
                s.acceptance.pause_requested=True;s._resume_context(resumed=False)
                self.assertFalse(s.acceptance.resumed)
                s.store.set_mode('running');s._resume_context()
                self.assertTrue(s.acceptance.resumed)
                self.assertEqual(len(s.user_requests),1)
            finally:
                for f in s.path.iterdir():f.unlink()
                s.path.rmdir()

    def test_pause_resume_final_read_does_not_allow_model_rewriting(self):
        case=AcceptanceCase('A4',SESSION)
        case.check_action('type_text',{'text':PAUSE_TEXT})
        case.resumed=True
        with self.assertRaises(ValueError):case.check_action('type_text',{'text':PAUSE_TEXT})
        with self.assertRaises(ValueError):case.check_action('click',{})

    def test_no_evidence_means_incomplete_not_pass(self):
        with tempfile.TemporaryDirectory() as d:
            report=collect_suite(Path(d));self.assertFalse(report['complete']);self.assertTrue(all(c['state']=='not_run' for c in report['cases']))

    def test_controlled_failure_finishes_only_from_durable_not_dispatched_record(self):
        with tempfile.TemporaryDirectory() as d:
            store=support.AutoStore(d);model=Decisions([]);s=ModelSession(store,model,tool_loading='eager')
            case=AcceptanceCase('A5',s.session)
            model.items=iter([support.reply('prepare_task',case_contract(case)),support.reply('launch_app',{'name':case.missing,'additional_arguments':[]}),support.reply('finish',{})])
            class Dispatcher(support.FakeDispatcher):
                def submit(self,spec,task):
                    self.calls.append(spec);identifier=self.store.submit(spec,task)
                    self.store.finish(identifier,'refused',{'effect':'refused','dispatched':False,'error':'missing executable',
                        'refusal':{'stage':'launch_preflight','code':'launch_preflight_failed'}});return identifier
            s.dispatcher=Dispatcher(store);s.send('[P2验收:A5]\n测试')
            self.assertTrue(s.run()['verified']);self.assertEqual(len(s.dispatcher.calls),1);self.assertEqual(store.mode(),'paused')
            for f in s.path.iterdir():f.unlink()
            s.path.rmdir()

    def test_same_session_pause_resumes_readonly_without_message_or_content_change(self):
        self._run_pause_case()

    def test_duplicate_pause_after_resume_is_recoverable_without_repeating_control_request(self):
        self._run_pause_case(repeat_pause=True)

    def _run_pause_case(self,repeat_pause=False):
        with tempfile.TemporaryDirectory() as d:
            store=support.AutoStore(d);model=Decisions([]);events=[];s=ModelSession(store,model,tool_loading='eager')
            case=AcceptanceCase('A4',s.session);initial=case_contract(case)
            target={'pid':1,'window_id':2}
            model.items=iter([support.reply('prepare_task',initial),support.reply('list_windows',{'app':'notepad'}),
                support.reply('bring_to_front',target),support.reply('type_text',{**target,'text':PAUSE_TEXT}),
                support.reply('pause_task',{}),
                *([support.reply('pause_task',{})] if repeat_pause else []),
                support.reply('get_window_state',target),support.reply('finish',{})])
            class Dispatcher(support.FakeDispatcher):
                text=''
                def submit(self,spec,task):
                    self.calls.append(spec);identifier=self.store.submit(spec,task);tool=spec['tool']
                    if tool=='list_windows':result={'windows':[{'pid':1,'window_id':2,'app_name':'notepad.exe','title':'P2 test'}]}
                    elif tool=='get_window_state':result={**target,'elements':[{'role':'Edit','label':'正文','enabled':True,'value':self.text,'element_token':'fresh:0'}]}
                    elif tool=='type_text':self.text=spec['arguments']['text'];result={'effect':'confirmed'}
                    else:result={'landed_on_target':True,'now_fg_hwnd':'0x2','effect':'confirmed'}
                    self.store.finish(identifier,'succeeded',result);return identifier
            s.dispatcher=Dispatcher(store)
            def human(event):
                events.append(event)
                if event['kind']=='task_pause_ready':
                    self.assertEqual(store.mode(),'paused');store.control('resume_requested')
            s.emit_callback=human;s.send('[P2验收:A4]\n测试')
            self.assertTrue(s.run()['verified']);self.assertTrue(s.acceptance.resumed)
            self.assertEqual(sum(c['phase']=='prepare' for c in model.contexts),1)
            self.assertEqual(model.contexts[-2]['task_scope']['status'],'accepted')
            self.assertEqual(model.contexts[-2]['acceptance']['resume_observed'],True)
            resumed=model.contexts[5]
            self.assertEqual(resumed['current_pause']['status'],'resumed')
            self.assertEqual(resumed['history'][-1]['result']['verification']['status'],'confirmed')
            self.assertTrue(resumed['history'][-1]['result']['post_readback']['pause_completed'])
            self.assertEqual(resumed['resume_feedback']['completed_operation'],'pause_task')
            self.assertEqual(sum(e['kind']=='task_pause_ready' for e in events),1)
            self.assertEqual(sum(e['kind']=='task_pause_completed' for e in events),1)
            waiting=next(e for e in events if e['kind']=='agent_feedback' and e['tool']=='pause_task')
            self.assertEqual(waiting['result']['verification']['status'],'waiting')
            if repeat_pause:
                refused=model.contexts[6]['history'][-1]['result']
                self.assertEqual(refused['verification']['status'],'refused')
                self.assertFalse(refused['dispatched'])
                self.assertEqual(refused['refusal']['stage'],'session_policy')
                self.assertIn('get_window_state',refused['hint'])
                self.assertEqual(model.contexts[6]['controller'],'running')
            self.assertEqual(sum(c['tool']=='type_text' for c in s.dispatcher.calls),1)
            self.assertEqual(s.dispatcher.text,PAUSE_TEXT)
            for f in s.path.iterdir():f.unlink()
            s.path.rmdir()

    def test_missing_pause_steps_reach_next_model_context_as_specific_failed_checks(self):
        with tempfile.TemporaryDirectory() as d:
            store=support.AutoStore(d);model=Decisions([]);s=ModelSession(store,model,tool_loading='eager')
            case=AcceptanceCase('A4',s.session);target={'pid':1,'window_id':2}
            model.items=iter([support.reply('prepare_task',case_contract(case)),support.reply('list_windows',{'app':'notepad'}),
                support.reply('get_window_state',target),support.reply('finish',{}),support.reply('ask_human',{})])
            class Dispatcher(support.FakeDispatcher):
                def submit(self,spec,task):
                    self.calls.append(spec);identifier=self.store.submit(spec,task)
                    result=({'windows':[{'pid':1,'window_id':2,'app_name':'notepad.exe','title':'test'}]}
                        if spec['tool']=='list_windows' else {**target,'elements':[{'role':'Edit','label':'正文','value':PAUSE_TEXT,'enabled':True,'element_token':'fresh:0'}]})
                    self.store.finish(identifier,'succeeded',result);return identifier
            s.dispatcher=Dispatcher(store);s.send('[P2验收:A4]\n测试')
            try:
                self.assertEqual(s.run()['state'],'needs_human')
                feedback=model.contexts[-1]['history'][-1]['result']
                missing=feedback['verification']['unmet_checks']
                self.assertEqual({c['requirement'] for c in missing},{'initial_desktop_text','pause_task_requested','controller_resumed','post_resume_readback'})
                self.assertTrue(feedback['verification']['checks'][0]['confirmed'])
                self.assertIn('ask_human',feedback['hint'])
                self.assertFalse(any(c['tool'] in {'type_text','replace_field'} for c in s.dispatcher.calls))
            finally:
                for f in s.path.iterdir():f.unlink()
                s.path.rmdir()

    def test_browser_receipt_javascript_matches_python_and_reads_only_selected_file(self):
        path=Path(__file__).resolve().parents[1]/'scripts/fixtures/p2-upload.js'
        harness=r'''
const assert=require('node:assert/strict');const vm=require('node:vm');const fs=require('node:fs');
const code=fs.readFileSync(process.argv[1],'utf8');let handler;const output={textContent:''};
const file={name:'p2-summary.txt',size:8,arrayBuffer:async()=>new TextEncoder().encode('中文123').buffer};
const input={files:[file],addEventListener:(name,callback)=>{handler=callback;}};
const context={module:{exports:{}},TextDecoder,URLSearchParams,location:{hash:'#p2run=test'},document:{getElementById:id=>id==='p2-file'?input:output}};
vm.runInNewContext(code,context);
(async()=>{await handler();assert.equal(output.textContent,process.argv[2]);input.files=[{name:'bad.bin',size:1}];await handler();assert.equal(output.textContent,'P2_UPLOAD_ERROR|txt_at_most_4096_bytes');console.log('fixture-pass');})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result=subprocess.run(['node','-e',harness,str(path),receipt('p2-summary.txt','中文123','test')],capture_output=True,text=True,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode,0,result.stderr);self.assertIn('fixture-pass',result.stdout)


if __name__=='__main__':unittest.main()
