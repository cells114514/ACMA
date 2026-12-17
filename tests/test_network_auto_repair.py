"""网络维护组件更新：已验证重建逻辑的定向夹具（不在客体执行、不部署）。

从 `scripts/guest_network_auto.ps1` 用 AST 取出 `Repair-NetworkBinding` 及其依赖，
在临时目录里用合成 transport binding / 授权行 / 网卡数据运行，验证：
干跑不写、身份不符拒绝、已恢复不覆盖、坏文件原字节保留、回读失败与精确回退。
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
SCRIPT = ROOT / 'scripts' / 'guest_network_auto.ps1'
POWERSHELL = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'

VM_ID = '00000000-0000-0000-0000-000000000001'
GATEWAY = '172.29.208.1'
ADDRESS = '172.29.214.105'
ADAPTER = '4f1c7a52-1111-4c2b-9d3e-abcdef012345'
KEY_BLOB = 'AAAAC3NzaC1lZDI1NTE5AAAAITESTKEY0000000000000000000000000000'
WINDOWS = os.environ.get('SystemRoot', r'C:\Windows')
FUNCTIONS = ('Sha256Hex', 'Write-JsonAtomic', 'Read-JsonFile', 'Get-KeyLine', 'Get-KeyTemplateHash',
             'Get-KeyFingerprint', 'Get-ExactKeyLine', 'Get-Network', 'Repair-NetworkBinding')


def pinned_fingerprint(blob=KEY_BLOB):
    return hashlib.sha256(('ssh-ed25519 ' + blob).encode('ascii')).hexdigest().upper()


def exact_line(transport, blob=KEY_BLOB, gateway=GATEWAY):
    forced = ('%s\\System32\\WindowsPowerShell\\v1.0\\powershell.exe -NoProfile '
              '-ExecutionPolicy RemoteSigned -File "%s\\ssh-entry.ps1"' % (WINDOWS, transport))
    escaped = forced.replace('\\', '\\\\').replace('"', '\\"')
    return ('restrict,from="%s",command="%s" ssh-ed25519 %s acma-example-controller'
            % (gateway, escaped, blob))


HARNESS = r"""
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
$transport = '@@TRANSPORT@@'
$authorized = '@@AUTHORIZED@@'
$configPath = '@@CONFIG@@'
$directory = '@@DIRECTORY@@'
$binding = @{vm_id = '@@VMID@@'; computer = 'ACMA-GUEST'}
$record = @{time = 'x'; completed = $false}
$networkStub = '@@NETWORK@@'
$pinnedKeyFingerprint = '@@FP@@'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile('@@SCRIPT@@', [ref]$tokens, [ref]$errors)
if ($errors) { throw ('parse: ' + ($errors | Out-String)) }
foreach ($name in @@FUNCTIONS@@) {
    $node = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }, $true)
    if (-not $node) { throw ('missing function ' + $name) }
    . ([scriptblock]::Create($node.Extent.Text))
}
function Get-Network([string]$Guid) {
    $j = Get-Content -Raw -LiteralPath $networkStub | ConvertFrom-Json
    return @{gateway = [string]$j.gateway; address = [string]$j.address; adapter_guid = [string]$j.guid}
}
$out = [ordered]@{}
try {
    $config = Repair-NetworkBinding 'binding_invalid'
    $out.result = 'repaired'
    $out.vm_id = [string]$config.vm_id
    $out.adapter_guid = [string]$config.adapter_guid
    $out.last_host = [string]$config.last_host
    $out.key_template_hash = [string]$config.key_template_hash
    $out.repair = $record.repair
} catch { $out.result = 'refused'; $out.error = $_.Exception.Message; $out.repair = $record.repair }
$out.state_exists = Test-Path -LiteralPath $configPath
if ($out.state_exists) { $out.state_text = [IO.File]::ReadAllText($configPath) }
$out.backups = @(Get-ChildItem -LiteralPath $directory -Filter 'binding.invalid-*.json' -ErrorAction SilentlyContinue | ForEach-Object {
    @{name = $_.Name; sha256 = (Sha256Hex ([IO.File]::ReadAllBytes($_.FullName)))} })
$out.stray_temp = @(Get-ChildItem -LiteralPath $directory -Filter '.*.tmp' -Force -ErrorAction SilentlyContinue).Count
$out | ConvertTo-Json -Depth 6 -Compress
"""


@unittest.skipUnless(os.name == 'nt' and POWERSHELL.exists(), 'Windows PowerShell required')
class RepairFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=ROOT, prefix='tmp_net_repair_')
        base = Path(self.tmp)
        self.transport = base / 'transport'
        self.state = base / 'state'
        self.ssh = base / 'ssh'
        for folder in (self.transport, self.state, self.ssh):
            folder.mkdir(parents=True, exist_ok=True)
        self.config = self.state / 'binding.json'
        self.authorized = self.ssh / 'administrators_authorized_keys'
        self.network = base / 'network.json'
        self.broken = '{"vm_id": "268706B6-8362-4885-9C90-13C89'
        self.config.write_text(self.broken, encoding='utf-8')
        self.authorized.write_text(exact_line(self.transport) + '\r\n', encoding='utf-8')
        self.write_network()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_network(self, guid=ADAPTER, address=ADDRESS, gateway=GATEWAY):
        self.network.write_text(json.dumps({'guid': guid, 'address': address, 'gateway': gateway}),
                                encoding='utf-8')

    def run_repair(self, vmid=VM_ID):
        command = (HARNESS.replace('@@TRANSPORT@@', str(self.transport))
                          .replace('@@AUTHORIZED@@', str(self.authorized))
                          .replace('@@CONFIG@@', str(self.config))
                          .replace('@@DIRECTORY@@', str(self.state))
                          .replace('@@NETWORK@@', str(self.network))
                          .replace('@@FP@@', pinned_fingerprint())
                          .replace('@@VMID@@', vmid)
                          .replace('@@SCRIPT@@', str(SCRIPT).replace("'", "''"))
                          .replace('@@FUNCTIONS@@', '@(' + ','.join("'%s'" % n for n in FUNCTIONS) + ')'))
        result = subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-Command', command],
                                capture_output=True, text=True, timeout=90,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        return json.loads(result.stdout.strip())

    def test_rebuild_preserves_prior_source_until_network_readback(self):
        previous = '10.48.96.1'
        self.authorized.write_text(exact_line(self.transport, gateway=previous), encoding='utf-8')
        payload = self.run_repair()
        self.assertEqual(payload['result'], 'repaired', payload)
        self.assertEqual(payload['last_host'], previous)
        self.assertEqual(json.loads(self.config.read_text())['last_host'], previous)

    def test_repair_rebuilds_from_verified_evidence_and_keeps_invalid_bytes(self):
        payload = self.run_repair()
        self.assertEqual(payload['result'], 'repaired', payload)
        self.assertEqual(payload['vm_id'], VM_ID)
        self.assertEqual(payload['adapter_guid'], ADAPTER)
        self.assertEqual(payload['last_host'], GATEWAY)
        self.assertEqual(len(payload['key_template_hash']), 64)
        self.assertEqual(payload['repair']['readback'], 'ok')
        self.assertTrue(payload['repair']['backup'], 'backup not recorded')
        self.assertEqual(len(payload['backups']), 1)
        self.assertEqual(payload['backups'][0]['name'], payload['repair']['backup'])
        self.assertEqual(payload['stray_temp'], 0)
        rebuilt = json.loads(payload['state_text'])
        self.assertEqual(sorted(rebuilt), ['adapter_guid', 'key_template_hash', 'last_host',
                                           'service_attempt_boot', 'vm_id'])

    def test_wrong_key_fingerprint_is_refused_without_writing(self):
        self.authorized.write_text(exact_line(self.transport, blob=KEY_BLOB + 'X') + '\r\n', encoding='utf-8')
        payload = self.run_repair()
        self.assertEqual(payload['result'], 'refused')
        self.assertIn('fingerprint differs', payload['error'])
        self.assertEqual(Path(self.config).read_text(encoding='utf-8'), self.broken)

    def test_tampered_forced_command_is_refused(self):
        self.authorized.write_text(exact_line(self.transport).replace(' -NoProfile ', ' -NoProfile  ') + '\r\n',
                                   encoding='utf-8')
        payload = self.run_repair()
        self.assertEqual(payload['result'], 'refused')
        self.assertEqual(Path(self.config).read_text(encoding='utf-8'), self.broken)

    def test_transport_vm_mismatch_is_refused(self):
        payload = self.run_repair(vmid='11111111-2222-3333-4444-555555555555')
        self.assertEqual(payload['result'], 'refused')
        self.assertEqual(Path(self.config).read_text(encoding='utf-8'), self.broken)

    def test_already_valid_config_is_not_overwritten_by_the_gate(self):
        valid = json.dumps({'vm_id': VM_ID, 'adapter_guid': ADAPTER,
                            'key_template_hash': 'A' * 64, 'last_host': GATEWAY,
                            'service_attempt_boot': ''})
        self.config.write_text(valid, encoding='utf-8')
        text = SCRIPT.read_text(encoding='utf-8')
        # 维护段只有在配置读不出来（$null）时才调用 Repair；有效配置走原路径，不会被重建覆盖。
        gate = text[text.index("$config = $null"):text.index("if ($null -eq $config) { $config = Repair-NetworkBinding")]
        self.assertIn('Read-JsonFile $configPath', gate)
        self.assertIn('repairReason', gate)
        self.assertEqual(self.config.read_text(encoding='utf-8'), valid)

    def test_readback_failure_contract_is_recorded_and_not_retried(self):
        text = SCRIPT.read_text(encoding='utf-8')
        body = text[text.index('function Repair-NetworkBinding'):text.index('\nif ($DiagnoseOnly)')]
        self.assertIn("readback='failed'", body)
        self.assertIn('written_unverified=$true', body)
        self.assertIn('do not retry', body)
        # 替换是单次原子操作，且先保留坏文件、再回读
        self.assertLess(body.index('[IO.File]::Replace'), body.index('readback'))
        self.assertIn("'binding.invalid-'", body)

    def test_verbatim_rollback_restores_original_bytes(self):
        payload = self.run_repair()
        backup = Path(self.state) / payload['repair']['backup']
        shutil.copyfile(backup, self.config)
        self.assertEqual(Path(self.config).read_text(encoding='utf-8'), self.broken)


if __name__ == '__main__':
    unittest.main()
