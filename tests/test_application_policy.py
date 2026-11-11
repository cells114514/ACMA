"""Denylist changes: model boundary, queue boundary, and guest-side validation."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.application_policy import app_name,launch_name,load_policy,save_policy
from acma.control import GuestBackend,validate,VM_ID
from acma.task_contract import ModelTaskPolicy,validate_contract
from acma.model_session import CONTRACT
from test_model_session import contract


class ApplicationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'policy.json'
        self.override=patch('acma.application_policy.POLICY_PATH',self.path);self.override.start();self.addCleanup(self.override.stop)

    def test_empty_default_and_case_insensitive_persistence(self):
        self.assertEqual(load_policy()['blocked_apps'],[])
        save_policy(['QQ','qq.exe','WeChat.exe'])
        self.assertEqual(load_policy()['blocked_apps'],['qq.exe','wechat.exe'])
        for name in ('../QQ.exe','*','C:\\QQ.exe','',None):
            with self.assertRaises(ValueError):save_policy([name])
        self.path.write_text('{broken',encoding='utf-8')
        with self.assertRaises(ValueError):load_policy()

    def test_contract_accepts_arbitrary_apps_and_normalizes_case(self):
        c=contract();c['apps']=['QQ.EXE','Acrobat.exe','Custom Editor.exe','ApplicationFrameHost.exe','mspaint']
        self.assertEqual(len(validate_contract(c)['apps']),5)
        self.assertNotIn('enum',CONTRACT['properties']['apps']['items'])

    def policy(self):
        c=contract();c.update(apps=['QQ.exe'],tools=['list_apps','list_windows','get_window_state','bring_to_front','launch_app','press_key'],keys=['a'])
        p=ModelTaskPolicy(c)
        p.accept('list_windows',{'app':''},{'windows':[{'app_name':'QQ.exe','pid':10,'window_id':20,'title':'QQ'}]})
        return p

    def test_qq_activation_allowed_until_user_blacklists_it(self):
        p=self.policy();p.validate('bring_to_front',{'pid':10,'window_id':20})
        save_policy(['qq.exe'])
        with self.assertRaisesRegex(ValueError,'blocked'):p.validate('bring_to_front',{'pid':10,'window_id':20})
        # Inventory/UIA remains readable, not a privacy-redaction feature.
        p.validate('get_window_state',{'pid':10,'window_id':20})
        save_policy([]);p.validate('bring_to_front',{'pid':10,'window_id':20})

    def test_launch_task_scope_and_denylist_are_both_enforced(self):
        p=self.policy()
        p.validate('launch_app',{'name':r'C:\Program Files\Tencent\QQ.exe','additional_arguments':[]})
        with self.assertRaisesRegex(ValueError,'task scope'):p.validate('launch_app',{'name':'calc.exe','additional_arguments':[]})
        with self.assertRaisesRegex(ValueError,'no arguments'):p.validate('launch_app',{'name':'QQ.exe','additional_arguments':['--arbitrary']})
        save_policy(['qq'])
        with self.assertRaisesRegex(ValueError,'blocked'):p.validate('launch_app',{'name':'QQ.exe','additional_arguments':[]})

    def test_shell_namespace_urls_relative_paths_and_inline_command_are_not_exe_launch(self):
        for name in ('shell:AppsFolder\\id','https://example.com','doc.txt','..\\calc.exe','C:\\test\\..\\calc.exe','cmd.exe /c calc.exe','"calc.exe"'):
            with self.subTest(name=name),self.assertRaises(ValueError):launch_name(name)
        self.assertEqual(launch_name(r'C:\Program Files\Paint\mspaint.exe'),'mspaint.exe')

    def test_direct_queue_cannot_launch_blacklisted_executable(self):
        save_policy(['QQ'])
        with self.assertRaisesRegex(ValueError,'blocked'):
            validate({'vm_id':VM_ID,'kind':'desktop','tool':'launch_app','arguments':{'name':'QQ.exe'}})

    def backend(self,windows):
        b=GuestBackend.__new__(GuestBackend)
        b.request=Mock(return_value={'exit_code':0,'stdout':json.dumps({'windows':windows}),'response_file':'fake'})
        return b

    def test_backend_blocks_before_input_even_when_model_policy_is_bypassed(self):
        save_policy(['QQ']);b=self.backend([{'pid':10,'window_id':20,'app_name':'QQ.exe'}])
        result=b.cua('bring_to_front',{'pid':10,'window_id':20})
        self.assertEqual(result['effect'],'refused');self.assertFalse(result['dispatched'])
        self.assertEqual([c.args[1] for c in b.request.call_args_list],['list_windows'])

    def test_nonblocked_and_missing_targets_with_active_denylist(self):
        save_policy(['QQ']);b=self.backend([{'pid':10,'window_id':20,'app_name':'mspaint.exe'}])
        b.cua('bring_to_front',{'pid':10,'window_id':20})
        self.assertEqual([c.args[1] for c in b.request.call_args_list],['list_windows','bring_to_front'])
        b=self.backend([]);self.assertFalse(b.cua('click',{'pid':10,'window_id':20})['dispatched'])


@unittest.skipUnless(os.name=='nt','Windows guest bridge parser/runtime validation')
class GuestDenylistTests(unittest.TestCase):
    def test_guest_launch_and_live_window_rules_without_any_real_app_action(self):
        source=(Path(__file__).resolve().parents[1]/'scripts/guest_cua_ssh_entry.ps1').read_text(encoding='utf-8')
        launch=source[source.index('        # The host owns this denylist;'):source.index('        $desktopMove=')]
        target=source[source.index('            $target = Get-Process -Id'):source.index('            if ($argsObject.target')]
        # Exercise the real validation snippets with mocked OS/driver calls.
        script=r'''
$ErrorActionPreference='Stop'
function Get-Command {param($Name,$CommandType) [pscustomobject]@{Source=('C:\Mock\'+$Name)}}
function Test-Path {param($LiteralPath,$PathType) return $true}
$script:targetSession=1
function Get-Process {param($Id,$Name) if($Name){[pscustomobject]@{SessionId=1}}else{[pscustomobject]@{ProcessName='QQ';SessionId=$script:targetSession}}}
function Invoke-AcmaDriverCli {param($Driver,$NativeArguments,$InputJson) @{exit_code=0;stdout=$script:windows}}
function Check-Case {param($Name,$Body,$ShouldPass) $passed=$true;try{& $Body}catch{$passed=$false};if($passed -ne $ShouldPass){throw ('Case failed: '+$Name)}}
$launchRule=[scriptblock]::Create($launchText)
$targetRule=[scriptblock]::Create($targetText)
$request=[pscustomobject]@{application_policy=[pscustomobject]@{mode='denylist';blocked_apps=@()}}
$tool='launch_app';$argsObject=[pscustomobject]@{name='QQ.exe';additional_arguments=@()}
Check-Case 'non-whitelisted launch' $launchRule $true
$request.application_policy.blocked_apps=@('qq.exe')
Check-Case 'blacklisted launch' $launchRule $false
$request.application_policy.blocked_apps=@();$argsObject=[pscustomobject]@{name='QQ.exe';additional_arguments=@('/c','anything')}
Check-Case 'inline arguments' $launchRule $false
$argsObject=[pscustomobject]@{pid=10;window_id=20};$script:windows='{"windows":[{"pid":10,"window_id":20}]}'
$blockedApps=@()
Check-Case 'non-whitelisted interactive QQ' $targetRule $true
$blockedApps=@('QQ.exe');Check-Case 'blacklisted input' $targetRule $false
$blockedApps=@();$script:targetSession=0;Check-Case 'service session' $targetRule $false
$script:targetSession=1;$script:windows='{"windows":[]}';Check-Case 'missing live hwnd' $targetRule $false
Write-Output 'guest-validation-cases-passed'
'''
        prefix='$launchText=@\'\n'+launch+"\n'@\n$targetText=@'\n"+target+"\n'@\n"
        with tempfile.TemporaryDirectory() as d:
            file=Path(d)/'validate.ps1';file.write_text(prefix+script,encoding='utf-8-sig')
            result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-File',str(file)],capture_output=True,text=True,creationflags=subprocess.CREATE_NO_WINDOW,timeout=20)
        self.assertEqual(result.returncode,0,result.stderr);self.assertIn('guest-validation-cases-passed',result.stdout)


if __name__=='__main__':unittest.main()
