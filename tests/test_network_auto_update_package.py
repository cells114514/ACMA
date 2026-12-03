"""离线更新包的一致性/边界夹具（不部署、不接触客户机）。

检查：
- 包内 `network-auto.ps1` 与仓库 `scripts/guest_network_auto.ps1` **逐字节一致**；
- `setup.json` 的字节数与 SHA256 与实际负载一致，且不含密钥材料；
- 落地脚本不含策略/ACL/任务/MOTW 相关写入；
- 明确区分"可送达 / 可能允许执行 / 已实测"三种状态，且不把后两者写成已证实。
"""
import hashlib
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'tests' / 'fixtures' / 'p1-network-auto-update'
PAYLOAD = PACKAGE / 'network-auto.ps1'
SOURCE = ROOT / 'scripts' / 'guest_network_auto.ps1'
STAGE = PACKAGE / 'stage_network_auto_update.ps1'
SETUP = PACKAGE / 'setup.json'
FORBIDDEN = ('Set-ExecutionPolicy', 'Unblock-File', 'Set-Acl', 'Register-ScheduledTask',
             'Unregister-ScheduledTask', 'New-ScheduledTaskAction', 'Set-NetFirewallRule',
             'Import-Certificate', 'Set-AuthenticodeSignature')


class UpdatePackageTests(unittest.TestCase):
    def setUp(self):
        self.setup = json.loads(SETUP.read_text(encoding='utf-8'))

    def test_payload_is_byte_identical_to_the_reviewed_source(self):
        self.assertEqual(PAYLOAD.read_bytes(), SOURCE.read_bytes())

    def test_setup_hashes_match_the_payload(self):
        data = PAYLOAD.read_bytes()
        self.assertEqual(self.setup['payload']['bytes'], len(data))
        self.assertEqual(self.setup['payload']['sha256'], hashlib.sha256(data).hexdigest().upper())

    def test_package_carries_no_key_material(self):
        for path in (PAYLOAD, STAGE, SETUP):
            text = path.read_text(encoding='utf-8')
            # 只检查真正的密钥块/公钥正文；脚本里作为"探测器"的字面量需要先剥离引号内容。
            code = re.sub(r"'[^'\n]*'", "''", re.sub(r'"[^"\n]*"', '""', text))
            self.assertNotIn('BEGIN OPENSSH PRIVATE KEY', code, path.name)
            self.assertNotIn('PRIVATE KEY-----', code, path.name)
            self.assertIsNone(re.search(r'ssh-ed25519\s+AAAA[A-Za-z0-9+/]{40,}', text), path.name)
            self.assertIsNone(re.search(r'-----BEGIN [A-Z ]+-----', text), path.name)
        self.assertEqual(self.setup['pinned']['key_fingerprint_sha256'],
                         '0000000000000000000000000000000000000000000000000000000000000000')

    def test_stage_script_has_no_policy_acl_task_or_trust_writes(self):
        text = STAGE.read_text(encoding='utf-8')
        code = '\n'.join(line.split('#', 1)[0] for line in text.splitlines())
        code = re.sub(r"'[^'\n]*'", "''", code)
        for forbidden in FORBIDDEN:
            self.assertNotIn(forbidden, code, forbidden)
        # 脚本不含"自检自己"的自匹配逻辑（e23 的缺陷）：不得读取自身文本来判断
        self.assertNotIn('stage_script_contains_forbidden_write', text)
        self.assertNotIn("Get-Content -LiteralPath (Join-Path $PSScriptRoot 'stage_network_auto_update.ps1')", text)

    def test_delivery_states_are_labelled_not_assumed(self):
        states = self.setup['delivery']['states']
        self.assertEqual(states['file_deliverable'], 'yes (Copy-VMFile path)')
        self.assertIn('unknown', states['guest_may_execute'])
        self.assertIn('not a policy bypass', states['guest_may_execute'])
        self.assertEqual(states['tested'], 'no')
        self.assertEqual(self.setup['delivery']['first_round'], 'staging file only, inert')
        self.assertFalse(self.setup['replacement']['implemented'])

    def test_package_scope_is_staging_only_and_contract_is_fixed(self):
        self.assertEqual(self.setup['scope'], 'staging_only')
        target = self.setup['target']
        self.assertEqual(target['vm_id'], '00000000-0000-0000-0000-000000000001')
        self.assertEqual(target['vm_name'], 'ExampleVM')
        self.assertTrue(target['staging_path'].endswith('network-auto.pending.ps1'))
        self.assertTrue(target['installed_path'].endswith('network-auto.ps1'))
        self.assertIn('not a component backup', self.setup['revert']['state_file'])

    def test_setup_does_not_claim_the_state_backup_is_a_component_backup(self):
        self.assertIn('not a component backup', self.setup['revert']['state_file'])
        self.assertIn('host does not hold', self.setup['revert']['component'])

    def test_payload_keeps_ascii_and_declares_the_repair_gate(self):
        data = PAYLOAD.read_bytes()
        data.decode('ascii')
        text = data.decode('ascii')
        self.assertIn('function Repair-NetworkBinding', text)
        self.assertIn('if ($null -eq $config) { $config = Repair-NetworkBinding $repairReason }', text)
        self.assertIn("'Local\\ACMA-NetworkAuto-'", text)


if __name__ == '__main__':
    unittest.main()
