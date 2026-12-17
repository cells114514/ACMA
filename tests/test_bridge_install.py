import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from acma import bridge_install as bi,vm_binding as vm


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.installer=bi.Installer(self.root/'install')
        self.installer.directory.mkdir();self.binding={**vm.current(),'connection_directory':str(self.root/'connection')}
        Path(self.binding['connection_directory']).mkdir()
    def status(self,state='waiting_guest'):
        self.installer.update(id='a'*32,state=state,steps=[],binding_revision=vm.revision(self.binding))
    def test_restart_is_unknown_and_never_replays_install(self):
        self.status()
        self.assertEqual(self.installer.status()['state'],'unknown')
        with patch.object(bi.threading,'Thread') as thread,patch.object(vm,'current',return_value=self.binding):
            self.installer.check();self.assertEqual(thread.call_args.kwargs['target'],self.installer.observe)
            self.assertEqual(thread.call_args.kwargs['args'],(self.binding,'a'*32))
    def test_unknown_preserves_specific_failure_reason(self):
        self.status('unknown');self.installer.update(message='specific guest permission error')
        self.assertEqual(self.installer.status()['message'],'specific guest permission error')
    def test_old_protocol_refusal_requires_exact_correlated_dispatch_audit(self):
        self.status('unknown');request_id='b'*32
        reply={'request_id':request_id,'error':'Operation not allowed','outcome':'not_confirmed_no_automatic_retry'}
        self.installer.update(mode='update',command_id=None,message='SSH/guest exit 1:  '+json.dumps(reply)+'\n')
        with patch.object(bi,'ROOT',self.root):
            self.assertEqual(self.installer.status()['state'],'unknown')
            folder=self.root/'artifacts/p1/connection';folder.mkdir(parents=True)
            p=folder/(request_id+'.audit.json')
            p.write_text(json.dumps({'request_id':request_id,'operation':'command_start','state':'failed_or_unknown_no_retry'}))
            self.assertEqual(self.installer.status()['state'],'unknown')
            p.write_text(json.dumps({'request_id':request_id,'operation':'maintenance_start','state':'failed_or_unknown_no_retry'}))
            result=self.installer.status();self.assertEqual(result['state'],'failed');self.assertTrue(result['preflight_refused'])
        self.assertEqual(json.loads((self.installer.directory/'last.json').read_text())['state'],'unknown')
    def test_host_staging_bootstraps_only_the_registered_entry_for_updates(self):
        import os,subprocess
        if os.name!='nt':self.skipTest('Windows PowerShell contract')
        source=(bi.ROOT/'scripts/host_bridge_install.ps1').read_text(encoding='utf-8')
        body=source.split('$changed=-not $service.Enabled',1)[1].split('@{installer=$installer;',1)[0]
        body='$changed=-not $service.Enabled'+body
        stage=self.root/'package';stage.mkdir()
        for name in ('ssh-entry.ps1','command-worker.ps1'):(stage/name).write_text('fixture')
        script=self.root/'staging-test.ps1'
        harness=r'''
param([string]$StageDirectory,[string]$IsUpdate)
$ErrorActionPreference='Stop';$script:destinations=@()
$setup=@{update=($IsUpdate -eq 'yes')};$service=@{Enabled=$true};$vm='fixture';$destination='C:\ProgramData\fixture'
function Copy-VMFile {param($VM,$FileSource,$SourcePath,$DestinationPath,[switch]$CreateFullPath,[switch]$Force);$script:destinations+=$DestinationPath}
function Enable-VMIntegrationService {throw 'unexpected mutation'}
function Disable-VMIntegrationService {throw 'unexpected mutation'}
'''
        script.write_text(harness+body+'\nConvertTo-Json -InputObject @($script:destinations) -Compress',encoding='utf-8')
        ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
        for mode in ('yes','no'):
            result=subprocess.run([str(ps),'-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',str(script),str(stage),mode],capture_output=True,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
            paths=json.loads(result.stdout.decode('utf-8-sig'))
            active=r'C:\Program Files\ACMA\transport\ssh-entry.ps1'
            self.assertEqual(active in paths,mode=='yes')
            self.assertNotIn(r'C:\Program Files\ACMA\transport\command-worker.ps1',paths)
    def test_update_guard_distinguishes_idle_process_from_active_installation(self):
        import os,subprocess
        if os.name!='nt':self.skipTest('Windows PowerShell contract')
        ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
        script=self.root/'update-guard-test.ps1'
        harness=r'''
param([string]$Source)
$ErrorActionPreference='Stop';$e=$null;$ast=[System.Management.Automation.Language.Parser]::ParseFile($Source,[ref]$null,[ref]$e)
if($e){throw 'parse error'}
$f=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-AcmaUpdateState'},$true)
Invoke-Expression $f.Extent.Text
function New-Object {
 if($script:mode -in 'unavailable','disabled-com-error'){throw 'WUA unavailable'}
 if($script:mode -eq 'missing' -or $script:mode -like 'disabled*'){return [pscustomobject]@{IsBusy=$null}}
 [pscustomobject]@{IsBusy=($script:mode -eq 'busy')}
}
function Get-CimInstance {
 $start=if($script:mode -like 'disabled*'){'Disabled'}else{'Manual'}
 $state=if($script:mode -eq 'disabled-running'){'Running'}else{'Stopped'}
 [pscustomobject]@{StartMode=$start;State=$state}
}
function Start-Sleep {param($Seconds)}
function Get-Process {param($Name,$ErrorAction)
 if($script:mode -in 'servicing','disabled-servicing'){$script:reads++;[pscustomobject]@{ProcessName='TiWorker';Id=12;CPU=[double]$script:reads}}
 elseif($script:mode -in 'setup','disabled-setup'){[pscustomobject]@{ProcessName='SetupHost';Id=13;CPU=0}}
 else{[pscustomobject]@{ProcessName='MoUsoCoreWorker';Id=11;CPU=0}}
}
foreach($m in 'idle','busy','servicing','setup'){
 $script:mode=$m;$script:reads=0;$r=Get-AcmaUpdateState
 if($r.active -ne ($m -ne 'idle')){throw ('Incorrect update classification: '+$m)}
}
foreach($m in 'disabled','disabled-com-error','disabled-servicing','disabled-setup'){
 $script:mode=$m
 $r=Get-AcmaUpdateState
 if(-not $r.service_disabled_and_stopped -or $r.active -ne ($m -in 'disabled-servicing','disabled-setup')){throw $m}
}
foreach($m in 'missing','unavailable','disabled-running'){
 $script:mode=$m
 $refused=$false
 try{Get-AcmaUpdateState|Out-Null}catch{$refused=$true}
 if(-not $refused){throw 'Unavailable WUA must defer installation'}
}
'update checks passed; all OS calls mocked'
'''
        script.write_text(harness,encoding='utf-8')
        for filename in ('guest_bridge_install.ps1', 'guest_network_auto.ps1'):
            with self.subTest(filename=filename):
                result = subprocess.run(
                    [str(ps), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                     '-File', str(script), str(bi.ROOT / 'scripts' / filename)],
                    capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
    def test_busy_and_changed_binding_reject_before_dispatch(self):
        self.status()
        with patch.object(vm,'inventory') as inventory,self.assertRaisesRegex(ValueError,'已有部署'):self.installer.start(self.binding,'old')
        inventory.assert_not_called()
        self.installer.update(state='failed')
        with patch.object(vm,'status',return_value={'revision':'new','saved':self.binding,'active':self.binding}),self.assertRaisesRegex(ValueError,'保存'):self.installer.start(self.binding,'old')
    def setup_verification(self):
        stage=self.root/'stage';stage.mkdir()
        files={name:name+'-digest' for name in ('ssh-entry.ps1','command-worker.ps1','command-runner.cs')}
        (stage/'setup.json').write_text(json.dumps({'files':files}))
        report={'id':'a'*32,'completed':True,'vm_id':self.binding['vm_id'],'computer':self.binding['guest_computer'],'user':self.binding['guest_user'],
                'user_sid':'S-1-5-21-111111111-222222222-333333333-1001','files':files,'driver_sha256':bi.DRIVER_SHA,
                'address':'192.168.56.10','host_address':'192.168.56.1','host_key':'ssh-ed25519 AAAAexamplePUBLICkey'}
        backend=Mock()
        def request(config,op,**kwargs):
            if op=='health':return {'exit_code':0,'daemon_processes':[{'SessionId':1}]}
            if op=='command_capabilities':return {'exit_code':0,'command_api_version':2}
            if op=='cua':return {'exit_code':0,'stdout':'{"width":1920,"height":1080}'}
            if op=='command_status':return {'command':{'state':'succeeded','exit_code':0,'stdout':'ACMA-BRIDGE-OK\r\n'}}
            return {'exit_code':0}
        backend.remote.request.side_effect=request
        return stage,report,backend
    def test_verification_executes_one_probe_and_only_then_publishes_trust(self):
        stage,report,backend=self.setup_verification()
        with patch('acma.control.GuestBackend',return_value=backend):
            self.installer.verify(self.binding,stage,report)
            self.installer.verify(self.binding,stage,report)
        self.assertEqual(sum(c.args[1]=='command_start' for c in backend.remote.request.call_args_list),1)
        saved=json.loads((Path(self.binding['connection_directory'])/'connection.json').read_text())
        self.assertEqual(saved['vm_id'],self.binding['vm_id'])
        self.assertEqual(Path(saved['known_hosts']).parent,Path(self.binding['connection_directory']))
    def test_bad_identity_or_hash_stops_before_ssh(self):
        stage,report,backend=self.setup_verification()
        for change in ({'vm_id':'wrong'},{'files':{}},{'address':report['host_address']}):
            with patch('acma.control.GuestBackend',return_value=backend),self.assertRaises(ValueError):self.installer.verify(self.binding,stage,{**report,**change})
        backend.remote.request.assert_not_called()
        self.assertFalse((Path(self.binding['connection_directory'])/'connection.json').exists())
    def test_desktop_failure_does_not_publish_trust_or_start_probe(self):
        stage,report,backend=self.setup_verification()
        backend.remote.request.side_effect=lambda c,op,**kw: {'exit_code':1} if op=='health' else {'exit_code':0,'command_api_version':2}
        with patch('acma.control.GuestBackend',return_value=backend),self.assertRaisesRegex(ValueError,'桌面'):self.installer.verify(self.binding,stage,report)
        directory=Path(self.binding['connection_directory'])
        self.assertFalse((directory/'connection.json').exists());self.assertFalse((directory/'known_hosts').exists())
        self.assertFalse((stage/'command-probe.json').exists())
    def test_pinned_host_identity_never_changes(self):
        stage,report,backend=self.setup_verification()
        config=Path(self.binding['connection_directory'])/'connection.json'
        original=json.dumps({'host_key':'ssh-ed25519 DIFFERENT','user_sid':report['user_sid']});config.write_text(original)
        with patch('acma.control.GuestBackend',return_value=backend),self.assertRaisesRegex(ValueError,'固定SSH'):self.installer.verify(self.binding,stage,report)
        self.assertEqual(config.read_text(),original);backend.remote.request.assert_not_called()
    def test_installer_failure_receipt_is_not_success_or_repeated(self):
        self.status()
        with patch.object(bi,'host',return_value={'report':{'id':'a'*32,'completed':False,'error':'Windows update active'}}) as host,patch.object(self.installer,'verify') as verify:
            self.installer.observe(self.binding,'a'*32)
        self.assertEqual(self.installer.status()['state'],'failed');verify.assert_not_called();host.assert_called_once()
    def test_failed_publisher_recovers_original_journal_without_install_replay(self):
        self.status();self.installer.update(command_id='a'*32)
        backend=Mock();backend.request.return_value={'command':{'state':'failed','stderr':'KVP denied'}}
        report={'id':'a'*32,'completed':False,'error':'Run guest installer as administrator'}
        with patch.object(bi,'host',return_value={'report':None}),patch('acma.control.GuestBackend',return_value=backend),patch.object(self.installer,'read_journal',return_value=report) as read:
            self.installer.observe(self.binding,'a'*32)
        self.assertEqual(self.installer.status()['state'],'failed');self.assertEqual(self.installer.status()['message'],report['error'])
        read.assert_called_once();self.assertEqual([c.args[0] for c in backend.request.call_args_list],['command_status'])
    def test_verification_failure_keeps_completed_install_evidence(self):
        self.status();report={'id':'a'*32,'completed':True}
        with patch.object(bi,'host',return_value={'report':report}),patch.object(self.installer,'verify',side_effect=ValueError('worker cannot read script')):
            self.installer.observe(self.binding,'a'*32)
        result=self.installer.status()
        self.assertEqual(result['state'],'unknown');self.assertEqual(result['report'],report)
        self.assertEqual(result['message'],'worker cannot read script')
    def test_new_update_after_proven_completed_install_uses_a_new_id(self):
        self.status('unknown');self.installer.update(report={'completed':True})
        saved={'revision':'matching','active':self.binding,'saved':self.binding,'ssh_material_present':True}
        with patch.object(vm,'status',return_value=saved),patch.object(vm,'inventory',return_value=[{'id':self.binding['vm_id'],'name':self.binding['vm_name'],'state':'Running'}]),patch.object(bi,'administrator',return_value=True),patch.object(bi.threading,'Thread'):
            result=self.installer.start(self.binding,'matching')
        self.assertNotEqual(result['id'],'a'*32);self.assertIsNone(result['report'])


class InstallAPITests(unittest.TestCase):
    def test_install_is_local_authenticated_idle_and_blocks_tasks_and_binding_changes(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console,create_app
        from acma.conversation import ConversationStore
        from acma.control import Store
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);console=Console(ConversationStore(root/'history'),Store(root/'queue'))
            body={'binding':vm.current(),'expected_revision':vm.status()['revision']}
            with TestClient(create_app(console,start_worker=False)) as client:
                self.assertEqual(client.post('/api/vm/install',json=body).status_code,403)
                client.get('/');headers={'Origin':'http://testserver'}
                with patch.object(console.bridge_installer,'start',return_value={'state':'preparing'}) as start:
                    self.assertEqual(client.post('/api/vm/install',json=body,headers=headers).status_code,200);start.assert_called_once()
                    console.active=object()
                    self.assertEqual(client.post('/api/vm/install',json=body,headers=headers).status_code,409);console.active=None
                with patch.object(console.bridge_installer,'busy',return_value=True):
                    with self.assertRaisesRegex(ValueError,'部署'):console.submit('task')
                    self.assertFalse(console.dispatch_once())
                    self.assertEqual(client.post('/api/vm/config',json=body,headers=headers).status_code,409)
                task=console.submit('queued before maintenance')
                self.assertEqual(client.post('/api/vm/install',json=body,headers=headers).status_code,409)
                with console.history.db() as db:db.execute("UPDATE task_routes SET state='cancelled' WHERE task_id=?",(task,))
                console.control.submit({'vm_id':vm.current()['vm_id'],'kind':'observe','tool':'list_apps','arguments':{}})
                self.assertEqual(client.post('/api/vm/install',json=body,headers=headers).status_code,409)
