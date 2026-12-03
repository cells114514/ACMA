"""Versioned, user-managed Soul/profiles/skills; no desktop execution."""
from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3

from .control import ROOT,now


class AgentLibrary:
    def __init__(self,history):
        self.history=history;self.path=history.directory/'agent-library.sqlite3'
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS documents(id TEXT,version INTEGER,kind TEXT,name TEXT,description TEXT,body TEXT,enabled INTEGER,state TEXT,metadata TEXT,created TEXT,PRIMARY KEY(id,version));
                CREATE TABLE IF NOT EXISTS heads(id TEXT PRIMARY KEY,version INTEGER);
                CREATE TABLE IF NOT EXISTS removed(id TEXT PRIMARY KEY,version INTEGER);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE IF NOT EXISTS snapshots(task_id TEXT PRIMARY KEY,digest TEXT,data TEXT,created TEXT);
                CREATE TABLE IF NOT EXISTS learning_jobs(task_id TEXT PRIMARY KEY,state TEXT,result TEXT,created TEXT,finished TEXT);
                CREATE TABLE IF NOT EXISTS skill_successes(skill_id TEXT,task_id TEXT,version INTEGER,created TEXT,PRIMARY KEY(skill_id,task_id));
                CREATE TABLE IF NOT EXISTS skill_usage(skill_id TEXT,version INTEGER,task_id TEXT,event TEXT,attribution TEXT,evidence_seq INTEGER,reason TEXT,created TEXT,PRIMARY KEY(skill_id,version,task_id,event));
                CREATE TABLE IF NOT EXISTS skill_issues(skill_id TEXT,version INTEGER,task_id TEXT,category TEXT,reason TEXT,evidence TEXT,created TEXT,PRIMARY KEY(skill_id,version,task_id,category));''')
            # One-time migration requested by the user. Later explicit disable
            # choices persist and are not reset on every service restart.
            if not db.execute("SELECT 1 FROM settings WHERE key='learning_policy_v2'").fetchone():
                db.execute("INSERT OR REPLACE INTO settings VALUES('auto_learning','true')")
                db.execute("INSERT INTO settings VALUES('learning_policy_v2','true')")
        self._seed()

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10);db.row_factory=sqlite3.Row
        try:
            with db:yield db
        finally:db.close()

    def _seed(self):
        root=ROOT/'resources/agent'
        seeds=[('soul','soul','ACMA','常驻角色和工作原则',root/'SOUL.md'),
               ('task-default','task_profile','通用电脑任务','新任务默认的工作方式',root/'task-default.md')]
        for file in sorted((root/'skills').glob('*/SKILL.md')):
            text=file.read_text(encoding='utf-8');name=file.parent.name
            description=next((s.split(':',1)[1].strip() for s in text.splitlines() if s.startswith('description:')),'应用操作指导')
            seeds.append((name,'skill',name,description,file))
        for identifier,kind,name,description,file in seeds:
            with self.db() as db:exists=db.execute('SELECT 1 FROM heads WHERE id=? UNION ALL SELECT 1 FROM removed WHERE id=?',(identifier,identifier)).fetchone()
            if not exists and file.exists():self.save(identifier,dict(kind=kind,name=name,description=description,body=file.read_text(encoding='utf-8'),enabled=True,state='published',metadata={'origin':'builtin'}),expected_version=0)

    def documents(self):
        with self.db() as db:rows=db.execute('SELECT d.*,(SELECT count(*) FROM skill_successes s WHERE s.skill_id=d.id) AS success_count,(SELECT count(*) FROM skill_issues i WHERE i.skill_id=d.id AND i.version=d.version) AS issue_count FROM documents d JOIN heads h ON d.id=h.id AND d.version=h.version ORDER BY d.kind,d.id').fetchall()
        return [{**dict(r),'enabled':bool(r['enabled']),'metadata':json.loads(r['metadata'])} for r in rows]

    def get(self,identifier,version=None):
        with self.db() as db:
            row=db.execute('SELECT * FROM documents WHERE id=? AND version=?',(identifier,version)).fetchone() if version else db.execute('SELECT d.* FROM documents d JOIN heads h ON d.id=h.id AND d.version=h.version WHERE d.id=?',(identifier,)).fetchone()
        if not row:raise KeyError(identifier)
        return {**dict(row),'enabled':bool(row['enabled']),'metadata':json.loads(row['metadata'])}

    def save(self,identifier,value,expected_version):
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,79}',identifier):raise ValueError('文档ID只能包含小写字母、数字和连字符')
        kind=value.get('kind');body=value.get('body','');name=value.get('name','');description=value.get('description','')
        if kind not in {'soul','task_profile','skill','experience'}:raise ValueError('未知知识类型')
        if kind=='skill' and len(identifier)>64:raise ValueError('技能ID最多64字符')
        if not isinstance(body,str) or not 1<=len(body)<=16000:raise ValueError('正文长度应为1–16000字符')
        if not isinstance(name,str) or not 1<=len(name)<=100 or not isinstance(description,str) or len(description)>600:raise ValueError('名称或说明长度无效')
        if identifier=='soul' and kind!='soul' or kind=='soul' and identifier!='soul':raise ValueError('Soul使用固定文档ID')
        state=value.get('state','published')
        if state not in {'published','candidate','validated','disabled','superseded','archived'}:raise ValueError('未知知识状态')
        if state=='archived' and kind!='skill':raise ValueError('只有技能可归档')
        if state=='archived':value={**value,'enabled':False}
        if kind=='experience' and state=='published':raise ValueError('经验候选不能直接作为已发布技能')
        metadata=value.get('metadata',{})
        if not isinstance(metadata,dict):raise ValueError('metadata必须为对象')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE');head=db.execute('SELECT version FROM heads WHERE id=?',(identifier,)).fetchone();version=head[0] if head else 0
            if version!=expected_version:raise ValueError('版本已经变化，请刷新后再编辑；未覆盖他人的修改')
            if head:
                old=db.execute('SELECT * FROM documents WHERE id=? AND version=?',(identifier,version)).fetchone()
                if old['kind']!=kind:raise ValueError('不能改变已有文档类型')
                if kind=='skill':metadata={**metadata,'last_update_origin':'user'}
                if kind=='experience':
                    metadata=json.loads(old['metadata'])
                    if body!=old['body']:state='candidate';metadata={**metadata,'validation':None}
            db.execute('INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?)',(identifier,version+1,kind,name,description,body,int(value.get('enabled',True)),state,json.dumps(metadata,ensure_ascii=False),now()))
            db.execute('INSERT OR REPLACE INTO heads VALUES(?,?)',(identifier,version+1))
            db.execute('DELETE FROM removed WHERE id=?',(identifier,))
        return self.get(identifier)

    def search_skills(self,query,*,snapshot=None,app=None,limit=5,keyword_only=False):
        # Index is disposable; source/version truth remains in this library.
        with self.history._knowledge_lock:
            if not hasattr(self,'_skill_index'):
                from .skill_index import SkillIndex
                self._skill_index=SkillIndex(self)
        return self._skill_index.search(query,documents=snapshot['skills'] if snapshot is not None else None,app=app,limit=limit,keyword_only=keyword_only)

    def report_issue(self,identifier,version,task_id,category,reason,evidence_seqs):
        if type(version) is not int or version<1:raise ValueError('技能版本无效')
        if category not in {'skill_mismatch','environment','execution'}:raise ValueError('未知技能问题分类')
        if not isinstance(reason,str) or not 5<=len(reason.strip())<=1000:raise ValueError('需用5–1000字符说明技能问题')
        if not isinstance(evidence_seqs,list) or not 1<=len(evidence_seqs)<=8 or any(type(x) is not int for x in evidence_seqs):raise ValueError('需引用1–8条实际工具证据')
        doc=self.get(identifier,version)
        if doc['kind']!='skill':raise ValueError('只能记录技能问题')
        from .workflow_graph import META,HISTORY
        with self.history.db() as db:
            loaded=any(json.loads(r[0]).get('document_id')==identifier and json.loads(r[0]).get('version')==version for r in db.execute("SELECT data FROM events WHERE task_id=? AND kind='knowledge_loaded'",(task_id,)))
            if not loaded:raise ValueError('只能反馈本任务实际读取的技能版本')
            for seq in evidence_seqs:
                row=db.execute("SELECT data FROM events WHERE task_id=? AND seq=? AND kind='native_tool_result'",(task_id,seq)).fetchone()
                if not row or json.loads(row[0]).get('tool') in META|HISTORY|{'read_skill','search_skills','report_skill_issue'}:raise ValueError('技能问题需引用本任务实际操作或环境观察，不接受其他任务或元数据')
        from .knowledge import scrub
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO skill_issues VALUES(?,?,?,?,?,?,?)',(identifier,version,task_id,category,scrub(reason.strip()),json.dumps(evidence_seqs),now()))
        return {'recorded':True,'skill_id':identifier,'version':version,'category':category,'archived':False,'instruction':'已记录分类问题；一次失败不自动归档。环境或操作错误不等于技能失效；需要时重新观察/规划。'}

    def issues(self,identifier):
        with self.db() as db:return [{**dict(r),'evidence':json.loads(r['evidence'])} for r in db.execute('SELECT * FROM skill_issues WHERE skill_id=? ORDER BY created DESC LIMIT 30',(identifier,))]

    def archive(self,identifier,expected_version,reason,restore=False):
        if type(expected_version) is not int or expected_version<1:raise ValueError('技能版本无效')
        doc=self.get(identifier)
        if doc['kind']!='skill' or type(restore) is not bool:raise ValueError('只支持技能归档或恢复')
        if not isinstance(reason,str) or not 5<=len(reason.strip())<=1000:raise ValueError('请说明归档/恢复原因（5–1000字符）')
        from .knowledge import scrub
        metadata={**doc['metadata'],'lifecycle_reason':scrub(reason.strip()),'lifecycle_time':now()}
        return self.save(identifier,{**doc,'state':'published' if restore else 'archived','enabled':restore,'metadata':metadata},expected_version)

    def rollback(self,identifier,version,expected_version):
        """回滚到指定版本：以旧内容**新增**一版（版本链只增不减），并留下审计标记。"""
        if type(version) is not int or version<1:raise ValueError('技能版本无效')
        previous=self.get(identifier,version)
        metadata={**(previous.get('metadata') or {}),'rollback_from':int(version),'rollback_at':now()}
        return self.save(identifier,{**previous,'metadata':metadata},expected_version)

    def versions(self,identifier):
        with self.db() as db:return [dict(r) for r in db.execute('SELECT version,created,state,enabled FROM documents WHERE id=? ORDER BY version DESC',(identifier,))]

    def delete(self,identifier,expected_version):
        if identifier in {'soul','task-default'}:raise ValueError('默认角色/任务设定可编辑或重置，不能删除')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE');head=db.execute('SELECT version FROM heads WHERE id=?',(identifier,)).fetchone()
            if not head or head[0]!=expected_version:raise ValueError('版本已经变化，请刷新后重试')
            db.execute('INSERT OR REPLACE INTO removed VALUES(?,?)',(identifier,head[0]))
            db.execute('DELETE FROM heads WHERE id=?',(identifier,));db.execute('DELETE FROM documents WHERE id=?',(identifier,))
            db.execute('DELETE FROM skill_successes WHERE skill_id=?',(identifier,))
            db.execute('DELETE FROM skill_issues WHERE skill_id=?',(identifier,))
            db.execute('DELETE FROM skill_usage WHERE skill_id=?',(identifier,))

    def settings(self,patch=None):
        with self.db() as db:
            if patch:
                if set(patch)-{'task_profile','auto_learning','learning_effort'}:raise ValueError('未知知识设置')
                if 'task_profile' in patch:
                    doc=self.get(patch['task_profile'])
                    if doc['kind']!='task_profile' or not doc['enabled']:raise ValueError('请选择启用的任务设定')
                if 'auto_learning' in patch and type(patch['auto_learning']) is not bool:raise ValueError('自动整理开关必须为布尔值')
                if 'learning_effort' in patch and (not isinstance(patch['learning_effort'],str) or patch['learning_effort'] not in {'none','low','high','max'}):raise ValueError('技能整理思考强度须为关闭、低、高或最高')
                for k,v in patch.items():db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(k,json.dumps(v)))
            stored={r['key']:json.loads(r['value']) for r in db.execute('SELECT * FROM settings')}
        return {'task_profile':'task-default','auto_learning':True,'learning_effort':'high',**stored}

    def derive_usage(self,task_id):
        """Ledger-derived skill usage. A read is never a success by itself.

        Attribution is step-scoped and evidence-based: a skill is in force for
        an action only when it was read earlier *in that action's step* (explicit
        ``step_id`` or the step that was in progress at read time). Several
        skills can therefore be attributed in one task, each backed by its own
        step evidence. Reads that cannot be tied to a later action — including
        reads that happen after the actions — stay ``unattributed`` and never
        inherit a whole-task success.
        """
        task=self.history.task(task_id)
        if not task:return {'task_id':task_id,'status':'unknown_task','skills':[]}
        with self.history.db() as db:
            rows=[(r['seq'],r['kind'],json.loads(r['data'])) for r in db.execute('SELECT seq,kind,data FROM events WHERE task_id=? ORDER BY seq',(task_id,))]
        from .workflow_graph import META,HISTORY,READ
        metadata=META|HISTORY|READ|{'report_skill_issue','reconcile_action','read_skill','search_skills'}
        loads=[];actions=[];plans=[]
        for seq,kind,event in rows:
            if kind=='knowledge_loaded' and event.get('document_kind')=='skill' and isinstance(event.get('document_id'),str):
                loads.append({'seq':seq,'skill_id':event['document_id'],'version':event.get('version'),
                    'evidence_id':event.get('evidence_id'),'step_id':event.get('step_id'),
                    'run_id':event.get('run_id')})
            elif kind=='plan_updated':
                steps=(event.get('value') or {}).get('steps') or []
                plans.append((seq,{step['id']:step.get('status') for step in steps if isinstance(step,dict) and step.get('id')}))
            elif kind=='native_tool_result' and event.get('tool') not in metadata:
                result=event.get('result') or {}
                verification=result.get('verification')
                if not isinstance(verification,dict):verification={}
                refused=verification.get('status') in {'refused','unknown','unverified','not_verified','skipped'}
                effect=result.get('effect')
                failed=(bool(result.get('error')) or result.get('state') in {'failed','timed_out','stopped','cancelled','unknown'}
                        or result.get('dispatched') is False or result.get('ok') is False or refused
                        or effect in {'unverifiable','refused','failed','unknown','not_verified'})
                actions.append({'seq':seq,'tool':event.get('tool'),'step_id':event.get('step_id'),
                    'run_id':event.get('run_id'),'failed':failed,'not_dispatched':result.get('dispatched') is False,
                    'verification_refused':refused})
        def statuses_at(limit=None):
            current={}
            for seq,statuses in plans:
                if limit is not None and seq>=limit:break
                current=statuses
            return current
        def load_step(load):
            if isinstance(load.get('step_id'),str):return load['step_id']
            in_progress=[step for step,status in statuses_at(load['seq']).items() if status=='in_progress']
            return in_progress[-1] if len(in_progress)==1 else None
        with self.db() as db:
            issues={(row[0],row[1]) for row in db.execute("SELECT skill_id,version FROM skill_issues WHERE task_id=? AND category='skill_mismatch'",(task_id,))}
            known={(row[0],row[1]) for row in db.execute("SELECT id,version FROM documents WHERE kind='skill'")}
        unique={}
        for load in loads:
            key=(load['skill_id'],load['version']);step=load_step(load)
            entry=unique.setdefault(key,{'skill_id':load['skill_id'],'version':load['version'],
                'first_event_seq':load['seq'],'evidence_id':load.get('evidence_id'),'steps':set(),'reads':0,
                'read_events':[],'run_unknown':False})
            entry['read_events'].append({'seq':load['seq'],'step':step,'evidence_id':load.get('evidence_id'),'run_id':load.get('run_id')})
            entry['reads']+=1
            if step:entry['steps'].add(step)
        # Per action, only reads that happened earlier *and in that same known
        # step* count. A later re-read never retroactively changes an earlier
        # linkage, and an unknown step (None on either side) never counts.
        attempts={}
        for action in actions:
            if not action['step_id']:continue
            candidates=[(key,read) for key,entry in unique.items() for read in entry['read_events']
                if read['step']==action['step_id'] and read['seq']<action['seq']
                and not (read.get('run_id') and action.get('run_id') and read['run_id']!=action['run_id'])]
            if not candidates:continue
            key,read=max(candidates,key=lambda item:(item[1]['seq'],item[0]))
            attempts.setdefault(key,[]).append(action)
            if not read.get('run_id') or not action.get('run_id'):
                unique[key]['run_unknown']=True
        final=statuses_at();verified=task['state']=='verified';skills=[];attributed=[]
        for key,entry in sorted(unique.items(),key=lambda item:item[1]['first_event_seq']):
            used=attempts.get(key,[])
            steps_completed=all(final.get(action['step_id'])=='completed' for action in used)
            if key in issues:event,reason='unattributed','reported_inapplicable'
            elif not actions:event,reason='loaded',None
            elif not used:event,reason='unattributed','step_unknown' if not entry['steps'] else 'no_step_linked_action'
            elif verified and steps_completed and not any(action['failed'] for action in used):event,reason='succeeded',None
            else:event,reason='attempted',None
            if event=='succeeded':attributed.append([entry['skill_id'],entry['version']])
            skills.append({'skill_id':entry['skill_id'],'version':entry['version'],'event':event,
                'reads':entry['reads'],'steps':sorted(entry['steps']),'action_seqs':[action['seq'] for action in used],
                'attribution':('step_linked_run_unknown' if used and entry.get('run_unknown') else
                               'step_linked' if used else 'not_attributed'),
                'read_seqs':[read['seq'] for read in entry['read_events']],
                'loaded_event_seq':entry['read_events'][0]['seq'] if entry['read_events'] else None,
                'evidence_id':entry.get('evidence_id'),'reason':reason,'known_version':key in known})
        return {'task_id':task_id,'status':'derived','state':task['state'],'action_count':len(actions),
            'attributed':attributed,'rule':'step_linked_actions','skills':skills}

    def usage(self,task_id):
        derived=self.derive_usage(task_id)
        with self.db() as db:
            stored=[dict(row) for row in db.execute('SELECT * FROM skill_usage WHERE task_id=? ORDER BY skill_id',(task_id,))]
        return {**derived,'persisted':stored}

    def record_success(self,task_id):
        """Idempotent, attributed success counting; legacy skill_successes stays readable."""
        derived=self.derive_usage(task_id)
        if derived.get('state')!='verified' or not derived.get('action_count'):return 0
        count=0
        with self.db() as db:
            for entry in derived['skills']:
                db.execute('INSERT OR IGNORE INTO skill_usage VALUES(?,?,?,?,?,?,?,?)',
                    (entry['skill_id'],entry['version'],task_id,entry['event'],entry['attribution'],entry['loaded_event_seq'],entry['reason'],now()))
                if entry['event']!='succeeded' or not entry['known_version']:continue
                if not db.execute("SELECT 1 FROM documents WHERE id=? AND version=? AND kind='skill'",(entry['skill_id'],entry['version'])).fetchone():continue
                count+=db.execute('INSERT OR IGNORE INTO skill_successes VALUES(?,?,?,?)',(entry['skill_id'],task_id,entry['version'],now())).rowcount
        return count

    def snapshot(self,task_id):
        with self.db() as db:row=db.execute('SELECT data FROM snapshots WHERE task_id=?',(task_id,)).fetchone()
        if row:return json.loads(row[0])
        docs=self.documents();settings=self.settings();soul=next(d for d in docs if d['id']=='soul')
        task=next((d for d in docs if d['id']==settings['task_profile'] and d['kind']=='task_profile' and d['enabled']),None)
        if not task:raise ValueError('默认任务设定已停用；请在设置选择可用版本')
        selected=[soul,task]+[d for d in docs if d['kind']=='skill' and d['enabled'] and d['state']=='published']
        content={'soul':soul,'task_profile':task,'skills':[d for d in selected if d['kind']=='skill']}
        content['digest']=hashlib.sha256(json.dumps(content,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:20]
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO snapshots VALUES(?,?,?,?)',(task_id,content['digest'],json.dumps(content,ensure_ascii=False),now()))
            stored=db.execute('SELECT data FROM snapshots WHERE task_id=?',(task_id,)).fetchone()[0]
        return json.loads(stored)

    def clear_task_history(self):
        with self.db() as db:
            # Restore built-in/user-authored skills to the latest manual
            # version when later automatic learning revised their workflow.
            for row in db.execute("SELECT DISTINCT id FROM documents WHERE kind='skill' AND coalesce(json_extract(metadata,'$.origin'),'')!='learned'").fetchall():
                identifier=row['id']
                db.execute("DELETE FROM documents WHERE id=? AND json_extract(metadata,'$.last_update_origin')='learned'",(identifier,))
                version=db.execute('SELECT max(version) FROM documents WHERE id=?',(identifier,)).fetchone()[0]
                if version:db.execute('UPDATE heads SET version=? WHERE id=?',(version,identifier))
            derived=[r['id'] for r in db.execute('SELECT DISTINCT id FROM documents WHERE kind=\'experience\' OR json_extract(metadata,\'$.origin\')=\'learned\'')]
            for identifier in derived:
                db.execute('DELETE FROM heads WHERE id=?',(identifier,));db.execute('DELETE FROM documents WHERE id=?',(identifier,))
            db.execute('DELETE FROM snapshots');db.execute('DELETE FROM learning_jobs');db.execute('DELETE FROM skill_successes');db.execute('DELETE FROM skill_issues');db.execute('DELETE FROM skill_usage')
        from .skill_index import SkillIndex
        SkillIndex(self).clear()


def soul_prompt(snapshot):
    doc=snapshot['soul']
    body=f"版本 {doc['version']}\n"+doc['body'] if doc['enabled'] else '该配置已停用，使用简洁中文电脑助手表达。'
    return '\n<acma_soul>\n用户管理的对话角色与表达默认值；当前用户要求、固定执行规则和实时状态优先，角色不改变工具参数和证据要求：\n'+body+'\n</acma_soul>'


def virtual_files(snapshot):
    files={}
    for label,key in [('SOUL.md','soul'),('TASK.md','task_profile')]:
        doc=snapshot[key];files['/'+label]=f"版本 {doc['version']}\n"+doc['body'] if doc['enabled'] else '该配置已停用。'
    for doc in snapshot['skills']:
        # Metadata is authoritative; normalize frontmatter to the actual ID.
        body=doc['body'];body=re.sub(r'^---\s*\n.*?\n---\s*\n','',body,count=1,flags=re.S)
        description=json.dumps(doc['description']+'（固定版本 '+str(doc['version'])+'）',ensure_ascii=False)
        files['/skills/'+doc['id']+'/SKILL.md']=f"---\nname: {doc['id']}\ndescription: {description}\n---\n\n"+body
    return files
