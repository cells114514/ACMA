import test_console as support
import unittest
from test_p3 import plan
from test_model_session import FakeDispatcher
from acma.control import VM_ID
from acma.console_service import Console
from acma.reconciliation import pending,reconcile


class ReconciliationTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge

    def unknown(self,bridge,error='transport timeout'):
        s=bridge.control;s.set_mode('running')
        i=s.submit({'vm_id':VM_ID,'kind':'desktop','tool':'launch_app','arguments':{'name':'notepad.exe'}},'old-task')
        s.finish(i,'unknown',{'effect':'unknown','error':error})
        return i

    def test_submission_accepts_pending_without_dispatch_or_resolution(self):
        b=self.bridge();i=self.unknown(b)
        c=Console(self.ledger,b.control);c.worker_ready=True
        task=c.submit('新任务')
        self.assertIsNotNone(self.ledger.task(task))
        self.assertEqual(b.control.get(i)['state'],'unknown')
        self.assertEqual(c.runtime.status()['pending_events'],1)

    def test_pending_is_pinned_and_recovery_plan_allowed(self):
        b=self.bridge();i=self.unknown(b)
        # 2C-B1a2：模型上下文只看到本任务的未决动作；其他任务的未决动作不再注入。
        self.assertEqual(b.state()['pending_actions'],[])
        # 但全局安全门仍然生效：存在任何未决动作时不得派发新动作。
        self.assertEqual(len(pending(b.control)),1)
        self.assertTrue(b.call('plan','create_plan',plan())['accepted'])
        self.assertEqual(b.call('inspect','inspect_pending_actions',{})['pending_actions'][0]['id'],i)
        refused=b.call('write','launch_app',{'name':'notepad.exe'})
        self.assertFalse(refused['dispatched'])
        self.assertIn('pending_actions',refused['error'])
        self.assertIn('pending_actions',b.call('finish','finish',{})['error'])

    def test_explicit_no_send_resolves_failed_and_requests_normal_resume(self):
        b=self.bridge();i=self.unknown(b,'foreground_unavailable: exact target unavailable; no mouse input was sent')
        result=b.call('resolve','reconcile_action',dict(action_id=i,outcome='failed',reason='原回执明确说明没有发送鼠标输入',evidence_ids=[]))
        self.assertEqual(result['outcome'],'failed')
        self.assertEqual(result['pending_actions'],[])
        self.assertEqual(b.control.mode(),'resume_requested')
        self.assertTrue(b.needs_observation)
        self.assertIn('resolution',b.control.get(i)['result'])

    def test_no_send_cannot_be_success(self):
        b=self.bridge();i=self.unknown(b,'foreground_unavailable: no mouse input was sent')
        with self.assertRaises(ValueError):reconcile(b.control,i,'succeeded','不能把未发送的动作记为已经成功',[],[])
        self.assertEqual(b.control.get(i)['state'],'unknown')

    def test_unknown_requires_real_evidence_and_cannot_erase_running(self):
        b=self.bridge();i=self.unknown(b)
        with self.assertRaises(ValueError):reconcile(b.control,i,'failed','没有任何证据不能解除未知动作状态',[],[])
        with self.assertRaises(ValueError):reconcile(b.control,i,'failed','凭空填写的编号不能用于对账', [1],[])
        b.control.finish(i,'running',{})
        with self.assertRaises(ValueError):reconcile(b.control,i,'failed','运行中的动作不能被标记失败',[],[])

    def test_fresh_guest_read_is_allowed_and_model_can_reconcile(self):
        b=self.bridge();i=self.unknown(b)
        b.engine.dispatcher=FakeDispatcher(b.control)
        b.call('plan','create_plan',plan())
        result=b.call('read','list_windows',{'app':''})
        self.assertIn('event_id',result)
        # Explicitly create a successful real queue observation, rather than
        # treating FakeDispatcher's synthetic return as execution evidence.
        observed=b.control.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_windows','arguments':{}},b.task_id)
        b.control.finish(observed,'succeeded',{'windows':[]})
        ledger=[{'event_id':1,'call':{'tool':'list_windows'},'result':{'action_id':observed}}]
        result=reconcile(b.control,i,'failed','成功读取的新窗口列表中没有旧操作应产生的窗口', [1],ledger)
        self.assertEqual(result['attribution'],'model_judgment_from_readonly_evidence')
        self.assertEqual(pending(b.control),[])

    def test_cached_or_nonread_evidence_rejected(self):
        b=self.bridge();i=self.unknown(b)
        for tool,value in [('click',{}),('list_windows',{'readback_source':'cached_observation'})]:
            with self.assertRaises(ValueError):reconcile(b.control,i,'failed','缓存或写入回执不能用于新鲜只读对账',[1],[{'event_id':1,'call':{'tool':tool},'result':value}])

    def test_queue_write_guard_even_if_mode_manually_running(self):
        b=self.bridge();self.unknown(b);b.control.set_mode('running')
        with self.assertRaisesRegex(ValueError,'Unresolved'):
            b.control.submit({'vm_id':VM_ID,'kind':'desktop','tool':'launch_app','arguments':{'name':'notepad.exe'}},b.task_id)

    def test_partial_reconciliation_keeps_other_pending_and_no_resume(self):
        b=self.bridge();first=self.unknown(b,'foreground_unavailable: no mouse input was sent')
        # Second unknown read may coexist with the earlier unknown write.
        second=b.control.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{}},'old-task')
        b.control.finish(second,'unknown',{'error':'transport timeout'})
        result=b.call('reconcile','reconcile_action',dict(action_id=first,outcome='failed',reason='回执明确说明鼠标输入尚未发送',evidence_ids=[]))
        self.assertEqual([r['id'] for r in result['pending_actions']],[second])
        self.assertEqual(b.control.mode(),'unknown')

    def test_original_running_receipt_finishes_then_inspection_resumes(self):
        b=self.bridge();identifier=self.unknown(b)
        b.call('inspect1','inspect_pending_actions',{})
        b.control.finish(identifier,'succeeded',{'effect':'confirmed'})
        self.assertEqual(b.call('inspect2','inspect_pending_actions',{})['pending_actions'],[])
        self.assertEqual(b.control.mode(),'resume_requested')

    def test_pause_is_not_overridden_by_reconciliation(self):
        b=self.bridge();identifier=self.unknown(b,'foreground_unavailable: no mouse input was sent')
        b.control.set_mode('paused')
        result=b.call('resolve','reconcile_action',dict(action_id=identifier,outcome='failed',reason='暂停期间不能擅自对账恢复控制器',evidence_ids=[]))
        self.assertIn('error',result)
        self.assertEqual(b.control.get(identifier)['state'],'unknown')

    def test_retire_queued_without_dispatch_and_never_cancel_unknown(self):
        b=self.bridge()
        identifier=b.control.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{}},'old-task')
        result=reconcile(b.control,identifier,'cancelled','新任务先撤销尚未派发的旧观察动作',[],[])
        self.assertEqual(result['outcome'],'cancelled')
        self.assertFalse(b.control.get(identifier)['result']['dispatched'])
        unknown=self.unknown(b)
        with self.assertRaises(ValueError):reconcile(b.control,unknown,'cancelled','不能将可能已执行的未知动作取消',[],[])
