"""Screenshot replies reference registered captures; they never drive the VM."""
import unittest
from unittest.mock import patch
import test_console as support
from acma.console_service import Console,create_app
from acma.control import Store
from acma.deep_agent import ToolBridge
from acma.model_session import RequestSettings


class ScreenshotReplyTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def capture(self):
        from PIL import Image
        path=self.path/'runtime/p1-control/test.png';path.parent.mkdir(parents=True,exist_ok=True)
        Image.new('RGB',(40,30),'blue').save(path)
        original=self.ledger.create_task('旧截图任务')
        return self.ledger.add_artifact(original,None,path,captured_at='2026-01-01T00:00:00+00:00')

    def bridge(self):
        control=Store(self.path/'control');control.set_mode('paused')
        task=self.ledger.create_task('把上次截图给我看')
        return ToolBridge(control,self.ledger,task,'把上次截图给我看',RequestSettings())

    def test_reply_preserves_origin_timestamp_and_idempotency_without_plan(self):
        with patch('acma.conversation.ROOT',self.path):
            capture=self.capture();bridge=self.bridge()
            args={'text':'这是上次保存的截图，不是当前桌面。','artifact_ids':[capture]}
            result=bridge.call('reply','reply_with_screenshots',args)
            self.assertTrue(result['reply_sent']);self.assertFalse(result['task_completed'])
            self.assertTrue(bridge.call('reply','reply_with_screenshots',args)['replayed_result_only'])
            messages=self.ledger.task_messages(bridge.task_id)
            self.assertEqual(len(messages),2)
            screenshot=messages[-1]['screenshots'][0]
            self.assertEqual(screenshot['time'],'2026-01-01T00:00:00+00:00')
            self.assertNotEqual(screenshot['task_id'],bridge.task_id)
            self.assertNotIn('path',screenshot)
            self.assertEqual(bridge.control.mode(),'paused');self.assertFalse(bridge.runtime_started)
            with bridge.control.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],0)

    def test_invalid_missing_deleted_and_partial_ids_send_no_message(self):
        with patch('acma.conversation.ROOT',self.path):
            capture=self.capture();bridge=self.bridge()
            for index,ids in enumerate([[],[capture,capture],['../../private'],[capture,'missing']]):
                reply=bridge.call(str(index),'reply_with_screenshots',{'text':'看图','artifact_ids':ids})
                self.assertIn('error',reply)
            self.assertEqual(len(self.ledger.task_messages(bridge.task_id)),1)
            self.ledger.artifact(capture).unlink()
            self.assertIn('error',bridge.call('deleted','reply_with_screenshots',{'text':'看图','artifact_ids':[capture]}))

    def test_picture_reply_does_not_finish_a_computer_task(self):
        from test_p3 import plan
        from test_model_session import FakeDispatcher
        with patch('acma.conversation.ROOT',self.path):
            capture=self.capture();bridge=self.bridge();bridge.control.set_mode('running')
            bridge.engine.dispatcher=FakeDispatcher(bridge.control)
            self.assertTrue(bridge.call('plan','create_plan',plan())['accepted'])
            result=bridge.call('reply','reply_with_screenshots',{'text':'步骤说明，任务仍未完成。','artifact_ids':[capture]})
            self.assertTrue(result['reply_sent']);self.assertFalse(result['task_completed'])
            self.assertFalse(bridge.finished);self.assertTrue(bridge.engine.contract)
            self.assertIsNone(bridge.engine.completion_review)

    def test_sdk_tool_screenshot_reply_can_end_direct_dialogue_without_finish(self):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        with patch('acma.conversation.ROOT',self.path):
            seen=[]
            # 2C-B1a2：available_screenshots 只列本任务截图，
            # 所以这里先把截图登记在即将执行的任务名下，再让模型引用它。
            control=Store(self.path/'control');control.set_mode('paused')
            task=Console(self.ledger,control).submit('显示上次截图')
            from PIL import Image
            shot=self.path/'runtime/p1-control/task-shot.png'
            shot.parent.mkdir(parents=True,exist_ok=True)
            Image.new('RGB',(40,30),'blue').save(shot)
            capture=self.ledger.add_artifact(task,None,shot,captured_at='2026-01-01T00:00:00+00:00')

            class Model(BaseChatModel):
                @property
                def _llm_type(self):return 'screenshot-reply-test'
                def bind_tools(self,tools,**kwargs):
                    self_schema=next(t.tool_call_schema.model_json_schema() for t in tools if t.name=='reply_with_screenshots')
                    assert {'text','artifact_ids'}<=set(self_schema['properties'])
                    return self
                def _generate(self,messages,**kwargs):
                    seen.append(messages)
                    message=AIMessage(content='',tool_calls=[{'id':'reply-1','name':'reply_with_screenshots','args':{'text':'这张是之前的蓝色测试截图。','artifact_ids':[capture]}}]) if len(seen)==1 else AIMessage(content='')
                    return ChatResult(generations=[ChatGeneration(message=message)])
            console=Console(self.ledger,control)
            with patch('acma.deep_agent.provider_model',return_value=Model()):console.run_task(task,'显示上次截图')
            self.assertEqual(self.ledger.task(task)['state'],'answered')
            replies=[m for m in self.ledger.task_messages(task) if m['role']=='assistant']
            self.assertEqual(len(replies),1);self.assertEqual(replies[0]['screenshots'][0]['id'],capture)
            self.assertEqual(len(seen),1)
            self.assertEqual(control.mode(),'paused')
            self.assertTrue(any(capture in m.text for m in seen[0]))

    def test_message_api_serves_screenshot_and_clear_revokes_reference(self):
        from fastapi.testclient import TestClient
        with patch('acma.conversation.ROOT',self.path):
            capture=self.capture();bridge=self.bridge()
            bridge.call('reply','reply_with_screenshots',{'text':'旧截图','artifact_ids':[capture]})
            with TestClient(create_app(Console(self.ledger,bridge.control),start_worker=False)) as client:
                message=client.get('/api/tasks/'+bridge.task_id+'/messages').json()[-1]
                self.assertEqual(client.get(message['screenshots'][0]['url']).status_code,200)
                self.ledger.clear_history()
                self.assertEqual(client.get(message['screenshots'][0]['url']).status_code,404)


if __name__=='__main__':unittest.main()
