"""Direct conversation and user-image paths; no VM or external API calls."""
import base64
import io
import json
import unittest
from unittest.mock import patch
import test_console as support
from acma.console_service import Console,create_app
from acma.control import Store
from acma.user_images import upload,resolve,UserImages


def picture():
    from PIL import Image
    out=io.BytesIO();Image.new('RGB',(80,40),'red').save(out,format='PNG')
    return {'name':'截图.png','data_url':'data:image/png;base64,'+base64.b64encode(out.getvalue()).decode()}


class UserConversationTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def test_upload_is_registered_image_only_and_clear_removes_pixels(self):
        item=upload(self.ledger,picture());path=resolve(self.ledger,item['id'])
        self.assertTrue(path.is_file())
        console=Console(self.ledger,Store(self.path/'control'))
        task=console.submit('',attachments=[item['id']],client_id='image-only')
        self.assertEqual(self.ledger.task_messages(task)[0]['attachments'],[item['id']])
        self.assertEqual(console.submit('',attachments=[item['id']],client_id='image-only'),task)
        other=upload(self.ledger,picture())
        with self.assertRaises(ValueError):console.submit('',attachments=[other['id']],client_id='image-only')
        for value in [{'name':'bad','data_url':'data:image/png;base64,invalid!'},{'data_url':'data:text/plain;base64,YQ=='}]:
            with self.assertRaises(ValueError):upload(self.ledger,value)
        with self.assertRaises(ValueError):console.submit('x',attachments=['../../private'])
        self.ledger.clear_history()
        self.assertFalse(path.exists())
        with self.assertRaises(ValueError):resolve(self.ledger,item['id'])

    def test_image_projection_is_stable_and_supplements_are_visible(self):
        from langchain_core.messages import HumanMessage,AIMessage,ToolMessage
        item=upload(self.ledger,picture());task=self.ledger.create_task('看图',attachments=[item['id']])
        projection=UserImages(self.ledger)
        messages=[HumanMessage(content='看图',id='input-'+task)]
        first=projection.project(messages)
        self.assertEqual(first[1].content[1]['type'],'image_url')
        self.assertIn('不是控制器当前桌面',first[1].text)
        extended=projection.project(messages+[AIMessage(content='继续',id='a1')])
        self.assertEqual(first[1].id,extended[1].id)
        self.assertEqual(first[1].content,extended[1].content)
        second=upload(self.ledger,picture());self.ledger.message(task,'user','补充图片',attachments=[second['id']])
        siblings=messages+[ToolMessage(content='{}',tool_call_id='c1'),ToolMessage(content='{}',tool_call_id='c2')]
        projected=projection.project(siblings)
        c1=next(i for i,m in enumerate(projected) if getattr(m,'tool_call_id',None)=='c1')
        self.assertEqual(getattr(projected[c1+1],'tool_call_id',None),'c2')
        self.assertEqual(sum(m.type=='human' and isinstance(m.content,list) for m in projected),2)

    def test_multiple_images_keep_user_order(self):
        from langchain_core.messages import HumanMessage
        items=[upload(self.ledger,picture()) for _ in range(2)]
        task=self.ledger.create_task('按顺序看图',attachments=[i['id'] for i in items])
        messages=UserImages(self.ledger).project([HumanMessage(content='按顺序看图',id='input-'+task)])
        self.assertIn(items[0]['id'],messages[1].text)
        self.assertIn(items[1]['id'],messages[2].text)

    def test_local_api_upload_requires_cookie_and_serves_only_registered_images(self):
        from fastapi.testclient import TestClient
        console=Console(self.ledger,Store(self.path/'control'))
        with TestClient(create_app(console,start_worker=False)) as client:
            self.assertEqual(client.post('/api/uploads',json=picture()).status_code,403)
            client.get('/');response=client.post('/api/uploads',json=picture())
            self.assertEqual(response.status_code,200,response.text)
            item=response.json();self.assertEqual(client.get(item['url']).status_code,200)
            self.assertEqual(client.get('/api/uploads/not-registered').status_code,404)
            reply=client.post('/api/messages',json={'text':'','attachments':[item['id']]})
            self.assertEqual(reply.status_code,200,reply.text)
            self.assertEqual(client.get('/api/messages').json()[0]['attachments'],[item['id']])

    def run_direct(self,with_image=False):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        seen=[]
        class Model(BaseChatModel):
            @property
            def _llm_type(self):return 'direct-dialogue-test'
            def bind_tools(self,tools,**kwargs):return self
            def _generate(self,messages,**kwargs):
                seen.extend(messages)
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content='主人，收到啦。'))])
        control=Store(self.path/'control');control.set_mode('paused')
        console=Console(self.ledger,control);console.worker_ready=False
        images=[upload(self.ledger,picture())['id']] if with_image else []
        task=console.submit('这才对嘛' if not with_image else '图片什么颜色？',attachments=images)
        with patch('acma.deep_agent.provider_model',return_value=Model()):console.run_task(task,self.ledger.task(task)['goal'])
        self.assertEqual(self.ledger.task(task)['state'],'answered')
        self.assertEqual(control.mode(),'paused')
        self.assertFalse(self.ledger.task(task)['milestones'])
        with control.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM actions').fetchone()[0],0)
        self.assertEqual(len([m for m in self.ledger.task_messages(task) if m['role']=='assistant']),1)
        kinds={e['kind'] for e in self.ledger.events(task_id=task)}
        self.assertNotIn('task_summary_request',kinds);self.assertNotIn('plan_updated',kinds)
        self.assertTrue(any('当前尚未启动电脑任务' in m.text for m in seen))
        self.assertTrue(any('以下工作方式仅适用于需要电脑/VM操作的任务' in m.text for m in seen))
        if with_image:self.assertTrue(any(isinstance(m.content,list) and any(isinstance(b,dict) and b.get('type')=='image_url' for b in m.content) for m in seen))

    def test_acknowledgement_answers_without_worker_plan_screenshot_or_summary(self):self.run_direct()
    def test_image_question_answers_without_worker_or_vm(self):self.run_direct(True)


if __name__=='__main__':unittest.main()
