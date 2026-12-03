"""Offline library contracts and real SDK middleware integration; no VM input."""
import json
import unittest
from unittest.mock import patch
import test_console as support
from acma.agent_library import AgentLibrary,virtual_files
from acma.experience import enqueue,draft_next,jobs,recover,publish


class LibraryTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge

    def test_snapshot_pins_versions_and_new_task_refreshes(self):
        lib=self.ledger.library();first=lib.snapshot('one');doc=lib.get('soul')
        lib.save('soul',{**doc,'body':'NEW SOUL'},doc['version'])
        self.assertEqual(first,lib.snapshot('one'))
        self.assertEqual(lib.snapshot('two')['soul']['body'],'NEW SOUL')
        with self.assertRaisesRegex(ValueError,'版本'):lib.save('soul',doc,doc['version'])
        lib.rollback('soul',1,2)
        self.assertEqual(lib.get('soul')['version'],3)
        self.assertEqual(lib.get('soul')['body'],first['soul']['body'])

    def test_disabled_deleted_and_recreated_skills(self):
        lib=self.ledger.library();doc=lib.get('notepad-save')
        lib.save(doc['id'],{**doc,'enabled':False},1)
        self.assertNotIn(doc['id'],[d['id'] for d in lib.snapshot('one')['skills']])
        lib.delete(doc['id'],2)
        again=AgentLibrary(self.ledger)
        with self.assertRaises(KeyError):again.get(doc['id'])
        again.save(doc['id'],doc,0)
        self.assertEqual(again.get(doc['id'])['version'],1)

    def test_settings_and_manual_documents_preserved_on_history_clear(self):
        lib=self.ledger.library();self.assertTrue(lib.settings()['auto_learning'])
        with self.assertRaises(ValueError):lib.settings({'auto_learning':'true'})
        doc=lib.get('task-default');lib.save('research',{**doc,'body':'研究任务'},0)
        lib.settings({'task_profile':'research'});lib.snapshot('old')
        with self.assertRaises(ValueError):lib.delete('soul',1)
        self.ledger.clear_history()
        self.assertEqual(lib.settings()['task_profile'],'research')
        self.assertEqual(lib.get('research')['body'],'研究任务')
        with lib.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM snapshots').fetchone()[0],0)

    def test_learning_effort_default_validation_and_persistence(self):
        lib=self.ledger.library()
        self.assertEqual(lib.settings()['learning_effort'],'high')
        for effort in ('none','low','high','max'):
            lib.settings({'learning_effort':effort})
            self.assertEqual(AgentLibrary(self.ledger).settings()['learning_effort'],effort)
        for invalid in ('auto','medium',False,[],None):
            with self.assertRaises(ValueError):lib.settings({'learning_effort':invalid})
        self.assertEqual(lib.settings()['learning_effort'],'max')

    def test_virtual_frontmatter_and_readonly_paging(self):
        from acma.library_backend import SnapshotBackend
        lib=self.ledger.library();files=virtual_files(lib.snapshot('t'));reads=[]
        backend=SnapshotBackend(files,lambda *x:reads.append(x))
        path='/skills/notepad-save/SKILL.md'
        self.assertIn('name: notepad-save',files[path])
        result=backend.read(path,0,2)
        self.assertEqual((result.start_line,result.end_line,result.next_offset),(1,2,2))
        self.assertEqual(len(reads),1)
        backend.download_files([path]);self.assertEqual(len(reads),1)
        self.assertIsNotNone(backend.read('/../SOUL.md').error)
        self.assertIsNotNone(backend.read(path,-1).error)
        self.assertIsNotNone(backend.write(path,'bad').error)
        self.assertIsNotNone(backend.edit(path,'a','b').error)
        self.assertIsNotNone(backend.delete(path).error)
        self.assertIsNotNone(backend.upload_files([(path,b'bad')])[0].error)
        self.assertEqual(backend.read(path,10000).file_data['content'],'')

    def test_api_auth_versions_queue_and_clear_boundaries(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console,create_app
        from acma.control import Store
        console=Console(self.ledger,Store(self.path/'control'))
        with TestClient(create_app(console,start_worker=False)) as client:
            data=client.get('/api/agent-library').json();self.assertTrue(data['settings']['auto_learning'])
            doc=next(d for d in data['documents'] if d['id']=='soul')
            self.assertEqual(client.post('/api/agent-library/documents/soul',json={'document':doc,'expected_version':1}).status_code,403)
            client.get('/')
            headers={'Origin':'http://testserver'}
            response=client.post('/api/agent-library/settings',json={'learning_effort':'low'},headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(client.get('/api/agent-library').json()['settings']['learning_effort'],'low')
            self.assertEqual(client.post('/api/agent-library/settings',json={'learning_effort':'auto'},headers=headers).status_code,422)
            changed={**doc,'body':'API NEW SOUL'}
            response=client.post('/api/agent-library/documents/soul',json={'document':changed,'expected_version':1},headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(client.post('/api/agent-library/documents/soul',json={'document':doc,'expected_version':1},headers=headers).status_code,409)
            task=self.ledger.create_task('未结束任务')
            self.assertEqual(client.post('/api/agent-library/learning',json={'task_id':task},headers=headers).status_code,422)
            self.ledger.task_state(task,'verified',{})
            self.assertEqual(client.post('/api/agent-library/learning',json={'task_id':task},headers=headers).status_code,200)
            self.assertEqual(client.post('/api/agent-library/learning/clear',json={'confirm':False},headers=headers).status_code,409)
            self.assertEqual(client.post('/api/agent-library/learning/clear',json={'confirm':True},headers=headers).status_code,200)
            self.assertEqual(client.get('/api/agent-library/learning').json(),[])

    def test_historical_read_has_plan_evidence_but_no_guest_dispatch(self):
        from types import SimpleNamespace
        bridge=self.bridge();bridge.engine.agent=SimpleNamespace(history=[])
        result=bridge.call('read-history','history_search',{'query':'只读'})
        self.assertIn('event_id',result)
        feedback=bridge.engine.plan_state.data['feedback'][str(result['event_id'])]
        self.assertEqual(feedback['tool'],'history_search')
        self.assertEqual(bridge.dispatch_count,0)

    def test_skill_evidence_is_not_live_environment_evidence(self):
        from acma.workflow_graph import build
        graph=build({'id':'t','goal':'read skill','milestones':[]},[{'seq':1,'kind':'native_tool_result','tool':'read_skill',
            'result':{'effect':'confirmed','dispatched':False,'knowledge_only':True,'event_id':1}}],[])
        proof=next(n for n in graph['nodes'] if n['id']=='evidence:1')
        self.assertNotEqual(proof['provenance'],'environment')
        self.assertEqual(proof['title'],'知识加载回执')

    def test_native_sdk_reads_skill_body_on_demand_and_refreshes_shared_thread(self):
        from langchain_core.language_models.chat_models import BaseChatModel
        from langchain_core.messages import AIMessage,HumanMessage,ToolMessage
        from langchain_core.outputs import ChatGeneration,ChatResult
        from langgraph.checkpoint.sqlite import SqliteSaver
        from acma.deep_agent import build_graph,ToolBridge
        from acma.model_session import RequestSettings
        seen=[];calls=[];tools_seen=[];systems=[]
        class Reader(BaseChatModel):
            @property
            def _llm_type(self):return 'library-offline-test'
            def bind_tools(self,tools,**kwargs):
                tools_seen[:]=[t.name for t in tools];return self
            def _generate(self,messages,**kwargs):
                text='\n'.join(str(m.content) for m in messages);seen.append(text)
                systems.append('\n'.join(m.text for m in messages if m.type=='system'))
                if len(calls)==0:
                    calls.append(1);reply=AIMessage(content='读取技能',tool_calls=[{'id':'read-skill','name':'read_file','args':{'file_path':'/knowledge/skills/notepad-save/SKILL.md'}}])
                else:reply=AIMessage(content='已读取，不执行桌面动作')
                return ChatResult(generations=[ChatGeneration(message=reply)])
        lib=self.ledger.library();doc=lib.get('notepad-save');marker='UNIQUE_SKILL_BODY_TEST'
        lib.save(doc['id'],{**doc,'body':marker},1)
        first=self.bridge()
        config={'configurable':{'thread_id':'shared-library-test'},'max_concurrency':1}
        with SqliteSaver.from_conn_string(str(self.path/'sdk.db')) as saver:
            graph=build_graph(first,Reader(),saver)
            out=graph.invoke({'messages':[HumanMessage(content='读取记事本技能')]},config)
            self.assertEqual(systems[0].count('<acma_soul>'),1)
            self.assertEqual(systems[0].count(first.profile_snapshot['soul']['body']),1)
            self.assertLess(systems[0].index('<acma_soul>'),systems[0].index('<acma_task_profile>'))
            self.assertLess(systems[0].index('<acma_task_profile>'),systems[0].index('只读应用技能检索'))
            self.assertNotIn(marker,seen[0]);self.assertIn(marker,seen[1])
            self.assertTrue(any(isinstance(m,ToolMessage) and marker in str(m.content) for m in out['messages']))
            self.assertEqual(first.loaded_skills['notepad-save']['version'],2)
            eid=first.loaded_skills['notepad-save']['evidence_id']
            self.assertEqual(first.engine.plan_state.data['feedback'][str(eid)]['tool'],'read_skill')
            soul=lib.get('soul');lib.save('soul',{**soul,'body':'UPDATED_SOUL_NEXT_TASK'},1)
            skill=lib.get('notepad-save');lib.save(skill['id'],{**skill,'enabled':False},2)
            second=ToolBridge(first.control,self.ledger,self.ledger.create_task('第二任务'),'第二任务',RequestSettings())
            graph=build_graph(second,Reader(),saver);files=virtual_files(second.profile_snapshot)
            graph.invoke({'messages':[HumanMessage(content='第二任务')]},config)
            self.assertIn('UPDATED_SOUL_NEXT_TASK',seen[-1])
            state=graph.get_state(config).values
            self.assertFalse(state.get('skills_metadata'))
            prior_system=systems[-1]
            skill=lib.get('browser-search');lib.save(skill['id'],{**skill,'description':'NEW SKILL DESCRIPTION CACHE TEST'},skill['version'])
            third=ToolBridge(first.control,self.ledger,self.ledger.create_task('第三任务'),'第三任务',RequestSettings())
            build_graph(third,Reader(),saver).invoke({'messages':[HumanMessage(content='第三任务')]},config)
            import os
            common=len(os.path.commonprefix([prior_system,systems[-1]]))
            self.assertGreaterEqual(common,prior_system.index('</acma_soul>')+len('</acma_soul>'))
            self.assertNotIn('NEW SKILL DESCRIPTION CACHE TEST',systems[-1])
            self.assertEqual(prior_system,systems[-1]) # skill edits do not alter stable system prefix
        for name in ('task','execute','write_file','edit_file','ls'):self.assertNotIn(name,tools_seen)
        self.assertEqual(first.dispatch_count,0)
        self.assertTrue(any(e['kind']=='knowledge_loaded' for e in self.ledger.events(task_id=first.task_id)))


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        support.LedgerTests.setUp(self)
        from acma.skill_index import SkillIndex
        from test_knowledge import FakeModels
        library=self.ledger.library();library._skill_index=SkillIndex(library,FakeModels())

    def source(self):
        lib=self.ledger.library();task=self.ledger.create_task('保存测试文件')
        seq=self.ledger.event(task,{'kind':'native_tool_result','tool':'type_text','result':{'effect':'confirmed','summary':'正文回读一致'}})
        self.ledger.task_state(task,'verified',{'verified':True})
        return lib,task,seq

    def model(self,seq,callback=None,invalid=False):
        class Fake:
            def model_copy(self,update):
                self.update=update;return self
            def invoke(self,messages):
                if callback:callback()
                from langchain_core.messages import AIMessage
                return AIMessage(content=json.dumps({'candidates':[{'name':'记事本输入','app':'notepad','body':'待验证经验：输入后回读正文；界面改变时重新观察。','source_event_seqs':[99999 if invalid else seq]}]}),usage_metadata={'input_tokens':100,'output_tokens':30,'total_tokens':130})
        return Fake()

    def candidate(self):
        lib,task,seq=self.source();self.ledger.task_state(task,'error',{});enqueue(lib,task,True);draft_next(lib,lambda:self.model(seq))
        return lib,task,next(d for d in lib.documents() if d['kind']=='experience')

    def test_learning_request_uses_independent_effort_and_records_selection(self):
        for effort in ('high','none','low','max'):
            with self.subTest(effort=effort):
                lib,task,seq=self.source()
                if effort!='high':lib.settings({'learning_effort':effort})
                model=self.model(seq);enqueue(lib,task);draft_next(lib,lambda:model)
                body={'thinking':{'type':'disabled' if effort=='none' else 'enabled'}}
                if effort!='none':body['reasoning_effort']=effort
                self.assertEqual(model.update['extra_body'],body)
                self.assertEqual(model.update['max_tokens'],1200 if effort=='none' else 8192)
                self.assertLessEqual(model.update['timeout'],30 if effort=='none' else 120)
                self.assertEqual(model.update['max_retries'],0)
                result=next(j for j in jobs(lib) if j['task_id']==task)['result']
                self.assertEqual(result['reasoning_effort'],effort)
                selected=next(e for e in self.ledger.events(task_id=task) if e['kind']=='experience_reasoning_selected')
                self.assertEqual(selected['reasoning_effort'],effort)

    def test_no_job_no_model_and_failed_task_candidate_never_active(self):
        lib,task,seq=self.source()
        self.assertTrue(lib.settings()['auto_learning'])
        self.assertFalse(draft_next(lib,lambda:self.fail('must not infer')))
        self.ledger.task_state(task,'error',{})
        enqueue(lib,task,True);self.assertTrue(draft_next(lib,lambda:self.model(seq)))
        doc=next(d for d in lib.documents() if d['kind']=='experience')
        self.assertFalse(doc['enabled']);self.assertEqual(doc['state'],'candidate')
        self.assertNotIn(doc['id'],[d['id'] for d in lib.snapshot('next')['skills']])
        self.assertEqual(self.ledger.usage_totals()['model_calls'],1)
        self.assertEqual(self.ledger.usage_totals()['total_tokens'],130)
        self.assertFalse(draft_next(lib,lambda:self.fail('no retry')))

    def test_success_publishes_skill_immediately_and_counts_once(self):
        lib,task,seq=self.source();enqueue(lib,task);draft_next(lib,lambda:self.model(seq))
        skills=[d for d in lib.documents() if d['kind']=='skill' and d['metadata'].get('origin')=='learned']
        self.assertEqual(len(skills),1);skill=skills[0]
        self.assertTrue(skill['enabled']);self.assertEqual(skill['success_count'],1)
        self.assertIn(skill['id'],[d['id'] for d in lib.snapshot('next')['skills']])
        self.assertFalse(any(d['kind']=='experience' for d in lib.documents()))
        self.assertEqual(jobs(lib)[0]['result']['published_skills'],[skill['id']])
        self.assertFalse(draft_next(lib,lambda:self.fail('no duplicate publication')))

    def test_reuse_counts_once_and_changed_flow_creates_version(self):
        lib,task,seq=self.source();skill=lib.get('notepad-save');before=lib.snapshot(task)
        self.ledger.event(task,{'kind':'knowledge_loaded','document_kind':'skill','document_id':skill['id'],'version':1})
        self.ledger.event(task,{'kind':'knowledge_loaded','document_kind':'skill','document_id':skill['id'],'version':1})
        # These reads happen after the actions, so the ledger rule credits nothing;
        # reuse is counted only through the explicit reuse candidate below.
        self.assertEqual(lib.record_success(task),0);self.assertEqual(lib.record_success(task),0)
        self.assertEqual(lib.derive_usage(task)['attributed'],[])
        def run_change(task,seq,changed,version,callback=None):
            class Model:
                def model_copy(self,update):return self
                def invoke(self,messages):
                    if callback:callback()
                    from langchain_core.messages import AIMessage
                    return AIMessage(content=json.dumps({'candidates':[{'name':skill['name'],'app':'notepad','body':'新版保存流程：先读取控件再保存并回读。','source_event_seqs':[seq],'target_skill_id':skill['id'],'base_version':version,'flow_changed':changed}]}))
            enqueue(lib,task);draft_next(lib,lambda:Model())
        run_change(task,seq,False,1)
        self.assertEqual(lib.get(skill['id'])['version'],1)
        lib2,second,seq2=self.source()
        self.ledger.event(second,{'kind':'knowledge_loaded','document_kind':'skill','document_id':skill['id'],'version':1})
        run_change(second,seq2,True,1)
        self.assertEqual(lib.get(skill['id'])['version'],2)
        self.assertEqual(lib.snapshot(task),before)
        doc=next(d for d in lib.documents() if d['id']==skill['id']);self.assertEqual(doc['success_count'],2)
        third=self.ledger.create_task('再次成功但技能已被人工修改')
        seq3=self.ledger.event(third,{'kind':'native_tool_result','tool':'type_text','result':{'effect':'confirmed'}})
        self.ledger.task_state(third,'verified',{})
        self.ledger.event(third,{'kind':'knowledge_loaded','document_kind':'skill','document_id':skill['id'],'version':2})
        def edit():lib.save(skill['id'],{**lib.get(skill['id']),'body':'人工更新'},2)
        run_change(third,seq3,True,2,edit)
        self.assertEqual(jobs(lib)[0]['state'],'error');self.assertEqual(lib.get(skill['id'])['body'],'人工更新')
        lib.clear_task_history()
        self.assertEqual(lib.get(skill['id'])['body'],'人工更新')

    def test_learning_default_migrates_once_and_explicit_disable_persists(self):
        lib=self.ledger.library();lib.settings({'auto_learning':False})
        self.assertFalse(AgentLibrary(self.ledger).settings()['auto_learning'])
        with lib.db() as db:db.execute("DELETE FROM settings WHERE key='learning_policy_v2'")
        self.assertTrue(AgentLibrary(self.ledger).settings()['auto_learning'])

    def test_forged_evidence_rejected_and_explicit_retry_only(self):
        lib,task,seq=self.source();enqueue(lib,task);draft_next(lib,lambda:self.model(seq,invalid=True))
        self.assertEqual(jobs(lib)[0]['state'],'error')
        self.assertFalse(any(d['kind']=='experience' for d in lib.documents()))
        self.assertEqual(enqueue(lib,task)['state'],'error')
        self.assertEqual(enqueue(lib,task,True)['state'],'queued')
        with lib.db() as db:db.execute("UPDATE learning_jobs SET state='running'")
        recover(lib);self.assertEqual(jobs(lib)[0]['state'],'interrupted')
        self.assertFalse(draft_next(lib,lambda:self.fail('no auto retry')))

    def test_clear_while_model_running_discards_candidates(self):
        lib,task,seq=self.source();enqueue(lib,task,True)
        draft_next(lib,lambda:self.model(seq,callback=lib.clear_task_history))
        self.assertEqual(jobs(lib),[])
        self.assertFalse(any(d['kind']=='experience' for d in lib.documents()))

    def test_only_metadata_never_calls_learner(self):
        lib=self.ledger.library();task=self.ledger.create_task('只读知识')
        self.ledger.event(task,{'kind':'native_tool_result','tool':'read_skill','result':{'effect':'confirmed'}})
        self.ledger.event(task,{'kind':'native_tool_result','tool':'finish','result':{'state':'verified'}})
        self.ledger.task_state(task,'verified',{});enqueue(lib,task,True)
        self.assertTrue(draft_next(lib,lambda:self.fail('metadata is not app evidence')))
        self.assertEqual(jobs(lib)[0]['result']['candidates'],0)

    def test_independent_validation_atomic_publish_and_clear_preserves_manual(self):
        lib,task,doc=self.candidate();refs=doc['metadata']['source_event_seqs']
        with self.assertRaisesRegex(ValueError,'原案例'):publish(lib,doc['id'],1,task,refs[0],'独立验证通过')
        other=self.ledger.create_task('复验记事本');self.ledger.task_state(other,'verified',{})
        bad=self.ledger.event(other,{'kind':'native_tool_result','tool':'click','result':{'state':'failed','effect':'confirmed'}})
        with self.assertRaises(ValueError):publish(lib,doc['id'],1,other,bad,'独立验证通过')
        empty=self.ledger.event(other,{'kind':'native_tool_result','tool':'get_window_state','result':{}})
        with self.assertRaises(ValueError):publish(lib,doc['id'],1,other,empty,'独立验证通过')
        seq=self.ledger.event(other,{'kind':'native_tool_result','tool':'get_window_state','result':{'elements':[{'value':'输入内容'}]}})
        with self.assertRaisesRegex(ValueError,'版本'):publish(lib,doc['id'],1,other,seq,'另外任务正文回读符合经验',expected_skill_version=9)
        self.assertEqual(lib.get(doc['id'])['version'],1)
        skill=publish(lib,doc['id'],1,other,seq,'另外任务正文回读符合经验')
        self.assertTrue(skill['enabled']);self.assertEqual(lib.get(doc['id'])['state'],'validated')
        self.assertIn(skill['id'],[d['id'] for d in lib.snapshot('future')['skills']])
        with self.assertRaises(ValueError):publish(lib,doc['id'],1,other,seq,'不能重复发布旧版本')
        lib.clear_task_history()
        self.assertTrue(lib.get('notepad-save')['enabled'])
        with self.assertRaises(KeyError):lib.get(skill['id'])


if __name__=='__main__':unittest.main()
