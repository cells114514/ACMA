import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.model_session import ModelSession
from acma.viewer import _event_belongs_to_session
from acma.control import Store,GuestBackend,VM_ID
from acma.p2_feedback import ActionResultError
import test_model_session as support

spec=importlib.util.spec_from_file_location('isolated_transport',Path(__file__).resolve().parents[1]/'scripts/cua_remote.py')
remote=importlib.util.module_from_spec(spec);spec.loader.exec_module(remote)


class TaskIsolationTests(unittest.TestCase):
    def session(self,store):
        s=ModelSession(store,support.FakeModel([]),tool_loading='eager');s.request_count=0
        def cleanup():
            for f in s.path.iterdir():f.unlink()
            s.path.rmdir()
        self.addCleanup(cleanup);return s

    def test_new_task_on_same_controller_has_no_previous_goal_memory_or_permission(self):
        with tempfile.TemporaryDirectory() as d:
            store=support.AutoStore(d);old=self.session(store)
            old.send('打开QQ');old._messages();old.memory['summary']='OLD QQ TASK';old.ledger.append({'event_id':1,'old':'QQ'})
            old.contract={'old':'scope'}
            new=self.session(store);new.send('搜索奇麒麟');new._messages();context,_=new.context(True)
            self.assertEqual(context['conversation'],[{'role':'user','content':'搜索奇麒麟'}])
            self.assertEqual(context['working_context']['summary'],'');self.assertEqual(context['retained_evidence'],[])
            self.assertIsNone(context['policy']);self.assertIsNone(context['current_observation'])
            self.assertNotIn('OLD QQ TASK',json.dumps(context))

    def test_same_task_followups_are_kept(self):
        with tempfile.TemporaryDirectory() as d:
            s=self.session(support.AutoStore(d));s.send('搜索奇麒麟');s._messages();s.send('打开第一个百科结果');s._messages()
            c,_=s.context(True)
            self.assertEqual([m['content'] for m in c['conversation']],['搜索奇麒麟','打开第一个百科结果'])
            self.assertEqual(s.user_requests,['搜索奇麒麟','打开第一个百科结果'])

    def test_new_task_api_does_not_accept_implicit_previous_messages(self):
        with tempfile.TemporaryDirectory() as d,self.assertRaises(TypeError):
            ModelSession(support.AutoStore(d),support.FakeModel([]),previous_messages=[{'role':'user','content':'OLD'}],tool_loading='eager')

    def test_late_old_events_cannot_overwrite_new_task_display(self):
        for kind in ('user_message','assistant_message','working_context','task_contract','session_finished'):
            self.assertFalse(_event_belongs_to_session({'kind':kind,'session':'old'},'new'))
            self.assertTrue(_event_belongs_to_session({'kind':kind,'session':'new'},'new'))
        self.assertFalse(_event_belongs_to_session({'kind':'session_setup_error'},'new'))
        self.assertTrue(_event_belongs_to_session({'session':'old'},None))

    def test_recent_actions_are_filtered_by_task_before_limit(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(d);spec={'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{}}
            old=store.submit(spec,'old');new=store.submit(spec,'new')
            self.assertEqual([r['id'] for r in store.recent(1,task_id='old')],[old])
            self.assertEqual([r['id'] for r in store.recent(1,task_id='new')],[new])


class LaunchFailureTests(unittest.TestCase):
    def config(self,d):
        return {'vm_id':VM_ID,'computer':'PINNED-GUEST','user_sid':'S-1-5-21-fake','user':'guestuser','address':'10.41.1.2',
                'ssh_config':str(Path(d)/'config'),'key':str(Path(d)/'key'),'known_hosts':str(Path(d)/'known_hosts')}

    def failure(self,config,request_id):
        return {**{k:config[k] for k in ('vm_id','computer','user_sid')},'request_id':request_id,
                'launch_failure_protocol':'preflight-v1','phase':'launch_preflight','code':'launch_preflight_failed',
                'dispatched':False,'outcome':'rejected_before_dispatch','error':'Executable name not found'}

    def test_pinned_preflight_failure_is_recorded_without_retry_or_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            config=self.config(d)
            def completed(argv,**kwargs):
                payload=json.loads(kwargs['input']);failure=self.failure(config,payload['request_id'])
                return subprocess.CompletedProcess(argv,1,json.dumps(failure),'')
            with patch.object(remote,'ARTIFACTS',Path(d)/'audit'),patch.object(remote,'CONTROLLER_OWNS_INPUT',True),patch.object(remote.subprocess,'run',side_effect=completed) as run:
                r=remote.request(config,'cua','launch_app',{'name':'msedge.exe'})
            self.assertEqual(run.call_count,1);self.assertFalse(r['dispatched'])
            audit=json.loads(next((Path(d)/'audit').glob('*.audit.json')).read_text())
            self.assertEqual(audit['state'],'rejected_before_dispatch')

    def test_missing_identity_or_dispatch_proof_never_becomes_safe_failure(self):
        with tempfile.TemporaryDirectory() as d:
            config=self.config(d)
            for changed in ({'vm_id':'OTHER'},{'computer':'OTHER'},{'user_sid':'OTHER'},{'request_id':'WRONG'},
                            {'dispatched':True},{'dispatched':None},{'phase':'after_dispatch'},{'launch_failure_protocol':None}):
                r=self.failure(config,'id');r.update(changed)
                self.assertFalse(remote.is_launch_preflight_refusal(config,'id',r))
            self.assertFalse(remote.is_launch_preflight_refusal(config,'id',{'request_id':'id','error':'Executable not found'}))

    def test_old_unstructured_failure_stays_unknown_and_is_not_retried(self):
        with tempfile.TemporaryDirectory() as d:
            config=self.config(d)
            def completed(argv,**kwargs):return subprocess.CompletedProcess(argv,1,json.dumps({'request_id':json.loads(kwargs['input'])['request_id'],'error':'Executable not found'}),'')
            with patch.object(remote,'ARTIFACTS',Path(d)/'audit'),patch.object(remote,'CONTROLLER_OWNS_INPUT',True),patch.object(remote.subprocess,'run',side_effect=completed) as run:
                with self.assertRaises(ValueError):remote.request(config,'cua','launch_app',{'name':'msedge.exe'})
                self.assertEqual(run.call_count,1)

    @unittest.skipUnless(sys.platform=='win32','Windows bridge validation')
    def test_guest_marks_only_launch_preflight_failures_as_not_dispatched(self):
        source=(Path(__file__).resolve().parents[1]/'scripts/guest_cua_ssh_entry.ps1').read_text(encoding='utf-8')
        launch=source[source.index('        # The host owns this denylist;'):source.index('        $desktopMove=')]
        catch=source[source.index("    $failure=@{request_id=$requestId;error=$_.Exception.Message;"):]
        catch=catch[:catch.index('    exit 1')]
        setup=r"""
$ErrorActionPreference='Stop'
$requestId='00000000000000000000000000000000';$launchPreflight=$false
$config=@{vm_id='TEST-VM'};$identity=[pscustomobject]@{User=[pscustomobject]@{Value='TEST-SID'}}
$tool='launch_app';$argsObject=[pscustomobject]@{name='msedge.exe';additional_arguments=@()}
$request=[pscustomobject]@{application_policy=[pscustomobject]@{mode='denylist';blocked_apps=@()}}
function Get-Command {param($Name,$CommandType) throw 'Executable name not found'}
"""
        for body,safe in ((launch,True),("throw 'CLI outcome unknown'",False)):
            with tempfile.TemporaryDirectory() as d:
                file=Path(d)/'preflight.ps1';file.write_text(setup+'\ntry {\n'+body+'\n} catch {\n'+catch+'\n}',encoding='utf-8-sig')
                result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-File',str(file)],capture_output=True,text=True,creationflags=subprocess.CREATE_NO_WINDOW,timeout=15)
            self.assertEqual(result.returncode,0,result.stderr);reply=json.loads(result.stdout)
            if safe:
                self.assertIs(reply['dispatched'],False);self.assertEqual(reply['phase'],'launch_preflight')
                self.assertEqual(reply['vm_id'],'TEST-VM');self.assertEqual(reply['user_sid'],'TEST-SID')
            else:self.assertNotIn('dispatched',reply);self.assertEqual(reply['outcome'],'not_confirmed_no_automatic_retry')

    def test_backend_and_model_feedback_keep_preflight_stage_and_guidance(self):
        b=GuestBackend.__new__(GuestBackend);b.request=Mock(return_value={'outcome':'rejected_before_dispatch','dispatched':False,'error':'Executable not found','response_file':'fake'})
        with patch('acma.application_policy.load_policy',return_value={'mode':'denylist','blocked_apps':[]}):
            result=b.cua('launch_app',{'name':'msedge.exe'})
        self.assertEqual(result['effect'],'refused')
        e=ActionResultError('id','refused',result,'launch_app',{'name':'msedge.exe'})
        self.assertEqual(e.feedback['refusal']['stage'],'launch_preflight')
        self.assertIn('list_apps',e.feedback['hint']);self.assertFalse(e.feedback['dispatched'])


if __name__=='__main__':unittest.main()
