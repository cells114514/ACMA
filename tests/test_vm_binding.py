import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from acma import vm_binding as vm


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'guest.local.json'
        self.value={**vm.DEFAULTS,'connection_directory':str(self.root/'connection')}
        self.inventory=lambda:[{'id':self.value['vm_id'],'name':self.value['vm_name'],'state':'Off'}]
    def test_save_is_pending_and_does_not_rebind_running_service(self):
        value={**self.value,'guest_workspace':r'C:\ACMA\Different'}
        before=vm.current()
        result=vm.save(value,vm.revision(vm.load(self.path)),self.path,self.inventory)
        self.assertEqual(vm.current(),before)
        self.assertTrue(result['restart_required']);self.assertFalse(result['connection_check']['ready'])
        self.assertEqual(vm.load(self.path)['guest_workspace'],value['guest_workspace'])
        with self.assertRaisesRegex(ValueError,'变化'):vm.save(value,'old',self.path,self.inventory)
    def test_wrong_inventory_or_invalid_fields_do_not_write(self):
        with self.assertRaises(ValueError):vm.save(self.value,vm.revision(vm.load(self.path)),self.path,lambda:[])
        self.assertFalse(self.path.exists())
        for patch_value in ({'vm_id':'host'},{'guest_workspace':r'\\host\share'},{'guest_workspace':r'C:\ACMA\..\private'},{'guest_user':'u@host'},{'guest_computer':'x\ncommand'},{'extra':'field'}):
            with self.subTest(patch_value=patch_value),self.assertRaises(ValueError):vm.validate({**self.value,**patch_value})
    def connection(self):
        directory=Path(self.value['connection_directory']);directory.mkdir()
        material={name:str(directory/name) for name in ('key','known_hosts','ssh_config')}
        for p in material.values():Path(p).write_text('not-a-real-secret',encoding='utf-8')
        key='ssh-ed25519 fake-public-example'
        Path(material['known_hosts']).write_text(f"acma-{self.value['vm_id'].lower()} {key}\n",encoding='utf-8')
        data={'status':'pinned','vm_id':self.value['vm_id'],'computer':self.value['guest_computer'],'user':self.value['guest_user'],
            'user_sid':'S-1-5-21-111111111-222222222-333333333-1001','address':'192.168.56.10','host_address':'192.168.56.1','host_key':key,**material}
        (directory/'connection.json').write_text(json.dumps(data),encoding='utf-8');return directory,data
    def test_ssh_identity_paths_and_pin_are_checked_without_reading_private_key(self):
        directory,data=self.connection()
        self.assertTrue(vm.check_connection(self.value)['ready'])
        for replacement in ({'user':'wrong'},{'address':'192.168.56.1'},{'key':str(self.root/'outside')},{'host_key':'changed'}):
            (directory/'connection.json').write_text(json.dumps({**data,**replacement}),encoding='utf-8')
            with self.assertRaises(ValueError):vm.check_connection(self.value)
    def test_runtime_paths_isolate_new_vm_without_changing_legacy(self):
        with patch.object(vm,'ACTIVE',dict(vm.DEFAULTS)):self.assertEqual(vm.runtime_path('queue'),vm.ROOT/'runtime/p1-control')
        with patch.object(vm,'ACTIVE',{**vm.DEFAULTS,'vm_id':'00000000-0000-4000-8000-000000000099'}):
            self.assertIn('guests',vm.runtime_path('queue').parts);self.assertNotEqual(vm.runtime_path('queue'),vm.ROOT/'runtime/p1-control')
    def test_backend_construction_does_not_require_ssh_material(self):
        from acma.control import GuestBackend
        with patch.object(vm,'ACTIVE',{**vm.DEFAULTS,'connection_directory':str(self.root/'not-installed')}):
            backend=GuestBackend();self.assertIsNone(backend.config)
            with patch.object(backend.remote,'request') as request:
                with self.assertRaises(FileNotFoundError):backend.request('command_capabilities')
                request.assert_not_called()


class BindingAPITests(unittest.TestCase):
    def test_completed_history_allows_save_but_waiting_task_blocks_it(self):
        from fastapi.testclient import TestClient
        from acma.conversation import ConversationStore
        from acma.console_service import Console,create_app
        from acma.control import Store
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);console=Console(ConversationStore(root/'history'),Store(root/'queue'))
            task=console.submit('completed history')
            event=console.runtime.claim_task(task,'test')
            run=console.runtime.begin(task,event['id'],1)
            with console.history.db() as db:
                db.execute("UPDATE task_runs SET state='verified',snapshot='{}' WHERE id=?",(run,))
                db.execute("UPDATE task_routes SET state='verified' WHERE task_id=?",(task,))
            console.history.task_state(task,'verified',{})
            console.runtime.acknowledge(event['id'])
            with TestClient(create_app(console,start_worker=False)) as client:
                client.get('/');headers={'Origin':'http://testserver'}
                body={'binding':{**vm.current(),'guest_workspace':r'C:\ACMA\New'},'expected_revision':vm.status()['revision']}
                with patch.object(vm,'save',return_value={'ok':True}):
                    self.assertEqual(client.post('/api/vm/config',json=body,headers=headers).status_code,200)
                    console.submit('waiting task')
                    self.assertEqual(client.post('/api/vm/config',json=body,headers=headers).status_code,409)

    def test_api_write_requires_cookie_idle_and_no_unresolved_actions(self):
        from fastapi.testclient import TestClient
        from acma.conversation import ConversationStore
        from acma.console_service import Console,create_app
        from acma.control import Store,VM_ID
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);console=Console(ConversationStore(root/'history'),Store(root/'queue'))
            with TestClient(create_app(console,start_worker=False)) as client:
                body={'binding':vm.current(),'expected_revision':vm.status()['revision']}
                self.assertEqual(client.post('/api/vm/config',json=body).status_code,403)
                client.get('/');headers={'Origin':'http://testserver'}
                with patch.object(vm,'save',return_value={'ok':True}) as save:
                    self.assertEqual(client.post('/api/vm/config',json=body,headers=headers).status_code,200)
                    save.assert_called_once()
                console.active=object()
                self.assertEqual(client.post('/api/vm/config',json=body,headers=headers).status_code,409);console.active=None
                action=console.control.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{}})
                self.assertEqual(client.post('/api/vm/config',json=body,headers=headers).status_code,409)
    def test_pending_binding_blocks_new_task_without_invoking_model(self):
        from acma.conversation import ConversationStore
        from acma.console_service import Console
        from acma.control import Store
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);console=Console(ConversationStore(root/'history'),Store(root/'queue'))
            with patch.object(vm,'status',return_value={'restart_required':True}):
                with self.assertRaisesRegex(ValueError,'旧客户机'):console.submit('task')
            self.assertEqual(console.history.snapshot()['tasks'],[])
