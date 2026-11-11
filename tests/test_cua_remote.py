import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('cua_remote', Path(__file__).resolve().parents[1] / 'scripts/cua_remote.py')
remote = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remote)


class GuestTransportBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.private = Path(self.temp.name)
        self.config = {
            'status': 'pinned', 'vm_id': remote.VM_ID, 'user': 'guestuser',
            'computer': 'ACMA-GUEST', 'user_sid': 'S-1-5-21-111111111-222222222-333333333-1001',
            'address': '10.41.186.212', 'host_address': '10.41.176.1',
            'host_key': 'ssh-ed25519 test-public-key',
        }
        for key in ('key', 'known_hosts', 'ssh_config'):
            location = self.private / key
            location.write_text('', encoding='utf-8')
            self.config[key] = str(location)
        Path(self.config['known_hosts']).write_text(f"{remote.ALIAS} {self.config['host_key']}\n", encoding='utf-8')
        self.path = self.private / 'connection.json'
        self.guard = patch.object(remote, 'PRIVATE', self.private)
        self.guard.start()
        self.addCleanup(self.guard.stop)

    def load(self):
        self.path.write_text(json.dumps(self.config), encoding='utf-8')
        return remote.load_connection(self.path)

    def test_guest_binding_and_pinned_key_accepted(self):
        self.assertEqual(self.load()['address'], '10.41.186.212')

    def test_host_and_loopback_targets_rejected(self):
        for address in ('10.41.176.1', '127.0.0.1', '0.0.0.0', '169.254.1.2', '8.8.8.8'):
            with self.subTest(address=address):
                self.config['address'] = address
                with self.assertRaises(ValueError):
                    self.load()

    def test_unpinned_setup_cannot_connect(self):
        self.config['status'] = 'pending'
        with self.assertRaises(ValueError):
            self.load()

    def test_pin_tampering_rejected(self):
        Path(self.config['known_hosts']).write_text('wrong-host ssh-ed25519 other\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.load()

    def test_response_cannot_claim_different_guest_or_user(self):
        original = {key: self.config[key] for key in ('vm_id', 'computer', 'user_sid')}
        original['request_id'] = 'abc'
        remote.validate_reply(self.config, 'abc', original)
        for key in ('vm_id', 'computer', 'user_sid', 'request_id'):
            reply = dict(original, **{key: 'wrong'})
            with self.subTest(key=key), self.assertRaises(ValueError):
                remote.validate_reply(self.config, 'abc', reply)

    def test_timeout_has_one_dispatch_and_records_unknown(self):
        with patch.object(remote, 'ARTIFACTS', self.private / 'audit'), patch.object(
            remote.subprocess, 'run', side_effect=remote.subprocess.TimeoutExpired('ssh.exe', 40)
        ) as run:
            with self.assertRaises(remote.subprocess.TimeoutExpired):
                remote.request(self.config, 'health')
            self.assertEqual(run.call_count, 1)
            audits = list((self.private / 'audit').glob('*.audit.json'))
            self.assertEqual(json.loads(audits[0].read_text(encoding='utf-8'))['state'], 'failed_or_unknown_no_retry')

    def test_arbitrary_shell_operation_refused_before_dispatch(self):
        with patch.object(remote.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                remote.request(self.config, 'shell')
            run.assert_not_called()

    def test_key_material_outside_private_directory_refused(self):
        self.config['key'] = str(Path(__file__).resolve())
        with self.assertRaises(ValueError):
            self.load()

    def test_known_hosts_path_spaces_survive_openssh_option_parser(self):
        config = dict(self.config, known_hosts=str(self.private / 'ExampleUser' / 'known_hosts'))
        argv = remote.ssh_argv(config)
        option = next(value for value in argv if value.startswith('UserKnownHostsFile='))
        self.assertEqual(option, 'UserKnownHostsFile="' + Path(config['known_hosts']).as_posix() + '"')
        self.assertIn('StrictHostKeyChecking=yes', argv)

    def test_independent_file_read_uses_guest_transport_and_utf8(self):
        def completed(argv, **kwargs):
            self.assertEqual(argv[0], 'ssh.exe')
            self.assertFalse(kwargs.get('shell', False))
            self.assertEqual(kwargs['encoding'], 'utf-8')
            sent = json.loads(kwargs['input'])
            self.assertEqual(sent['op'], 'read_test_file')
            self.assertEqual(sent['path'], 'C:\\Users\\guestuser\\Desktop\\ACMA-Cua-P1-123.txt')
            reply = {key: self.config[key] for key in ('vm_id', 'computer', 'user_sid')}
            reply.update(request_id=sent['request_id'], content='中文 ABC', exit_code=0)
            return remote.subprocess.CompletedProcess(argv, 0, json.dumps(reply, ensure_ascii=False), '')
        with patch.object(remote, 'ARTIFACTS', self.private / 'read-audit'), patch.object(remote.subprocess, 'run', side_effect=completed) as run:
            result = remote.request(self.config, 'read_test_file', arguments={'path': 'C:\\Users\\guestuser\\Desktop\\ACMA-Cua-P1-123.txt'})
            self.assertEqual(result['content'], '中文 ABC')
            self.assertEqual(run.call_count, 1)


if __name__ == '__main__':
    unittest.main()
