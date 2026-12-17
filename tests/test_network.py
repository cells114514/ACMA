import json
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from acma.network import candidates, refresh
_spec = importlib.util.spec_from_file_location('network_test_remote', Path(__file__).resolve().parents[1] / 'scripts/cua_remote.py')
cua_remote = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cua_remote)


def inventory(*peers):
    return {'host_address': '10.46.160.1', 'prefix_length': 20,
            'neighbors': [{'address': ip, 'mac': '00-15-5D-2A-01-00'} for ip in peers]}


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'connection.json'
        self.config = {'address': '10.41.186.212', 'host_address': '10.41.176.1',
                       'host_key': 'original pinned key', 'vm_id': 'fixed', 'user_sid': 'fixed-sid'}
        self.path.write_text(json.dumps(self.config), encoding='utf-8')

    def remote(self, accepted=()):
        class Fake:
            def __init__(self): self.calls = []
            def request(self, config, operation, **kwargs):
                self.calls.append((config, operation, kwargs))
                if config['address'] not in accepted: raise ValueError('Host-key or guest identity mismatch')
                return {'verified': True}
        return Fake()

    def test_fixed_link_checks_pin_without_default_switch_fallback(self):
        config = dict(self.config, network_mode='internal_static',
                      host_address='192.168.250.1', address='192.168.250.2')
        self.path.write_text(json.dumps(config), encoding='utf-8')
        remote = self.remote([config['address']])
        result, evidence = refresh(remote, config, self.path, self.fail)
        self.assertEqual(result, config)
        self.assertEqual(evidence['status'], 'internal_static_verified')
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            refresh(self.remote(), config, self.path, self.fail)

    def test_rebind_only_authenticated_identity_and_preserve_pin(self):
        r = self.remote(['10.46.171.22'])
        result, evidence = refresh(r, self.config, self.path, lambda: inventory('10.46.171.22'))
        self.assertEqual(result['address'], '10.46.171.22')
        self.assertEqual(result['host_key'], self.config['host_key'])
        self.assertEqual(result['user_sid'], self.config['user_sid'])
        self.assertEqual(evidence['status'], 'rebound')
        self.assertEqual(json.loads(Path(evidence['backup']).read_text()), self.config)
        self.assertEqual(r.calls[0][1:], ('health', {'health_timeout': 6}))
        self.assertEqual(len(r.calls), 1)  # Old address outside current subnet is not retried.

    def test_wrong_host_key_or_sid_never_changes_config(self):
        with self.assertRaisesRegex(ValueError, 'uniquely authenticate'):
            refresh(self.remote(), self.config, self.path, lambda: inventory('10.46.171.22'))
        self.assertEqual(json.loads(self.path.read_text()), self.config)
        self.assertEqual(len(list(self.path.parent.glob('*'))), 1)

    def test_multiple_authenticated_endpoints_are_ambiguous(self):
        with self.assertRaises(ValueError):
            refresh(self.remote(['10.46.171.22', '10.46.171.23']), self.config, self.path,
                    lambda: inventory('10.46.171.22', '10.46.171.23'))
        self.assertEqual(json.loads(self.path.read_text()), self.config)

    def test_no_network_scan_and_filter_wrong_subnet_mac_broadcast_host(self):
        data = inventory('10.41.186.212', '10.46.160.1', '10.46.175.255', '10.46.160.0', '10.46.171.22')
        data['neighbors'].append({'address': '10.46.171.30', 'mac': 'AA-BB-CC-00-11-22'})
        self.assertEqual(candidates(self.config, data), ('10.46.160.1', ['10.46.171.22']))

    def test_missing_neighbor_and_peer_limit_stop_without_probes(self):
        r = self.remote()
        for data in (inventory(), inventory(*['10.46.171.' + str(i) for i in range(1, 10)])):
            with self.assertRaises(ValueError): refresh(r, self.config, self.path, lambda: data)
        self.assertEqual(r.calls, [])

    def test_inventory_unavailable_can_use_existing_authenticated_endpoint(self):
        def unavailable(): raise OSError('inventory unavailable')
        result, evidence = refresh(self.remote([self.config['address']]), self.config, self.path, unavailable)
        self.assertEqual(result, self.config)
        self.assertFalse(evidence['discovery_available'])
        self.assertEqual(len(list(self.path.parent.glob('*'))), 1)

    def test_existing_endpoint_in_current_subnet_does_not_rewrite(self):
        self.config.update(address='10.46.171.22', host_address='10.46.160.1')
        self.path.write_text(json.dumps(self.config))
        _, evidence = refresh(self.remote([self.config['address']]), self.config, self.path, lambda: inventory())
        self.assertEqual(evidence['status'], 'existing_verified')
        self.assertEqual(len(list(self.path.parent.glob('*'))), 1)

    def test_concurrent_change_not_overwritten(self):
        remote = self.remote(['10.46.171.22'])
        original_request = remote.request
        def concurrent(*args, **kwargs):
            self.path.write_text('{"changed_by_human":true}')
            return original_request(*args, **kwargs)
        remote.request = concurrent
        with self.assertRaisesRegex(ValueError, 'changed during'):
            refresh(remote, self.config, self.path, lambda: inventory('10.46.171.22'))
        self.assertTrue(json.loads(self.path.read_text())['changed_by_human'])

    def test_failed_atomic_replace_retains_original(self):
        with patch('acma.network.os.replace', side_effect=OSError('write failure')):
            with self.assertRaises(OSError):
                refresh(self.remote(['10.46.171.22']), self.config, self.path, lambda: inventory('10.46.171.22'))
        self.assertEqual(json.loads(self.path.read_text()), self.config)
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_discovery_transport_retains_strict_pin_and_identity_checks(self):
        config = {**self.config, 'address': '10.46.171.22', 'ssh_config': 'isolated-config',
                  'key': 'original-private-key', 'known_hosts': 'original-known-hosts',
                  'computer': 'pinned-computer','user':'configured-guest'}
        args = cua_remote.ssh_argv(config)
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertIn('HostKeyAlias=' + cua_remote.ALIAS, args)
        self.assertIn('original-private-key', args)
        self.assertEqual(args[args.index('-l')+1],'configured-guest')
        self.assertTrue(any('original-known-hosts' in arg for arg in args))
        reply = {**config, 'request_id': 'read-only-test'}
        cua_remote.validate_reply(config, 'read-only-test', reply)
        for key in ('vm_id', 'computer', 'user_sid'):
            with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                cua_remote.validate_reply(config, 'read-only-test', {**reply, key: 'different'})

    @unittest.skipUnless(os.name == 'nt', 'PowerShell function contract test')
    def test_guest_pure_functions_with_mocked_network_no_system_mutation(self):
        root = Path(__file__).resolve().parents[1]
        harness = r'''
$ErrorActionPreference='Stop'
$utf8=[Text.UTF8Encoding]::new($false)
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'parse failed'}
foreach($f in $ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst]},$false)){
    Invoke-Expression $f.Extent.Text
}
$line='restrict,from="10.41.176.1",command="powershell ssh-entry.ps1" ssh-ed25519 TEST acma-example-controller'
if((Get-KeyLine $line) -cne $line){throw 'line changed'}
if((Get-KeyTemplateHash $line) -cne (Get-KeyTemplateHash ($line.Replace('10.41.176.1','10.46.160.1')))){throw 'source changes key identity'}
if((Get-KeyTemplateHash $line) -ceq (Get-KeyTemplateHash ($line.Replace('TEST','CHANGED')))){throw 'key change not detected'}
$refused=$false;try{Get-KeyLine ($line+"`n"+$line)|Out-Null}catch{$refused=$true}
if(-not $refused){throw 'ambiguous keys accepted'}
function Get-NetAdapter { [pscustomobject]@{InterfaceGuid='fixed-adapter';Status='Up';ifIndex=7} }
$script:gateway='10.46.160.1'
function Get-NetRoute { [pscustomobject]@{InterfaceIndex=7;NextHop=$script:gateway} }
function Get-NetIPAddress { [pscustomobject]@{IPAddress='10.46.171.22';AddressState='Preferred';PrefixLength=20} }
$n=Get-Network 'fixed-adapter'
if($n.gateway -ne '10.46.160.1' -or $n.address -ne '10.46.171.22'){throw 'discovery wrong'}
$script:gateway='8.8.8.8';$refused=$false
try{Get-Network 'fixed-adapter'|Out-Null}catch{$refused=$true}
if(-not $refused){throw 'public gateway accepted'}
$script:gateway='10.41.176.1';$refused=$false
try{Get-Network 'fixed-adapter'|Out-Null}catch{$refused=$true}
if(-not $refused){throw 'wrong subnet accepted'}
$refused=$false;try{Get-Network 'other-adapter'|Out-Null}catch{$refused=$true}
if(-not $refused){throw 'adapter mismatch accepted'}
'guest function checks OK; no install, firewall, task or service commands executed'
'''
        script = self.path.parent / 'function-test.ps1'
        script.write_text(harness, encoding='utf-8-sig')
        env = os.environ.copy()
        ps = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        env = {key: value for key, value in env.items() if key.casefold() != 'psmodulepath'}
        env['PSModulePath'] = str(ps.parent / 'Modules')
        process = subprocess.run([str(ps), '-NoProfile', '-NonInteractive', '-File', str(script),
                                  str(root / 'scripts/guest_network_auto.ps1')], env=env,
                                 capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(process.returncode, 0, process.stderr.decode(errors='replace'))

    @unittest.skipUnless(os.name == 'nt', 'Windows PowerShell error-report regression')
    def test_early_installer_failure_is_reported_before_state_directory_exists(self):
        source = (Path(__file__).resolve().parents[1] / 'scripts/guest_network_auto.ps1').read_text(encoding='utf-8')
        # Execute only reporting setup and a deliberate failure, no guest/admin code.
        prefix = source.split('$transport =', 1)[0]
        script = self.path.parent / 'early-failure.ps1'
        script.write_text(prefix + "\n$RunId='1234567890abcdef1234567890abcdef'\n$phase='synthetic_early_failure'\nthrow 'controlled failure before state directory'\n", encoding='utf-8-sig')
        process = self.run_powershell(script)
        self.assertEqual(process.returncode, 1)
        report = json.loads((self.path.parent / 'network-auto-report-1234567890abcdef1234567890abcdef.json').read_text(encoding='utf-8'))
        self.assertEqual(report['phase'], 'synthetic_early_failure')
        self.assertEqual(report['error'], 'controlled failure before state directory')
        self.assertGreater(report['line'], 0)
        self.assertFalse(report['completed'])

    def run_powershell(self, script, *args):
        env = {k: v for k, v in os.environ.items() if k.casefold() != 'psmodulepath'}
        ps = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        env['PSModulePath'] = str(ps.parent / 'Modules')
        return subprocess.run([str(ps), '-NoProfile', '-NonInteractive', '-File', str(script), *args],
                              capture_output=True, env=env, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)

    @unittest.skipUnless(os.name == 'nt', 'Windows PowerShell diagnostic mode regression')
    def test_diagnostic_branch_reports_partial_state_without_mutating_it(self):
        root = Path(__file__).resolve().parents[1]
        harness = r'''
$ErrorActionPreference='Stop'; $utf8=[Text.UTF8Encoding]::new($false)
$script:reportDirectory=$PSScriptRoot
$RunId='abcdef1234567890abcdef1234567890ab'
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$tokens,[ref]$errors)
foreach($f in $ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst]},$false)){Invoke-Expression $f.Extent.Text}
$authorized=Join-Path $PSScriptRoot 'fake-authorized-keys'
[IO.File]::WriteAllText($authorized,'restrict,from="10.41.176.1",command="powershell ssh-entry.ps1" ssh-ed25519 TEST acma-example-controller')
$configPath=Join-Path $PSScriptRoot 'nonexistent-state-config'
$directory=Join-Path $PSScriptRoot 'nonexistent-state-directory'
$taskName='ACMA-NetworkBinding'
function Get-Network { throw 'simulated network query unavailable' }
function Get-Service { [pscustomobject]@{Name='sshd';Status='Stopped';StartType='Automatic'} }
function Get-Process { }
function Get-NetFirewallRule { [pscustomobject]@{Name=$taskName;Direction='Inbound';Action='Allow';Enabled='True'} }
function Get-NetFirewallPortFilter { [pscustomobject]@{Protocol='TCP';LocalPort=22} }
function Get-NetFirewallAddressFilter { [pscustomobject]@{RemoteAddress=@('10.41.176.1')} }
function Get-ScheduledTask { }
function Register-ScheduledTask { throw 'DIAGNOSTIC ATTEMPTED TASK MUTATION' }
function Set-NetFirewallRule { throw 'DIAGNOSTIC ATTEMPTED FIREWALL MUTATION' }
function Start-Service { throw 'DIAGNOSTIC ATTEMPTED SERVICE MUTATION' }
$branch=$ast.FindAll({param($n) $n -is [System.Management.Automation.Language.IfStatementAst] -and $n.Clauses[0].Item1.Extent.Text -ceq '$DiagnoseOnly' -and $n.Clauses[0].Item2.Extent.Text.Contains('installs_task=')},$false)
if(@($branch).Count -ne 1){throw 'Expected unique diagnostic branch'}
& ([scriptblock]::Create($branch[0].Clauses[0].Item2.Extent.Text.Trim().Substring(1).TrimEnd().TrimEnd('}')))
'''
        script = self.path.parent / 'diagnostic-test.ps1'
        script.write_text(harness, encoding='utf-8-sig')
        process = self.run_powershell(script, str(root / 'scripts/guest_network_auto.ps1'))
        self.assertEqual(process.returncode, 0, process.stderr.decode(errors='replace'))
        report = json.loads((self.path.parent / 'network-auto-report-abcdef1234567890abcdef1234567890ab.json').read_text(encoding='utf-8'))
        self.assertEqual(report['mode'], 'diagnose_only')
        self.assertEqual(report['errors'][0]['probe'], 'network')
        self.assertFalse(report['task_exists'])
        self.assertFalse(report['config_exists'])
        self.assertEqual(report['key_source'], '10.41.176.1')
        self.assertEqual(report['firewall']['sources'], ['10.41.176.1'])
        self.assertFalse((self.path.parent / 'nonexistent-state-directory').exists())
        self.assertIn('10.41.176.1', (self.path.parent / 'fake-authorized-keys').read_text())


if __name__ == '__main__': unittest.main()
