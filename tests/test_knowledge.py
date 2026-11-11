"""Deterministic contract tests, not neural-model or VM acceptance."""
from collections import Counter
import hashlib
import json
import math
import threading
import unittest
from unittest.mock import patch

import test_console as support
from acma.knowledge import Knowledge, scrub, terms
from acma.console_service import Console,create_app
from fastapi.testclient import TestClient
from acma.workflow_graph import build


class FakeModels:
    fingerprint='synthetic-vector-test-v1'
    def embed(self,texts,query=False):
        vectors=[]
        for text in texts:
            values=[0.]*64
            for token,count in terms(text).items():values[int(hashlib.sha256(token.encode()).hexdigest()[:8],16)%64]+=count
            norm=math.sqrt(sum(v*v for v in values)) or 1
            vectors.append([v/norm for v in values])
        return vectors
    def rerank(self,query,texts):
        wanted=terms(query)
        return [sum(min(count,terms(text)[word]) for word,count in wanted.items()) for text in texts]


class KnowledgeTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge

    def knowledge(self,**extra):
        config={'enabled':True,'database':str(self.path/'knowledge.sqlite3'),'owner_id':'owner','profile_id':'default',**extra}
        knowledge=Knowledge(self.ledger,config,FakeModels());self.addCleanup(knowledge.close)
        return knowledge

    def ingest(self,knowledge):
        for _ in range(100):
            result=knowledge.sync(limit=20)
            if not result.get('more'):return
        self.fail('index never caught up')

    def test_source_provenance_idempotency_and_original_read(self):
        task=self.ledger.create_task('保存记事本')
        self.ledger.message(task,'assistant','已保存在 C:\\Test\\验收.txt，磁盘正文回读一致。')
        k=self.knowledge();self.ingest(k);counts=k.status()
        self.ingest(k);self.assertEqual(k.status()['chunks'],counts['chunks'])
        hit=k.recall('记事本保存文件在哪里')['hits'][0]
        self.assertEqual(hit['task_id'],task);self.assertIn('source_hash',hit)
        raw=k.read([hit['source_id']],expand_context=True)
        self.assertTrue(raw['readonly']);self.assertTrue(raw['historical_data_only'])
        self.assertTrue(any('验收.txt' in s['text'] for s in raw['sources']))

    def test_filters_and_future_evidence_never_cross_cutoff(self):
        a=self.ledger.create_task('旧地址');b=self.ledger.create_task('新地址')
        self.ledger.message(a,'assistant','浏览器地址 旧站点');self.ledger.message(b,'assistant','浏览器地址 新站点')
        with self.ledger.db() as db:
            db.execute("UPDATE messages SET time='2026-11-01T01:00:00+00:00' WHERE task_id=?",(a,))
            db.execute("UPDATE messages SET time='2026-11-08T01:00:00+00:00' WHERE task_id=?",(b,))
        k=self.knowledge();self.ingest(k)
        past=k.recall('浏览器地址',before='2026-11-04T00:00:00+00:00')
        self.assertTrue(past['hits']);self.assertTrue(all(x['task_id']==a for x in past['hits']))
        subset=k.recall('地址',task_ids=[b],exclude_task=a)
        self.assertTrue(all(x['task_id']==b for x in subset['hits']))
        self.assertEqual(k.recall('地址',task_ids=[b],exclude_task=b)['status'],'index_empty')
        with self.assertRaises(ValueError):k.recall('地址',before='2026-11-04')

    def test_images_credentials_and_raw_model_requests_are_not_indexed(self):
        task=self.ledger.create_task('脱敏测试')
        self.ledger.event(task,{'kind':'model_request','system':'DO_NOT_INDEX_PROMPT'})
        self.ledger.event(task,{'kind':'native_tool_result','tool':'get_window_state','result':{'password':'SECRET-VALUE',
            'image_url':'data:image/png;base64,AAAA','image_base64':'BBBB','content':[{'type':'image','data':'CCCC'}],'summary':'窗口可读','artifact_id':'image-ref'}})
        self.ledger.message(task,'user','api_key: MY-PRIVATE-KEY')
        k=self.knowledge();self.ingest(k)
        with k.db() as db:text=' '.join(r['text'] for r in db.execute('SELECT text FROM sources'))
        for private in ('SECRET-VALUE','MY-PRIVATE-KEY','AAAA','BBBB','CCCC','DO_NOT_INDEX_PROMPT'):self.assertNotIn(private,text)
        self.assertIn('image-ref',text);self.assertEqual(k.status()['image_bytes_stored'],0)

    def test_retrieval_results_do_not_recursively_index_themselves(self):
        task=self.ledger.create_task('任务')
        self.ledger.event(task,{'kind':'native_tool_result','tool':'history_recall','result':{'text':'recursive-echo'}})
        k=self.knowledge();self.ingest(k)
        with k.db() as db:self.assertFalse(any('recursive-echo' in r['text'] for r in db.execute('SELECT text FROM sources')))

    def test_forgetting_and_history_clear_prevent_resurrection(self):
        task=self.ledger.create_task('不可复活的内容');k=self.knowledge();self.ledger._knowledge=k;self.ingest(k)
        identifier=k.recall('不可复活')['hits'][0]['source_id'];k.forget([identifier]);self.ingest(k)
        self.assertIn(identifier,k.read([identifier])['missing'])
        # A model change rebuilds embeddings without removing tombstones.
        k.models.fingerprint='test-v2';self.ingest(k);self.assertIn(identifier,k.read([identifier])['missing'])
        self.ledger.clear_history();self.assertEqual(k.status()['sources'],0)
        self.assertEqual(k.recall('不可复活')['hits'],[])

    def test_scope_separation_and_model_failure_are_explicit(self):
        self.ledger.create_task('scope-isolated');k=self.knowledge();self.ingest(k)
        other=self.knowledge(profile_id='other')
        self.assertEqual(other.recall('scope-isolated')['status'],'index_empty')
        with patch.object(k.models,'rerank',side_effect=RuntimeError('offline')):
            self.assertEqual(k.recall('scope-isolated')['status'],'model_unavailable')

    def test_numeric_legacy_timestamps_and_large_output_completeness(self):
        task=self.ledger.create_task('legacy')
        self.ledger.event(task,{'kind':'native_tool_result','time':1700000000.5,'tool':'list_apps','result':{'summary':'x'*31000}})
        k=self.knowledge();self.ingest(k)
        with k.db() as db:row=db.execute("SELECT id,time FROM sources WHERE kind='native_tool_result'").fetchone()
        self.assertIn('+00:00',row['time']);self.assertFalse(k.read([row['id']])['sources'][0]['complete_source'])

    def test_paged_audit_read_recovers_tail_not_retained_in_index_projection(self):
        task=self.ledger.create_task('大结果回查')
        self.ledger.event(task,{'kind':'native_tool_result','tool':'list_apps','result':{'summary':'x'*31000+'TAIL-ORIGINAL','password':'DO-NOT-READ'}})
        k=self.knowledge();self.ingest(k)
        with k.db() as db:identifier=db.execute("SELECT id FROM sources WHERE kind='native_tool_result'").fetchone()[0]
        projection=k.read([identifier],offset=30000)['sources'][0]
        self.assertNotIn('TAIL-ORIGINAL',projection['text'])
        audit=k.read([identifier],offset=30000,full_source=True)['sources'][0]
        self.assertIn('TAIL-ORIGINAL',audit['text']);self.assertNotIn('DO-NOT-READ',audit['text'])
        self.assertEqual(audit['read_mode'],'audit_text')
        with self.assertRaises(ValueError):k.read([identifier,identifier],offset=8000)

    def test_memory_tools_do_not_dispatch_or_replay_history(self):
        old=self.ledger.create_task('旧文件位于 C:\\Test\\memo.txt');k=self.knowledge();self.ledger._knowledge=k;self.ingest(k)
        bridge=self.bridge();bridge.control.set_mode('running')
        reply=bridge.call('recall','history_recall',{'query':'旧文件'})
        self.assertTrue(reply['readonly']);self.assertEqual(bridge.dispatch_count,0)
        self.assertTrue(all(x['task_id']==old for x in reply['hits']))
        read=bridge.call('read','history_read',{'source_ids':[reply['hits'][0]['source_id']]})
        self.assertTrue(read['readonly']);self.assertEqual(bridge.dispatch_count,0)

    def test_keyword_mode_has_chinese_bigrams_and_never_claims_confidence(self):
        self.assertIn('保存',terms('保存记事本'))
        self.ledger.create_task('保存记事本');k=self.knowledge();self.ingest(k)
        result=k.recall('记事本',mode='keyword')
        self.assertTrue(result['hits']);self.assertNotIn('confidence',result['hits'][0])

    def test_read_and_recall_do_not_wait_for_background_index(self):
        k=self.knowledge();ready=threading.Event();release=threading.Event()
        def block():
            with k.lock:ready.set();release.wait(5)
        worker=threading.Thread(target=block);worker.start();ready.wait(1)
        try:
            self.assertEqual(k.recall('test')['status'],'index_busy')
            self.assertEqual(k.read(['id'])['status'],'index_busy')
        finally:release.set();worker.join()

    def test_partial_index_is_reported_and_local_api_never_starts_worker(self):
        self.ledger.create_task('第一次中文保存');k=self.knowledge();self.ledger._knowledge=k;self.ingest(k)
        self.ledger.create_task('尚未入库的新任务')
        self.assertFalse(k.status()['index_complete'])
        bridge=self.bridge()
        with TestClient(create_app(Console(self.ledger,bridge.control),start_worker=False)) as client:
            self.assertEqual(client.get('/api/knowledge/status').status_code,200)
            result=client.get('/api/knowledge/recall',params={'query':'中文保存'}).json()
            self.assertEqual(result['status'],'ready');self.assertFalse(result['index_progress']['index_complete'])
            source=client.get(result['hits'][0]['source_link'])
            self.assertEqual(source.status_code,200);self.assertTrue(source.json()['sources'])
            self.assertEqual(client.get('/api/knowledge/recall',params={'query':'中文保存','before':'yesterday'}).status_code,422)
        self.assertEqual(bridge.dispatch_count,0)

    def test_clear_during_index_returns_then_invalidates_all_old_sources(self):
        self.ledger.create_task('旧原文');k=self.knowledge();self.ledger._knowledge=k;self.ingest(k)
        ready=threading.Event();release=threading.Event()
        def block():
            with k.lock:ready.set();release.wait(5)
        worker=threading.Thread(target=block);worker.start();ready.wait(1)
        try:self.ledger.clear_history()
        finally:release.set();worker.join()
        self.assertEqual(k.status()['sources'],0)

    def test_history_nodes_are_not_claimed_as_fresh_guest_observations(self):
        g=build({'id':'t','goal':'recall','state':'running','milestones':[]},[
            {'seq':1,'kind':'native_tool_result','tool':'history_recall','value':{'result':{'status':'ready','hits':[]}}}],[])
        action=next(n for n in g['nodes'] if n['id']=='action:1')
        self.assertEqual(action['kind'],'observation');self.assertEqual(action['source'],'本地历史读取')
        proof=next(n for n in g['nodes'] if n['id']=='evidence:1')
        self.assertNotEqual(proof['provenance'],'environment')
