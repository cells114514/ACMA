"""Skill retrieval/lifecycle/dedup contracts; synthetic vectors are not live RAG evidence."""
import json
import unittest
from unittest.mock import patch
import test_console as support
from test_knowledge import FakeModels
from acma.skill_index import SkillIndex
from acma.experience import enqueue,draft_next,jobs


class SkillTests(unittest.TestCase):
    def setUp(self):
        support.LedgerTests.setUp(self)
        self.lib=self.ledger.library();self.models=FakeModels();self.index=SkillIndex(self.lib,self.models)
        self.lib._skill_index=self.index

    def skill(self,identifier='mail-report',body='邮件摘要：生成摘要后核对收件人并发送。'):
        return self.lib.save(identifier,{'kind':'skill','name':identifier,'description':body[:80],'body':body,'enabled':True,'state':'published'},0)

    def test_rag_returns_only_bounded_metadata_and_incremental_index(self):
        marker='UNIQUE_BODY_NOT_IN_SEARCH_OUTPUT'
        self.skill(body='邮件定期摘要 '+('正文内容 '*30)+marker)
        with patch.object(self.models,'embed',wraps=self.models.embed) as embed:
            first=self.index.search('邮件定期摘要',limit=2)
            self.assertEqual(first['mode'],'hybrid_reranked');self.assertEqual(first['hits'][0]['id'],'mail-report')
            self.assertLessEqual(len(first['hits']),2);self.assertNotIn(marker,json.dumps(first))
            before=embed.call_count;self.index.search('邮件定期摘要')
            self.assertEqual(embed.call_count-before,1) # query only; no document re-embedding
        self.assertEqual(first['hits'][0]['path'],'/knowledge/skills/mail-report/SKILL.md')

    def test_snapshot_version_is_pinned_across_revision_archive_restore(self):
        doc=self.skill();old=self.lib.snapshot('old')
        newer=self.lib.save(doc['id'],{**doc,'body':'新版邮件流程'},1)
        self.assertEqual(self.lib.search_skills('邮件',snapshot=old)['hits'][0]['version'],1)
        archived=self.lib.archive(doc['id'],2,'旧界面已经不再适用')
        self.assertEqual(archived['state'],'archived');self.assertFalse(archived['enabled'])
        self.assertNotIn(doc['id'],[d['id'] for d in self.lib.snapshot('after')['skills']])
        self.assertIn(doc['id'],[h['id'] for h in self.lib.search_skills('邮件',snapshot=old)['hits']])
        restored=self.lib.archive(doc['id'],3,'新版已经核对可以使用',True)
        self.assertEqual(restored['body'],newer['body']);self.assertEqual(restored['version'],4)
        with self.assertRaises(ValueError):self.lib.archive(doc['id'],3,'过期版本不能归档')

    def test_disabled_deleted_skills_never_return_for_new_task(self):
        d=self.skill();self.lib.save(d['id'],{**d,'enabled':False},1)
        self.assertNotIn(d['id'],[h['id'] for h in self.index.search('邮件')['hits']])
        self.lib.delete(d['id'],2)
        self.assertNotIn(d['id'],[h['id'] for h in self.index.search('邮件')['hits']])

    def test_keyword_fallback_explicit_and_inputs_bounded(self):
        self.skill()
        with patch.object(self.index,'_models',return_value=None):
            r=self.index.search('邮件摘要');self.assertEqual(r['status'],'fallback');self.assertEqual(r['mode'],'keyword')
        for kwargs in ({'limit':100},{'limit':True},{'app':''}):
            with self.assertRaises(ValueError):self.index.search('邮件',**kwargs)
        with self.assertRaises(ValueError):self.index.search('')
        with patch.object(self.models,'rerank',return_value=[float('nan')]):
            self.assertEqual(self.index.search('邮件')['status'],'fallback')

    def test_indexing_is_bounded_and_partial_not_claimed_complete(self):
        for i in range(11):self.skill('mail-'+str(i),'邮件摘要 '+str(i))
        first=self.index.search('邮件',limit=3)
        self.assertEqual(first['status'],'partial');self.assertEqual(first['indexed_documents'],8)
        self.assertGreater(first['pending_index_documents'],0)
        second=self.index.search('邮件');self.assertEqual(second['status'],'ready')
        self.assertEqual(self.index.search('邮件')['indexed_documents'],0)

    def test_model_revision_reindexes_and_history_clear_purges_derived_index(self):
        self.index.search('浏览器');self.models.fingerprint='new-synthetic-version'
        self.assertGreater(self.index.search('浏览器')['indexed_documents'],0)
        self.lib.clear_task_history()
        with self.index.db() as db:self.assertEqual(db.execute('select count(*) from skill_sources').fetchone()[0],0)

    def issue_source(self,task='issue-task'):
        task=self.ledger.create_task(task);doc=self.lib.get('notepad-save')
        self.ledger.event(task,{'kind':'knowledge_loaded','document_kind':'skill','document_id':doc['id'],'version':doc['version']})
        seq=self.ledger.event(task,{'kind':'native_tool_result','tool':'get_window_state','result':{'error':'target unavailable'}})
        return task,doc,seq

    def test_issue_categories_deduplicate_and_do_not_auto_archive(self):
        task,doc,seq=self.issue_source()
        for category in ['skill_mismatch','environment','execution']:
            for _ in range(2):self.lib.report_issue(doc['id'],1,task,category,'当前窗口和技能描述不同',[seq])
        self.assertEqual(len(self.lib.issues(doc['id'])),3)
        self.assertEqual(self.lib.get(doc['id'])['state'],'published')
        self.assertEqual(next(d for d in self.lib.documents() if d['id']==doc['id'])['issue_count'],3)
        self.lib.save(doc['id'],{**doc,'body':'新的适用条件和操作方法'},1)
        self.assertEqual(next(d for d in self.lib.documents() if d['id']==doc['id'])['issue_count'],0)

    def test_issue_rejects_unread_skill_cross_task_and_metadata_evidence(self):
        task,doc,seq=self.issue_source();other=self.ledger.create_task('other')
        with self.assertRaises(ValueError):self.lib.report_issue(doc['id'],1,other,'environment','没有读取技能不能反馈',[seq])
        seq2=self.ledger.event(other,{'kind':'native_tool_result','tool':'click','result':{'error':'fail'}})
        with self.assertRaises(ValueError):self.lib.report_issue(doc['id'],1,task,'environment','不能引用其他任务证据',[seq2])
        meta=self.ledger.event(task,{'kind':'native_tool_result','tool':'search_skills','result':{'hits':[]}})
        with self.assertRaises(ValueError):self.lib.report_issue(doc['id'],1,task,'skill_mismatch','不能引用检索充当环境',[meta])

    def test_inapplicable_skill_not_counted_as_success_just_because_task_succeeds(self):
        task,doc,seq=self.issue_source()
        self.lib.report_issue(doc['id'],1,task,'skill_mismatch','本任务实际换了另一条方法',[seq])
        self.ledger.task_state(task,'verified',{})
        self.ledger.event(task,{'kind':'native_tool_result','tool':'run_command','result':{'state':'succeeded'}})
        self.assertEqual(self.lib.record_success(task),0)
        with self.lib.db() as db:self.assertEqual(db.execute('select count(*) from skill_successes where skill_id=?',(doc['id'],)).fetchone()[0],0)

    def test_archive_api_requires_auth_and_versions(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console,create_app
        from acma.control import Store
        console=Console(self.ledger,Store(self.path/'control'))
        with TestClient(create_app(console,start_worker=False)) as client:
            body={'expected_version':1,'reason':'旧的界面不再适用'}
            self.assertEqual(client.post('/api/agent-library/documents/notepad-save/archive',json=body).status_code,403)
            client.get('/');headers={'Origin':'http://testserver'}
            self.assertEqual(client.post('/api/agent-library/documents/notepad-save/archive',json=body,headers=headers).status_code,200)
            self.assertEqual(client.post('/api/agent-library/documents/notepad-save/archive',json=body,headers=headers).status_code,409)
            self.assertEqual(client.get('/api/agent-library/documents/notepad-save/issues').json(),[])

    def run_learning(self,candidate):
        task=self.ledger.create_task('邮件摘要文件操作')
        seq=self.ledger.event(task,{'kind':'native_tool_result','tool':'run_command','result':{'state':'succeeded'}})
        self.ledger.task_state(task,'verified',{})
        candidate={**candidate,'source_event_seqs':[seq]};captured=[]
        class Model:
            def model_copy(self,update):return self
            def invoke(self,messages):
                captured.append(messages)
                from langchain_core.messages import AIMessage
                return AIMessage(content=json.dumps({'candidates':[candidate]}))
        enqueue(self.lib,task);draft_next(self.lib,Model)
        return task,captured

    def test_single_learning_call_can_reuse_retrieved_unread_skill(self):
        d=self.skill()
        task,captured=self.run_learning({'name':d['name'],'app':'邮件','body':'不应覆盖原文','target_skill_id':d['id'],'base_version':1,'flow_changed':False})
        self.assertEqual(len(captured),1);self.assertEqual(self.lib.get(d['id'])['version'],1)
        with self.lib.db() as db:self.assertEqual(db.execute('select count(*) from skill_successes where skill_id=?',(d['id'],)).fetchone()[0],1)
        context=json.loads(captured[0][1].content)
        self.assertIn('related_skills',context);self.assertNotIn('skill_catalog',context)

    def test_exact_body_duplicate_is_reused_despite_new_name(self):
        d=self.skill()
        self.run_learning({'name':'完全不同的新标题','app':'邮件','body':d['body']})
        self.assertEqual(len([x for x in self.lib.documents() if x['kind']=='skill']),4)
        self.assertEqual(self.lib.get(d['id'])['version'],1)
        self.assertEqual(jobs(self.lib)[0]['result']['unchanged_skills'],[d['id']])

    def test_partial_related_body_cannot_overwrite_complete_skill(self):
        d=self.skill(body='邮件摘要流程。'*1100)
        self.run_learning({'name':d['name'],'app':'邮件','body':'错误的简短覆盖','target_skill_id':d['id'],'base_version':1,'flow_changed':True})
        self.assertEqual(self.lib.get(d['id'])['body'],d['body'])
        self.assertEqual(jobs(self.lib)[0]['state'],'error')

    def test_sdk_search_then_read_never_injects_entire_skill_catalog(self):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage,HumanMessage,ToolMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        from langgraph.checkpoint.sqlite import SqliteSaver
        from acma.deep_agent import build_graph
        marker='BODY_ONLY_AFTER_READ';other='UNRELATED_SKILL_DESCRIPTION'
        self.skill(body='邮件摘要 '+('正文 '*40)+marker)
        self.skill('other-skill',other)
        bridge=support.LedgerTests.bridge(self);seen=[];calls=[]
        class Model(BaseChatModel):
            @property
            def _llm_type(self):return 'skill-rag-sdk-test'
            def bind_tools(self,tools,**kwargs):return self
            def _generate(self,messages,**kwargs):
                seen.append('\n'.join(m.text for m in messages))
                if not calls:
                    calls.append('search');reply=AIMessage(content='',tool_calls=[{'id':'search-1','name':'search_skills','args':{'query':'邮件摘要','limit':1}}])
                elif len(calls)==1:
                    message=next(m for m in reversed(messages) if isinstance(m,ToolMessage))
                    result=json.loads(message.content);path=result['hits'][0]['path'];calls.append('read')
                    reply=AIMessage(content='',tool_calls=[{'id':'read-1','name':'read_file','args':{'file_path':path}}])
                else:reply=AIMessage(content='技能正文已读取，未操作电脑。')
                return ChatResult(generations=[ChatGeneration(message=reply)])
        with SqliteSaver.from_conn_string(str(self.path/'sdk.db')) as saver:
            build_graph(bridge,Model(),saver).invoke({'messages':[HumanMessage(content='只检索邮件摘要方法，不操作电脑')]},{'configurable':{'thread_id':'skill-rag-sdk'},'max_concurrency':1})
        self.assertNotIn(other,'\n'.join(seen));self.assertNotIn(marker,seen[0]);self.assertNotIn(marker,seen[1]);self.assertIn(marker,seen[2])
        self.assertEqual(bridge.dispatch_count,0);self.assertIn('mail-report',bridge.loaded_skills)

    def test_issue_tool_uses_current_task_evidence_not_claimed_source_ids(self):
        bridge=support.LedgerTests.bridge(self);doc=self.lib.get('notepad-save')
        bridge.loaded_skills[doc['id']]={'version':1}
        self.ledger.event(bridge.task_id,{'kind':'knowledge_loaded','document_id':doc['id'],'version':1})
        bridge.engine.ledger=[{'event_id':1,'task_id':bridge.task_id,'run_id':bridge.run_id}]
        self.ledger.event(bridge.task_id,{'kind':'native_tool_result','tool':'get_window_state','result':{'event_id':1,'error':'UI changed'}})
        result=bridge.call('report-1','report_skill_issue',{'skill_id':doc['id'],'version':1,'category':'skill_mismatch','reason':'当前界面已经不再符合技能条件','evidence_ids':[1]})
        self.assertTrue(result.get('recorded'),result);self.assertEqual(bridge.dispatch_count,0)
        invalid=bridge.call('report-2','report_skill_issue',{'skill_id':doc['id'],'version':1,'category':'skill_mismatch','reason':'不能引用不存在的证据编号','evidence_ids':[999]})
        self.assertIn('error',invalid)
