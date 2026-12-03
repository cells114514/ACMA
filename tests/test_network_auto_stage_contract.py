"""交付脚本的执行型契约夹具（宿主工作区，不部署、不接触客户机）。

做法：把 `stage_network_auto_update.ps1` 读成文本，在 `param(...)` 之后插入**测试桩**
（`Get-HostElevation`、`Import-Module`、`Get-VM`、`Get-VMIntegrationService`、`Copy-VMFile`），
然后在临时目录里**真正执行**，捕获 Apply 的成功/失败契约。

另有断言：随包发布的脚本与测试副本**只差这段桩**，且脚本里没有任何写入 `installed_path` 的路径。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'tests' / 'fixtures' / 'p1-network-auto-update'
STAGE = PACKAGE / 'stage_network_auto_update.ps1'
POWERSHELL = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'

STUBS = r"""
# ---- test-only stubs (inserted after param block) ----
$global:AcmaStub = @{admin = ($env:ACMA_STUB_ADMIN -eq 'true'); vmFound = ($env:ACMA_STUB_VM_FOUND -eq 'true');
    vmName = [string]$env:ACMA_STUB_VM_NAME; vmState = [string]$env:ACMA_STUB_VM_STATE;
    svcPresent = ($env:ACMA_STUB_SVC_PRESENT -eq 'true'); svcEnabled = ($env:ACMA_STUB_SVC_ENABLED -eq 'true');
    copies = @(); enables = 0}
function Get-HostElevation { return $global:AcmaStub.admin }
function Import-Module {
    [CmdletBinding()] param([Parameter(ValueFromRemainingArguments = $true)][object[]]$Rest)
    if ($env:ACMA_STUB_HYPERV -ne 'true') { throw 'module not available' }
}
function Get-VM {
    [CmdletBinding()] param([string]$Id)
    if (-not $global:AcmaStub.vmFound) { return $null }
    return [pscustomobject]@{Id = $Id; Name = $global:AcmaStub.vmName; State = $global:AcmaStub.vmState}
}
function Get-VMIntegrationService {
    [CmdletBinding()] param($VM)
    if (-not $global:AcmaStub.svcPresent) { return $null }
    return [pscustomobject]@{Id = '6C09BB55-D683-4DA0-8931-C9BF705F6480'; Enabled = $global:AcmaStub.svcEnabled}
}
function Enable-VMIntegrationService {
    [CmdletBinding()] param($InputObject)
    $global:AcmaStub.enables++
}
function Copy-VMFile {
    [CmdletBinding()] param([string]$VM, [string]$FileSource, [string]$SourcePath,
                             [string]$DestinationPath, [switch]$CreateFullPath, [switch]$Force)
    $global:AcmaStub.copies += @{source = $SourcePath; destination = $DestinationPath; force = [bool]$Force}
    if ($env:ACMA_STUB_COPY_FAILS -eq 'true') { throw 'copy failed' }
}
"""


def sha256_hex(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest().upper()


class StageContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=ROOT, prefix='tmp_stage_contract_')
        self.pkg = Path(self.tmp) / 'pkg'
        self.pkg.mkdir(parents=True, exist_ok=True)
        self.payload = self.pkg / 'network-auto.ps1'
        shutil.copyfile(PACKAGE / 'network-auto.ps1', self.payload)
        self.setup = json.loads((PACKAGE / 'setup.json').read_text(encoding='utf-8'))
        self.write_setup()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_setup(self, **overrides):
        payload_bytes = self.payload.read_bytes()
        data = json.loads(json.dumps(self.setup))
        data['payload'] = {'name': 'network-auto.ps1', 'bytes': len(payload_bytes),
                           'sha256': hashlib.sha256(payload_bytes).hexdigest().upper()}
        for section, values in overrides.items():
            data[section].update(values)
        (self.pkg / 'setup.json').write_text(json.dumps(data), encoding='utf-8')

    def build_copy(self):
        text = STAGE.read_text(encoding='utf-8')
        marker = ')'
        end = text.index('\n)', text.index('param(')) + 2
        copy = text[:end] + STUBS + text[end:]
        path = Path(self.tmp) / 'stage_testcopy.ps1'
        path.write_text(copy, encoding='utf-8')
        return path

    def run_stage(self, args='', **env_overrides):
        script = self.build_copy()
        env = dict(os.environ)
        env.update({'ACMA_STUB_ADMIN': 'false', 'ACMA_STUB_HYPERV': 'true', 'ACMA_STUB_VM_FOUND': 'true',
                    'ACMA_STUB_VM_NAME': 'ExampleVM', 'ACMA_STUB_VM_STATE': 'Running',
                    'ACMA_STUB_SVC_PRESENT': 'true', 'ACMA_STUB_SVC_ENABLED': 'true',
                    'ACMA_STUB_COPY_FAILS': 'false'})
        env.update({k: str(v).lower() for k, v in env_overrides.items()})
        command = ("$src=[IO.File]::ReadAllText('%s'); $sb=[scriptblock]::Create($src); & $sb -PackageDirectory '%s' %s"
                   % (str(script).replace("'", "''"), str(self.pkg).replace("'", "''"), args))
        proc = subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-Command', command],
                              capture_output=True, text=True, timeout=90, env=env,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertIn(proc.returncode, (0, 1), proc.stderr[-1200:])
        return json.loads(proc.stdout.strip())

    # ---------- plan 也要核对 ----------
    def test_plan_runs_every_readonly_check_and_copies_nothing(self):
        plan = self.run_stage('', ACMA_STUB_ADMIN='true')
        self.assertEqual(plan['mode'], 'plan')
        self.assertEqual(plan['refusals'], [], plan)
        self.assertIs(plan['checks']['admin'], True)
        self.assertEqual(plan['checks']['hyperv'], 'available')
        self.assertTrue(plan['checks']['vm']['found'])
        self.assertTrue(plan['checks']['vm']['name_matches'])
        self.assertTrue(plan['checks']['guest_service']['enabled'])
        self.assertFalse(plan['checks']['delivered'])
        self.assertEqual(plan['checks']['replacement'], 'not performed by this package')

    def test_plan_reports_refusals_instead_of_hiding_them(self):
        plan = self.run_stage('', ACMA_STUB_ADMIN='false')
        self.assertIn('host_administrator_required', plan['refusals'])
        self.assertIs(plan['checks']['admin'], False)

    # ---------- Apply 契约 ----------
    def test_apply_stages_once_to_the_pending_path_without_force(self):
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true')
        self.assertEqual(plan['refusals'], [], plan)
        self.assertTrue(plan['checks']['delivered'])
        self.assertEqual(plan['checks']['destination'],
                         'C:\\Program Files\\ACMA\\transport\\network-auto.pending.ps1')
        self.assertEqual(plan['scope'], 'staging_only')
        self.assertIn('network-auto.pending.ps1', plan['staging_path'])

    def test_apply_refuses_without_elevation_and_never_copies(self):
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='false')
        self.assertIn('host_administrator_required', plan['refusals'])
        self.assertFalse(plan['checks']['delivered'])

    def test_apply_refuses_when_the_vm_name_or_state_differs(self):
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true', ACMA_STUB_VM_NAME='OTHER')
        self.assertIn('pinned_vm_name_mismatch', plan['refusals'])
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true', ACMA_STUB_VM_STATE='Off')
        self.assertIn('vm_not_running', plan['refusals'])

    def test_disabled_guest_service_stops_and_is_never_enabled(self):
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true', ACMA_STUB_SVC_ENABLED='false')
        self.assertIn('guest_service_interface_disabled', plan['refusals'])
        self.assertFalse(plan['checks']['delivered'])
        self.assertIn('never enabled here', STAGE.read_text(encoding='utf-8'))

    def test_apply_reports_copy_failure_as_a_refusal(self):
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true', ACMA_STUB_COPY_FAILS='true')
        self.assertTrue(any(r.startswith('copy_vmfile_failed') for r in plan['refusals']), plan['refusals'])
        self.assertFalse(plan['checks']['delivered'])

    # ---------- 不可变契约与不可逆性 ----------
    def test_mutable_setup_target_is_checked_against_fixed_contract(self):
        self.write_setup(target={'staging_path': 'C:\\Program Files\\ACMA\\transport\\network-auto.ps1'})
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true')
        self.assertIn('setup_target_tampered:staging_path_matches', plan['refusals'])
        self.write_setup(target={'vm_name': 'EVIL'})
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true')
        self.assertIn('setup_target_tampered:vm_name_matches', plan['refusals'])

    def test_payload_hash_mismatch_blocks_everything(self):
        (self.pkg / 'network-auto.ps1').write_text('Write-Output 1', encoding='utf-8')
        plan = self.run_stage(' -Apply', ACMA_STUB_ADMIN='true')
        self.assertIn('payload_hash_mismatch', plan['refusals'])
        self.assertFalse(plan['checks']['delivered'])

    def test_shipped_stage_script_never_writes_the_installed_path(self):
        text = STAGE.read_text(encoding='utf-8')
        code = '\n'.join(line.split('#', 1)[0] for line in text.splitlines())
        destinations = re.findall(r'DestinationPath\s+(\S+)', code)
        self.assertEqual(destinations, ['$StagingPath'])
        self.assertNotIn('-Force', code)
        for forbidden in ('Set-ExecutionPolicy', 'Unblock-File', 'Set-Acl', 'Register-ScheduledTask',
                          'Enable-VMIntegrationService -', 'Set-NetFirewallRule', 'Set-AuthenticodeSignature'):
            self.assertNotIn(forbidden, code, forbidden)

    def test_shipped_and_test_copy_differ_only_by_the_stub_block(self):
        copy = self.build_copy().read_text(encoding='utf-8')
        shipped = STAGE.read_text(encoding='utf-8')
        self.assertEqual(copy.replace(STUBS, ''), shipped)


if __name__ == '__main__':
    unittest.main()
