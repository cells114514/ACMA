"""单文件恢复脚本的夹具验证（e19：生产脚本不接收伪造证明）。

生产脚本 `scripts/guest_network_binding_restore.ps1` 只接受
`-Apply/-ExpectKeyFingerprintSha256/-ExpectFileSha256/-ExpectedAdapterGuid`，
任务名、路径、网卡与任务状态一律**实时读取**，没有任何 evidence 覆盖参数。

夹具因此分成两部分：
1) 直接调用**生产脚本**：断言它拒绝 evidence 覆盖参数、并在宿主缺客体路径时 fail-closed；
2) 在临时目录生成**测试专用副本**：只把固定常量改到临时路径，并用 stub cmdlet 提供
   合成网卡/任务状态，用来验证 dry-run 报告、Apply 门控、原子写与回执。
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
SCRIPT = ROOT / 'scripts' / 'guest_network_binding_restore.ps1'
POWERSHELL = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'

VM_ID = '00000000-0000-0000-0000-000000000001'
GATEWAY = '172.29.208.1'
ADDRESS = '172.29.214.105'
ADAPTER = '4f1c7a52-1111-4c2b-9d3e-abcdef012345'
KEY_BLOB = 'AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY0000000000000000000000000000'
WINDOWS = os.environ.get('SystemRoot', r'C:\Windows')

STUBS = r"""
# --- test-only stubs: synthesize the live lookups the production script performs ---
function Get-ScheduledTask {
    [CmdletBinding()] param([string]$TaskName)
    $j = Get-Content -Raw -LiteralPath $env:ACMA_RESTORE_TASK_JSON | ConvertFrom-Json
    if (-not $j.exists) { return $null }
    return [pscustomobject]@{ Settings = [pscustomobject]@{ Enabled = [bool]$j.enabled }; State = [string]$j.state }
}
function Get-NetRoute {
    [CmdletBinding()] param([string]$AddressFamily, [string]$DestinationPrefix, [int]$InterfaceIndex)
    $j = Get-Content -Raw -LiteralPath $env:ACMA_RESTORE_NET_JSON | ConvertFrom-Json
    $rows = @($j.adapters | Where-Object { $_.is_default_route })
    if ($PSBoundParameters.ContainsKey('InterfaceIndex')) { return @($rows | ForEach-Object { [pscustomobject]@{ NextHop = $_.gateway } }) }
    $i = 0
    return @($rows | ForEach-Object { $i++; [pscustomobject]@{ NextHop = $_.gateway; InterfaceIndex = $i } })
}
function Get-NetAdapter {
    [CmdletBinding()] param([int]$ifIndex)
    $j = Get-Content -Raw -LiteralPath $env:ACMA_RESTORE_NET_JSON | ConvertFrom-Json
    return @($j.adapters | Where-Object { $_.is_default_route } | ForEach-Object {
        [pscustomobject]@{ InterfaceGuid = $_.guid; Status = $_.status; ifIndex = 1 } })
}
function Get-NetIPAddress {
    [CmdletBinding()] param([int]$InterfaceIndex, [string]$AddressFamily)
    $j = Get-Content -Raw -LiteralPath $env:ACMA_RESTORE_NET_JSON | ConvertFrom-Json
    return @($j.adapters | Where-Object { $_.is_default_route } | ForEach-Object {
        [pscustomobject]@{ IPAddress = $_.address; PrefixLength = [int]$_.prefix_length; AddressState = 'Preferred' } })
}
"""


def pinned_fingerprint(blob=KEY_BLOB):
    return hashlib.sha256(('ssh-ed25519 ' + blob).encode('ascii')).hexdigest().upper()


def forced_command(transport):
    raw = ('%s\\System32\\WindowsPowerShell\\v1.0\\powershell.exe -NoProfile '
           '-ExecutionPolicy RemoteSigned -File "%s\\ssh-entry.ps1"' % (WINDOWS, transport))
    return raw.replace('\\', '\\\\').replace('"', '\\"')


def authorized_line(transport, blob=KEY_BLOB, gateway=GATEWAY):
    return ('restrict,from="%s",command="%s" ssh-ed25519 %s acma-example-controller'
            % (gateway, forced_command(transport), blob))


def run_inline(script_path, args, env=None, timeout=90):
    command = ("$src=[IO.File]::ReadAllText('%s'); $sb=[scriptblock]::Create($src); & $sb %s"
               % (str(script_path).replace("'", "''"), args))
    return subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-Command', command],
                          capture_output=True, text=True, errors='replace', timeout=timeout, env=env,
                          creationflags=subprocess.CREATE_NO_WINDOW)


class ProductionScriptTests(unittest.TestCase):
    """直接调用生产脚本：它不允许伪造证明，也不在宿主上写任何东西。"""

    def test_rejects_evidence_override_parameters(self):
        for flag in ('-NetworkEvidence', '-TaskStateEvidence', '-TaskName', '-TransportDirectory'):
            result = run_inline(SCRIPT, '%s anything' % flag)
            self.assertNotEqual(result.returncode, 0, flag)
            self.assertIn(flag.lstrip('-'), result.stderr + result.stdout, flag)

    def test_dry_run_fails_closed_when_guest_paths_are_absent(self):
        result = run_inline(SCRIPT, '-ExpectKeyFingerprintSha256 ' + 'A' * 64)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr[-400:])
        payload = json.loads(result.stdout.strip())
        self.assertIn('transport_binding_missing', payload['refusals'])
        self.assertNotIn('applied', payload['checks'])

    def test_script_declares_only_four_parameters(self):
        text = SCRIPT.read_text(encoding='utf-8')
        start = text.index('param(')
        end = text.index('\n)', start)
        names = re.findall(r'\[(?:switch|string)\]\$(\w+)', text[start:end])
        self.assertEqual(sorted(names),
                         ['Apply', 'ExpectFileSha256', 'ExpectKeyFingerprintSha256', 'ExpectedAdapterGuid'])
        for forbidden in ('NetworkEvidence', 'TaskStateEvidence', 'TransportDirectory', 'StateDirectory',
                          'AuthorizedKeysPath', 'PinnedVmId', 'TaskName'):
            self.assertNotIn('$' + forbidden + ',', text[start:end], 'production param must stay fixed: ' + forbidden)


class FixtureCopy(unittest.TestCase):
    """测试专用副本：只把固定常量换到临时路径，其余正文与生产脚本逐字一致。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=ROOT, prefix='tmp_restore_fixture_')
        base = Path(self.tmp)
        self.transport = base / 'transport'
        self.state = base / 'state'
        self.ssh = base / 'ssh'
        for folder in (self.transport, self.state, self.ssh):
            folder.mkdir(parents=True, exist_ok=True)
        self.transport_binding = self.transport / 'binding.json'
        self.state_binding = self.state / 'binding.json'
        self.key_file = self.ssh / 'administrators_authorized_keys'
        self.task_json = base / 'task.json'
        self.net_json = base / 'net.json'
        self.script = base / 'restore_testcopy.ps1'

        self.transport_binding.write_text(json.dumps({'vm_id': VM_ID}), encoding='utf-8')
        self.broken = '{"vm_id": "268706B6-8362-4885-9C90-13C89'
        self.state_binding.write_text(self.broken, encoding='utf-8')
        self.key_file.write_text(authorized_line(self.transport) + '\r\n', encoding='utf-8')
        self.write_task(True, 'Ready')
        self.write_net([self.adapter_row()])
        self.build_copy()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def adapter_row(self, guid=ADAPTER, address=ADDRESS, gateway=GATEWAY, prefix=20, status='Up',
                    default=True):
        return {'guid': guid, 'status': status, 'is_default_route': default,
                'address': address, 'prefix_length': prefix, 'gateway': gateway}

    def write_task(self, enabled, state):
        self.task_json.write_text(json.dumps({'exists': True, 'enabled': enabled, 'state': state}),
                                  encoding='utf-8')

    def write_net(self, rows):
        self.net_json.write_text(json.dumps({'adapters': rows}), encoding='utf-8')

    def build_copy(self):
        text = SCRIPT.read_text(encoding='utf-8')
        text = text.replace("$TransportDirectory = Join-Path $env:ProgramFiles 'ACMA\\transport'",
                            "$TransportDirectory = '%s'" % self.transport)
        text = text.replace("$StateDirectory = Join-Path $env:ProgramData 'ACMA-P1\\network-auto'",
                            "$StateDirectory = '%s'" % self.state)
        text = text.replace("$AuthorizedKeysPath = Join-Path $env:ProgramData 'ssh\\administrators_authorized_keys'",
                            "$AuthorizedKeysPath = '%s'" % self.key_file)
        self.assertIn(str(self.state), text, 'constant substitution failed')
        marker = "$ErrorActionPreference = 'Stop'"
        self.assertIn(marker, text)
        text = text.replace(marker, marker + "\n" + STUBS, 1)
        self.script.write_text(text, encoding='utf-8')

    def env(self):
        env = dict(os.environ)
        env['ACMA_RESTORE_TASK_JSON'] = str(self.task_json)
        env['ACMA_RESTORE_NET_JSON'] = str(self.net_json)
        return env

    def run_copy(self, args):
        command = ("$src=[IO.File]::ReadAllText('%s'); $sb=[scriptblock]::Create($src); & $sb %s"
                   % (str(self.script).replace("'", "''"), args))
        return subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-Command', command],
                              capture_output=True, text=True, timeout=90, env=self.env(),
                              creationflags=subprocess.CREATE_NO_WINDOW)

    def plan(self, extra=''):
        args = '-ExpectKeyFingerprintSha256 ' + pinned_fingerprint() + (' ' + extra if extra else '')
        result = self.run_copy(args)
        self.assertIn(result.returncode, (0, 1), result.stderr[-1200:])
        return json.loads(result.stdout.strip())

    def digest(self):
        return hashlib.sha256(self.state_binding.read_bytes()).hexdigest().upper()

    # ---------- dry-run 报告 vs Apply 门控 ----------
    def test_dry_run_completes_and_reports_enabled_task(self):
        before = self.state_binding.read_bytes()
        plan = self.plan()
        self.assertEqual(plan['refusals'], [], plan)
        self.assertIs(plan['checks']['task_state']['enabled'], True)
        self.assertTrue(any('task_state: enabled=True' in item for item in plan['instructions']))
        self.assertTrue(any('apply requires the task disabled' in item for item in plan['instructions']))
        self.assertTrue(any('-ExpectFileSha256 ' + self.digest() in item for item in plan['instructions']))
        self.assertEqual(self.state_binding.read_bytes(), before, 'dry run wrote the file')

    def test_apply_refuses_while_task_is_enabled_or_running(self):
        self.write_task(True, 'Ready')
        plan = self.plan(' -Apply -ExpectFileSha256 ' + self.digest())
        self.assertIn('maintenance_task_not_disabled', plan['refusals'])
        self.write_task(False, 'Running')
        plan = self.plan(' -Apply -ExpectFileSha256 ' + self.digest())
        self.assertIn('maintenance_task_running', plan['refusals'])
        self.assertEqual(self.state_binding.read_text(encoding='utf-8'), self.broken)

    def test_apply_requires_the_dry_run_hash(self):
        self.write_task(False, 'Ready')
        plan = self.plan(' -Apply')
        self.assertIn('expect_hash_required_for_apply', plan['refusals'])

    def test_apply_rejects_a_stale_hash_and_a_raced_file(self):
        self.write_task(False, 'Ready')
        stale = hashlib.sha256(b'other').hexdigest().upper()
        self.assertIn('state_changed_since_inspection',
                      self.plan(' -Apply -ExpectFileSha256 ' + stale)['refusals'])
        confirm = self.digest()
        self.state_binding.write_text('{"vm_id": "changed"', encoding='utf-8')
        self.assertIn('state_changed_since_inspection',
                      self.plan(' -Apply -ExpectFileSha256 ' + confirm)['refusals'])
        self.assertEqual(self.state_binding.read_text(encoding='utf-8'), '{"vm_id": "changed"')

    def test_apply_writes_atomically_and_keeps_original_bytes(self):
        self.write_task(False, 'Ready')
        original = self.state_binding.read_bytes()
        plan = self.plan(' -Apply -ExpectFileSha256 ' + self.digest())
        self.assertEqual(plan['refusals'], [], plan)
        self.assertEqual(plan['outcome'], 'written')
        self.assertTrue(plan['checks']['readback_ok'])
        backup = Path(plan['checks']['backup_path'])
        self.assertEqual(backup.read_bytes(), original)
        self.assertTrue(plan['checks']['backup_matches_original'])
        rollback = [item for item in plan['instructions'] if item.startswith('rollback:')]
        self.assertTrue(rollback and backup.name in rollback[0])
        self.assertTrue(any(item.startswith('teardown: Enable-ScheduledTask') for item in plan['instructions']))

    def test_second_apply_refuses_an_already_valid_config(self):
        self.write_task(False, 'Ready')
        self.plan(' -Apply -ExpectFileSha256 ' + self.digest())
        self.assertIn('already_recovered', self.plan()['refusals'])

    # ---------- 身份证据 ----------
    def test_refuses_when_key_fingerprint_differs(self):
        args = '-ExpectKeyFingerprintSha256 ' + 'F' * 64
        result = self.run_copy(args)
        self.assertEqual(result.returncode, 1)
        self.assertIn('dedicated_key_fingerprint_mismatch', json.loads(result.stdout)['refusals'])

    def test_refuses_when_forced_command_is_not_exact(self):
        self.key_file.write_text(authorized_line(self.transport).replace(' -NoProfile ', ' -NoProfile  ') + '\r\n',
                                 encoding='utf-8')
        self.assertTrue({'authorized_line_options_not_exact_template',
                         'authorized_line_not_exact_template'} & set(self.plan()['refusals']), self.plan())

    def test_refuses_ambiguous_or_wrong_adapter(self):
        self.write_net([self.adapter_row(), self.adapter_row(guid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                                                             address='10.0.0.5', gateway='10.0.0.1', prefix=24)])
        self.assertIn('default_gateway_adapter_ambiguous', self.plan()['refusals'])
        self.write_net([self.adapter_row()])
        self.assertIn('expected_adapter_guid_mismatch',
                      self.plan(' -ExpectedAdapterGuid aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')['refusals'])

    def test_refuses_when_transport_vm_id_differs(self):
        self.transport_binding.write_text(json.dumps({'vm_id': '11111111-2222-3333-4444-555555555555'}),
                                          encoding='utf-8')
        self.assertIn('transport_binding_vm_id_mismatch', self.plan()['refusals'])


if __name__ == '__main__':
    unittest.main()
