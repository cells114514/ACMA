"""Run launcher guards with OS commands stubbed; never restart a real service."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import uuid

ROOT=Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name=='nt','Windows PowerShell contract')
class DesktopReceiptTests(unittest.TestCase):
    def check(self,mode):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);scripts=root/'scripts';scripts.mkdir()
            venv=root/'runtime/deepagents/venv';venv.mkdir(parents=True)
            (venv/'pyvenv.cfg').write_text('home = C:\\FixturePython\n',encoding='utf-8')
            identifier=uuid.uuid4().hex
            source=(ROOT/'scripts/start_console_admin.ps1').read_text(encoding='utf-8-sig')
            source=source.replace('#Requires -RunAsAdministrator','')
            source=re.sub(r'^param\([^\n]+\)',"$ReceiptId='"+identifier+"';$NoBrowser=$true;$UpgradeCommands=$false",source,count=1,flags=re.M)
            stubs=r'''
$script:mode='MODE'
function Get-NetTCPConnection {param($LocalPort,$State,$ErrorAction);if($script:mode -notin @('ready','worker_error')){[pscustomobject]@{OwningProcess=123}}}
function Invoke-RestMethod {param($Uri,$TimeoutSec);if($Uri -like '*/api/vm/install'){return @{state=$(if($script:mode -eq 'maintenance'){'installing'}else{'idle'})}};return @{
    active_task=($script:mode -eq 'task')
    worker_ready=($script:started -and $script:mode -eq 'ready')
    worker_error=$(if($script:started -and $script:mode -eq 'worker_error'){'fixture worker failed'})
}}
function Get-CimInstance {param($ClassName,$Filter);if($script:mode -eq 'foreign_workspace'){$exe=Join-Path $root 'runtime\deepagents\venv\Scripts\pythonw.exe';return [pscustomobject]@{ExecutablePath=$exe;CommandLine=('"'+$exe+'" "C:\AnotherWorkspace\scripts\acma_console.pyw" --serve');ProcessId=123}};[pscustomobject]@{ExecutablePath='C:\OtherProgram.exe';CommandLine='other';ProcessId=123}}
function Stop-Process {throw 'UNEXPECTED REAL STOP'}
function Start-Process {param($FilePath,$ArgumentList,$WorkingDirectory,$WindowStyle);if($script:mode -notin @('ready','worker_error')){throw 'UNEXPECTED START'};$script:started=$true}
'''.replace('MODE',mode)
            # Stubs precede the real body; all filesystem writes stay in this fixture root.
            harness=scripts/'launcher-test.ps1';harness.write_text(stubs+'\n'+source,encoding='utf-8-sig')
            ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
            process=subprocess.run([str(ps),'-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',str(harness)],capture_output=True,timeout=15,creationflags=subprocess.CREATE_NO_WINDOW)
            receipt=json.loads((root/'runtime/desktop-service'/(identifier+'.json')).read_text(encoding='utf-8-sig'))
            self.assertEqual(receipt['id'],identifier)
            self.assertNotIn('UNEXPECTED',receipt.get('error') or '')
            return process.returncode,receipt
    def test_active_task_is_refused_before_process_stop(self):
        code,r=self.check('task');self.assertEqual(code,1);self.assertEqual(r['state'],'failed');self.assertIn('task is active',r['error'])
    def test_active_maintenance_is_refused_before_process_stop(self):
        code,r=self.check('maintenance');self.assertEqual(code,1);self.assertIn('maintenance is active',r['error'])
    def test_unverified_port_process_is_preserved(self):
        code,r=self.check('identity');self.assertEqual(code,1);self.assertIn('unverified process',r['error'])
    def test_other_workspace_using_the_same_python_is_preserved(self):
        code,r=self.check('foreign_workspace');self.assertEqual(code,1);self.assertIn('unverified process',r['error'])
    def test_worker_start_error_cannot_report_ready(self):
        code,r=self.check('worker_error')
        self.assertEqual(code,1)
        self.assertEqual(r['state'],'failed')
        self.assertIn('fixture worker failed',r['error'])

    def test_ready_receipt_is_emitted_only_after_startup_check(self):
        code,r=self.check('ready');self.assertEqual(code,0);self.assertEqual(r['state'],'succeeded');self.assertTrue(r['completed']);self.assertEqual(r['phase'],'ready')
