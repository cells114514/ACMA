"""No real lifecycle changes: receipts, fixed identity and native routing."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.vm_tools import VMTools, definitions, MUTATE, READ
from acma.tool_library import ToolLibrary
from acma.control import VM_ID, Store
from acma.conversation import ConversationStore
from acma.deep_agent import ToolBridge
from acma.model_session import RequestSettings


class VMTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.vm=VMTools(self.root/'vm')

    def test_catalog_and_docs_have_no_arbitrary_host_target(self):
        library=ToolLibrary()
        self.assertTrue(READ|MUTATE <= set(library.definitions))
        for tool in definitions():
            self.assertFalse({'vm_id','command','script','force'} & set(tool['parameters']['properties']))
            self.assertIn('parameters',library.describe(tool['name']))

    def test_receipt_survives_restart_and_pending_prevents_second_launch(self):
        with patch('acma.vm_tools.subprocess.Popen',return_value=Mock(pid=123)) as launch, \
                patch('acma.vm_tools.exited_process_evidence',return_value='alive'):
            result=self.vm.call('vm_restart',{})
            self.assertEqual(result['state'],'running')
            request=json.loads(next(self.vm.directory.glob('*.request.json')).read_text(encoding='utf-8'))
            self.assertEqual(request['vm_id'],VM_ID)
            again=VMTools(self.vm.directory)
            refused=again.call('vm_shutdown',{})
            self.assertEqual(refused['state'],'refused');self.assertEqual(launch.call_count,1)
            self.assertEqual(again.status(result['operation_id'])['state'],'running')
            _,output=self.vm.paths(result['operation_id'])
            output.write_text(json.dumps({'state':'unknown','operation_id':result['operation_id']}),encoding='utf-8')
            self.assertEqual(again.call('vm_start',{})['state'],'refused')
            self.assertEqual(launch.call_count,1)

    def test_worker_exit_without_receipt_is_unknown_and_still_fenced(self):
        with patch('acma.vm_tools.subprocess.Popen',return_value=Mock(pid=123)) as launch, \
                patch('acma.vm_tools.exited_process_evidence',return_value='alive') as worker:
            result=self.vm.call('vm_shutdown',{})
            identifier=result['operation_id']
            reopened=VMTools(self.vm.directory)
            worker.return_value='exited'
            status=reopened.call('vm_operation_status',{'operation_id':identifier})
            self.assertEqual((status['state'],status['worker_state']),('unknown','exited'))
            self.assertFalse(status['retry_action'])
            self.assertEqual(reopened.call('vm_start',{})['state'],'refused')
            worker.return_value='unknown'
            self.assertEqual(reopened.status(identifier)['worker_state'],'unknown')
            self.assertEqual(reopened.status(identifier)['state'],'unknown')
            self.assertEqual(launch.call_count,1)

    def test_reused_pid_is_not_the_original_worker(self):
        identifier='a'*32
        request,_=self.vm.paths(identifier)
        request.write_text(json.dumps({
            'tool':'vm_shutdown','started_at':'2026-12-04T00:00:00+00:00',
            'launched':True,'pid':123,'worker_started_at':1000.0,
        }),encoding='utf-8')
        with patch('acma.vm_tools.exited_process_evidence',return_value='alive'), \
                patch('acma.vm_tools.process_started_at',return_value=1001.0):
            status=self.vm.status(identifier)
        self.assertEqual((status['state'],status['worker_state']),('unknown','exited'))

    def test_launch_failure_is_explicit_unsent(self):
        with patch('acma.vm_tools.subprocess.Popen',side_effect=OSError('not installed')):
            result=self.vm.call('vm_start',{})
        self.assertEqual(result['state'],'refused');self.assertFalse(result['dispatched'])
        self.assertEqual(self.vm.pending(),[])

    def test_completed_receipt_does_not_dispatch_again_on_read(self):
        with patch('acma.vm_tools.subprocess.Popen',return_value=Mock(pid=123)) as launch:
            result=self.vm.call('vm_save',{})
            _,output=self.vm.paths(result['operation_id'])
            output.write_text(json.dumps({'state':'succeeded','after':{'state':'Saved'}}),encoding='utf-8')
            read=self.vm.call('vm_operation_status',{'operation_id':result['operation_id']})
            self.assertEqual(read['after']['state'],'Saved');self.assertEqual(launch.call_count,1)
            self.assertEqual(self.vm.pending(),[])

    def test_invalid_refs_never_launch(self):
        with patch('acma.vm_tools.subprocess.Popen') as launch:
            for identifier in ('../secret','', 'x'*32):
                with self.assertRaises(ValueError):self.vm.status(identifier)
            with self.assertRaises(ValueError):self.vm.call('vm_restore_checkpoint',{'checkpoint_id':'bad'})
            launch.assert_not_called()

    def bridge(self):
        from test_p3 import plan
        control=Store(self.root/'control');control.set_mode('running')
        history=ConversationStore(self.root/'chat')
        identifier=history.create_task('查看虚拟机')
        bridge=ToolBridge(control,history,identifier,'查看虚拟机',RequestSettings())
        bridge.vm_tools=self.vm
        self.assertTrue(bridge.call('plan','create_plan',plan())['accepted'])
        return bridge

    def test_native_vm_call_does_not_use_desktop_dispatcher(self):
        bridge=self.bridge()
        with patch.object(self.vm,'call',return_value={'state':'succeeded','dispatched':False,'after':{'state':'Running'}}),patch.object(bridge.engine.agent,'call') as desktop:
            result=bridge.call('read','vm_status',{})
            self.assertEqual(result['verification']['status'],'confirmed')
            self.assertEqual(bridge.engine.evidence_watermark(),result['event_id'])
            desktop.assert_not_called()

    def test_shutdown_finish_uses_host_evidence_without_guest_capture(self):
        bridge=self.bridge();bridge.vm_used=True
        bridge.engine.plan_state.data['steps'][0]['status']='completed'
        with patch.object(self.vm,'call',return_value={'state':'succeeded','dispatched':False,'after':{'state':'Off'}}),patch.object(bridge,'capture_boundaries') as capture:
            review=bridge.call('finish1','finish',{})['completion_review']
            self.assertEqual(bridge.phase(),'verify')
            result=bridge.call('finish2','finish',{'review_id':review['review_id'],'verdict':'passed','reason':'已确认Off', 'evidence_ids':review['evidence_ids']})
            self.assertTrue(result['verified']);self.assertTrue(bridge.finished)
            capture.assert_not_called()

    def test_unresolved_vm_operation_cannot_finish_or_send_guest_input(self):
        bridge=self.bridge();bridge.vm_used=True
        with patch.object(self.vm,'pending',return_value=[{'state':'unknown'}]),patch.object(bridge.engine.agent,'call') as desktop:
            self.assertIn('终态',bridge.call('finish','finish',{})['error'])
            self.assertIn('未决',bridge.call('input','list_apps',{})['error'])
            desktop.assert_not_called()

    def test_running_is_waiting_evidence_not_completion(self):
        bridge=self.bridge()
        with patch.object(self.vm,'call',return_value={'state':'running','operation_id':'a'*32}):
            result=bridge.call('start','vm_start',{})
        self.assertEqual(result['verification']['status'],'waiting')
        with self.assertRaises(ValueError):
            bridge.engine.plan_state.update_step('observe','completed',[result['event_id']],'not yet')

    def test_host_permission_refusal_is_not_unknown_dispatch(self):
        bridge=self.bridge()
        with patch.object(self.vm,'call',return_value={'state':'refused','dispatched':False,'error':'Host permission required'}):
            result=bridge.call('start','vm_start',{})
        self.assertFalse(result['dispatched'])
        self.assertEqual(result['verification']['status'],'refused')
        self.assertEqual(bridge.dispatch_count,0)

    def test_vm_write_is_blocked_while_paused(self):
        bridge=self.bridge();bridge.control.set_mode('paused')
        with patch.object(self.vm,'call') as dispatch:
            result=bridge.call('start','vm_start',{})
            self.assertIn('未运行',result['error']);dispatch.assert_not_called()

    def test_changed_goal_invalidates_host_review(self):
        bridge=self.bridge();bridge.vm_used=True
        with patch.object(self.vm,'call',return_value={'state':'succeeded','after':{'state':'Off'}}):
            review=bridge.call('review','finish',{})['completion_review']
        bridge.engine.user_requests.append('new goal')
        result=bridge.call('complete','finish',{'review_id':review['review_id'],'verdict':'passed','reason':'stale','evidence_ids':review['evidence_ids']})
        self.assertIn('变化',result['error']);self.assertFalse(bridge.finished)

    def test_receipt_wait_returns_terminal_without_new_dispatch(self):
        with patch.object(self.vm,'status',side_effect=[{'state':'running'},{'state':'running'},{'state':'succeeded'}]),patch('acma.vm_tools.time.sleep') as sleep,patch('acma.vm_tools.subprocess.Popen') as launch:
            result=self.vm.wait_status('a'*32)
        self.assertEqual(result['state'],'succeeded');self.assertEqual(sleep.call_count,2)
        launch.assert_not_called()

    def test_receipt_wait_is_bounded_and_pause_interrupts_it(self):
        clock=[0.0]
        def sleep(seconds):clock[0]+=seconds
        with patch.object(self.vm,'status',return_value={'state':'running'}),patch('acma.vm_tools.time.monotonic',side_effect=lambda:clock[0]),patch('acma.vm_tools.time.sleep',side_effect=sleep):
            result=self.vm.wait_status('a'*32,seconds=20)
            self.assertEqual(result['waited_seconds'],20)
            clock[0]=0
            interrupted=self.vm.wait_status('a'*32,wait_guard=lambda:False)
            self.assertTrue(interrupted['wait_interrupted']);self.assertEqual(clock[0],0)

    def test_unknown_receipt_is_returned_without_wait_or_retry(self):
        with patch.object(self.vm,'status',return_value={'state':'unknown'}),patch('acma.vm_tools.time.sleep') as sleep:
            result=self.vm.wait_status('a'*32)
        self.assertEqual(result['state'],'unknown');sleep.assert_not_called()


if __name__=='__main__':unittest.main()
