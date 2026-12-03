"""Derived local skill RAG. Versioned library documents remain authoritative."""
from array import array
from contextlib import contextmanager
import hashlib
import json
import math
import sqlite3
import threading
import time

from .knowledge import terms


class SkillIndex:
    def __init__(self,library,models=None):
        self.library=library;self.path=library.history.directory/'skill-index.sqlite3'
        self.models=models;self.lock=threading.RLock()
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS skill_sources(id TEXT,version INTEGER,hash TEXT,revision TEXT,PRIMARY KEY(id,version));
                CREATE TABLE IF NOT EXISTS skill_chunks(id TEXT,version INTEGER,part INTEGER,text TEXT,vector BLOB,PRIMARY KEY(id,version,part));''')

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=5);db.row_factory=sqlite3.Row
        try:
            with db:yield db
        finally:db.close()

    def clear(self):
        with self.lock,self.db() as db:
            db.execute('DELETE FROM skill_chunks');db.execute('DELETE FROM skill_sources')

    def _models(self):
        if self.models is not None:return self.models
        knowledge=self.library.history.knowledge()
        return knowledge.models if knowledge.enabled else None

    @staticmethod
    def slices(doc):
        prefix=doc['name']+'\n'+doc['description']+'\n'
        body=doc['body']
        return [prefix+body[i:i+480] for i in range(0,max(1,len(body)),430)]

    def search(self,query,*,documents=None,app=None,limit=5,keyword_only=False):
        if not isinstance(query,str) or not query.strip() or len(query)>2000:raise ValueError('技能检索词应为1–2000字符')
        if type(limit) is not int or not 1<=limit<=8:raise ValueError('技能检索最多返回1–8项')
        if app is not None and (not isinstance(app,str) or not app.strip() or len(app)>100):raise ValueError('应用筛选无效')
        started=time.perf_counter()
        docs=[d for d in (documents if documents is not None else self.library.documents()) if d['kind']=='skill' and d['enabled'] and d['state']=='published']
        if app:
            docs=[d for d in docs if app.casefold() in (d['id']+' '+d['name']+' '+d['description']+' '+str(d['metadata'].get('app',''))).casefold()]
        if not docs:return {'status':'ready','hits':[],'eligible_skills':0,'readonly':True,'mode':'empty'}
        if keyword_only:
            # Model-free channel for the automatic planning block: no embed/rerank
            # call, same deterministic term matching the history keyword channel uses.
            value=self._keyword(query,docs,limit,'keyword_only',started)
            return {**value,'status':'ready','mode':'keyword'}
        if not self.lock.acquire(timeout=.2):return {'status':'busy','hits':[],'readonly':True,'instruction':'技能索引忙，不代表没有匹配技能。'}
        try:
            try:return self._search(query,docs,limit,started)
            except (RuntimeError,OSError,ValueError):
                return self._keyword(query,docs,limit,'local_model_unavailable',started)
        finally:self.lock.release()

    def _keyword(self,query,docs,limit,reason,started):
        wanted=terms(query)
        ranked=sorted(((sum(min(v,terms(d['name']+' '+d['description']+' '+d['body'])[k]) for k,v in wanted.items()),d) for d in docs),key=lambda p:(-p[0],p[1]['id']))
        hits=[self.hit(d,score,0) for score,d in ranked if score>0][:limit]
        return {'status':'fallback','mode':'keyword','reason':reason,'hits':hits,'eligible_skills':len(docs),'readonly':True,
                'seconds':round(time.perf_counter()-started,3),'instruction':'当前为本地关键词检索，不是向量重排；没有命中不证明没有适用技能。正文用read_file按需读取。'}

    @staticmethod
    def hit(doc,score,similarity):
        return {'id':doc['id'],'version':doc['version'],'name':doc['name'],'description':doc['description'],
                'path':'/knowledge/skills/'+doc['id']+'/SKILL.md','success_count':doc.get('success_count',0),
                'score':float(score),'similarity':float(similarity),'knowledge_only':True}

    def _search(self,query,docs,limit,started):
        models=self._models()
        if models is None:return self._keyword(query,docs,limit,'local_retrieval_disabled',started)
        revision=models.fingerprint;wanted=terms(query);by_key={(d['id'],d['version']):d for d in docs}
        # Bounded incremental indexing; prioritize query-related new documents.
        ordered=sorted(docs,key=lambda d:(-sum(min(v,terms(d['name']+' '+d['description']+' '+d['body'])[k]) for k,v in wanted.items()),d['id']))
        updated=0;pending=0
        for doc in ordered:
            chunks=self.slices(doc);digest=hashlib.sha256(json.dumps(chunks,ensure_ascii=False).encode()).hexdigest()
            with self.db() as db:old=db.execute('SELECT hash,revision FROM skill_sources WHERE id=? AND version=?',(doc['id'],doc['version'])).fetchone()
            if old and old['hash']==digest and old['revision']==revision:continue
            if updated>=8:pending+=1;continue
            vectors=[]
            for i in range(0,len(chunks),8):vectors.extend(models.embed(chunks[i:i+8]))
            if len(vectors)!=len(chunks) or any(not v or not all(math.isfinite(x) for x in v) for v in vectors):raise ValueError('Invalid skill embeddings')
            with self.db() as db:
                db.execute('DELETE FROM skill_chunks WHERE id=? AND version=?',(doc['id'],doc['version']))
                db.executemany('INSERT INTO skill_chunks VALUES(?,?,?,?,?)',[(doc['id'],doc['version'],i,text,array('f',v).tobytes()) for i,(text,v) in enumerate(zip(chunks,vectors))])
                db.execute('INSERT OR REPLACE INTO skill_sources VALUES(?,?,?,?)',(doc['id'],doc['version'],digest,revision))
            updated+=1
        vector=models.embed([query],query=True)[0];ranked=[]
        with self.db() as db:
            for row in db.execute('SELECT c.* FROM skill_chunks c JOIN skill_sources s ON c.id=s.id AND c.version=s.version WHERE s.revision=?',(revision,)):
                key=(row['id'],row['version'])
                if key not in by_key:continue
                stored=array('f');stored.frombytes(row['vector'])
                if len(stored)!=len(vector):raise ValueError('Skill embedding dimension mismatch')
                dense=sum(a*b for a,b in zip(stored,vector));lex=sum(min(v,terms(row['text'])[k]) for k,v in wanted.items())/max(1,sum(wanted.values()))
                ranked.append((dense+.15*lex,key,row['text']))
        # Keep at most two passages per document in the reranker batch.
        batch=[];counts={}
        for item in sorted(ranked,key=lambda i:(-i[0],i[1],i[2])):
            if counts.get(item[1],0)>=2:continue
            counts[item[1]]=counts.get(item[1],0)+1;batch.append(item)
            if len(batch)>=32:break
        scores=models.rerank(query,[r[2] for r in batch])
        if len(scores)!=len(batch) or not all(math.isfinite(x) for x in scores):raise ValueError('Invalid skill rerank response')
        hits=[];seen=set()
        for score,(similarity,key,_) in sorted(zip(scores,batch),key=lambda x:(-x[0],x[1][1])):
            if key in seen:continue
            seen.add(key);hits.append(self.hit(by_key[key],score,similarity))
            if len(hits)>=limit:break
        return {'status':'partial' if pending else 'ready','mode':'hybrid_reranked','hits':hits,'eligible_skills':len(docs),
                'pending_index_documents':pending,'indexed_documents':updated,'model_revision':revision,'readonly':True,
                'seconds':round(time.perf_counter()-started,3),
                'instruction':'分数是相关排序，不是成功概率。只返回固定版本简介，正文用read_file按需读取；partial时可继续搜索，未命中不证明没有技能。'}
