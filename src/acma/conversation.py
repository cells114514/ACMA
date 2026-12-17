"""Single conversation, task ledger and rebuildable milestone projections."""
import json
from pathlib import Path
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from .control import ROOT, now
from .qq_trace import attach as attach_qq
from .model_session import clean_display


TERMINAL = {'verified', 'answered', 'ignored', 'cancelled', 'error', 'needs_human', 'needs_review', 'budget_exhausted'}

def message_row(row):
    value=dict(row)
    for key in ('attachments','screenshots'):value[key]=json.loads(value.get(key) or '[]')
    return value


class ConversationStore:
    def __init__(self, directory=None):
        self.directory = Path(directory or ROOT / 'runtime' / 'console')
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / 'conversation.sqlite3'
        self._knowledge_lock=threading.Lock()
        with self.db() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,goal TEXT,state TEXT,created TEXT,finished TEXT,result TEXT,legacy_session TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT,time TEXT,kind TEXT,data TEXT);
                CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,task_id TEXT,role TEXT,text TEXT,time TEXT);
                CREATE TABLE IF NOT EXISTS milestones(task_id TEXT,step_id TEXT,title TEXT,status TEXT,revision INTEGER,data TEXT,PRIMARY KEY(task_id,step_id));
                CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY,task_id TEXT,step_id TEXT,path TEXT,time TEXT,kind TEXT);
                CREATE TABLE IF NOT EXISTS tool_requests(call_id TEXT PRIMARY KEY,task_id TEXT,tool TEXT,state TEXT,result TEXT);
                CREATE INDEX IF NOT EXISTS events_task ON events(task_id,seq);
                CREATE INDEX IF NOT EXISTS events_kind ON events(kind,seq);
                CREATE TABLE IF NOT EXISTS submissions(id TEXT PRIMARY KEY,task_id TEXT,text TEXT,supplement INTEGER);
            ''')
            columns={r['name'] for r in db.execute('PRAGMA table_info(tool_requests)')}
            if 'arguments' not in columns:db.execute('ALTER TABLE tool_requests ADD COLUMN arguments TEXT')
            message_columns={r['name'] for r in db.execute('PRAGMA table_info(messages)')}
            for name,kind in [('source_event_seq','INTEGER'),('step_id','TEXT'),('link_kind','TEXT'),('attachments',"TEXT NOT NULL DEFAULT '[]'"),('screenshots',"TEXT NOT NULL DEFAULT '[]'")]:
                if name not in message_columns:db.execute(f'ALTER TABLE messages ADD COLUMN {name} {kind}')
            db.execute('INSERT OR IGNORE INTO settings VALUES(?,?)', ('conversation_id', str(uuid.uuid4())))
        from .schema import ensure_schema
        ensure_schema(self)  # 共享表结构的唯一迁移入口（表创建之后执行）

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    @property
    def conversation_id(self):
        with self.db() as db:
            return db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()[0]

    def setting(self, key, default=None, value=None):
        with self.db() as db:
            if value is not None:
                db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, json.dumps(value)))
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def create_task(self, goal, legacy_session=None,attachments=None):
        identifier = 'task-' + uuid.uuid4().hex
        with self.db() as db:
            db.execute('INSERT INTO tasks(id,goal,state,created,finished,result,legacy_session) '
                       'VALUES(?,?,?,?,?,?,?)',
                       (identifier, goal, 'queued', now(), None, None, legacy_session))
        self.message(identifier, 'user', goal,attachments=attachments)
        return identifier

    def submission(self, identifier, text, supplement):
        with self.db() as db:row=db.execute('SELECT * FROM submissions WHERE id=?',(identifier,)).fetchone()
        if row and (row['text']!=text or bool(row['supplement'])!=supplement):
            raise ValueError('同一消息编号的内容发生变化，未重复提交')
        return row['task_id'] if row else None

    def remember_submission(self, identifier, task_id, text, supplement):
        with self.db() as db:db.execute('INSERT INTO submissions VALUES(?,?,?,?)',(identifier,task_id,text,int(supplement)))

    def message(self, task_id, role, text, *, source_event_seq=None, step_id=None, link_kind=None,attachments=None,screenshots=None):
        identifier=uuid.uuid4().hex
        pictures=self.screenshot_refs(screenshots) if screenshots else []
        if pictures and role!='assistant':raise ValueError('Only assistant replies may attach controller screenshots')
        with self.db() as db:
            if source_event_seq is not None and not db.execute('SELECT 1 FROM events WHERE seq=? AND task_id=?',(source_event_seq,task_id)).fetchone():
                raise ValueError('Message event must belong to the same task')
            db.execute('INSERT INTO messages(id,task_id,role,text,time,source_event_seq,step_id,link_kind,attachments,screenshots) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (identifier, task_id, role, text, now(), source_event_seq, step_id, link_kind,json.dumps(attachments or []),json.dumps(pictures)))
        return identifier

    def event(self, task_id, event):
        if event.get('task_id',task_id)!=task_id:raise ValueError('Event task identity mismatch')
        if event.get('kind')=='plan_updated' and event.get('value',{}).get('task_id',task_id)!=task_id:raise ValueError('Plan task identity mismatch')
        event = clean_display(event)
        with self.db() as db:
            cursor = db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                                (task_id, event.get('time', now()), event['kind'], json.dumps(event, ensure_ascii=False)))
            seq = cursor.lastrowid
            if event['kind'] == 'plan_updated':
                plan = event['value']
                previous=[json.loads(r['data']) for r in db.execute('SELECT data FROM milestones WHERE task_id=? ORDER BY rowid',(task_id,))]
                previous.sort(key=lambda s:s.get('route_order',0))
                old_steps={s['id']:s for s in previous};order=[s['id'] for s in previous]
                current=plan.get('steps',[]);ids=[s['id'] for s in current]
                for index,identifier in enumerate(ids):
                    if identifier in order:continue
                    following=next((i for i in ids[index+1:] if i in order),None)
                    if following:position=order.index(following)
                    elif index and ids[index-1] in order:position=order.index(ids[index-1])+1
                    else:position=len(order)
                    order.insert(position,identifier)
                for step in current + plan.get('historical_steps', []):
                    if step['id'] not in order:order.append(step['id'])
                    old=old_steps.get(step['id'],{})
                    value = {**old, **step, 'revision': plan['revision'],
                             'created_revision':old.get('created_revision',old.get('revision',plan['revision'])),
                             'route_order':order.index(step['id'])}
                    db.execute('INSERT OR REPLACE INTO milestones VALUES(?,?,?,?,?,?)',
                               (task_id, step['id'], step['title'], step['status'], plan['revision'], json.dumps(value, ensure_ascii=False)))
            if event['kind']=='submitted' and event.get('step_id'):
                row=db.execute('SELECT data FROM milestones WHERE task_id=? AND step_id=?',(task_id,event['step_id'])).fetchone()
                if row:
                    value=json.loads(row[0])
                    if value['status']=='pending':
                        value['status']='in_progress'
                        db.execute("UPDATE milestones SET status='in_progress',data=? WHERE task_id=? AND step_id=?",(json.dumps(value,ensure_ascii=False),task_id,event['step_id']))
            if event['kind'] == 'session_finished':
                result = event['result']
                db.execute('UPDATE tasks SET state=?,finished=?,result=? WHERE id=?',
                           (result['state'], now() if result['state'] in TERMINAL else None, json.dumps(result, ensure_ascii=False), task_id))
        return seq

    def task_state(self, task_id, state, result=None):
        with self.db() as db:
            db.execute('UPDATE tasks SET state=?,finished=?,result=coalesce(?,result) WHERE id=?',
                       (state, now() if state in TERMINAL else None,
                        json.dumps(result, ensure_ascii=False) if result else None, task_id))

    def add_artifact(self, task_id, step_id, path, kind='milestone', captured_at=None):
        resolved = Path(path).resolve()
        allowed = (ROOT / 'runtime' / 'p1-control').resolve()
        if not resolved.is_relative_to(allowed) or not resolved.is_file():
            raise ValueError('Only existing controller captures may be exposed')
        identifier = uuid.uuid4().hex
        with self.db() as db:
            prior=db.execute('SELECT id FROM artifacts WHERE task_id=? AND step_id IS ? AND path=?',(task_id,step_id,str(resolved))).fetchone()
            if prior:return prior['id']
            db.execute('INSERT INTO artifacts(id,task_id,step_id,path,time,kind) VALUES(?,?,?,?,?,?)',
                       (identifier, task_id, step_id, str(resolved), captured_at or now(), kind))
        return identifier

    def recover_captures(self, control):
        """Re-index real retained captures. No capture or task is executed."""
        from datetime import datetime
        def seconds(value):
            try:return float(value) if isinstance(value,(int,float)) else datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()
            except (ValueError,TypeError,AttributeError):return 0
        with self.db() as db:tasks=[r['id'] for r in db.execute('SELECT id FROM tasks')]
        count=0
        for task_id in tasks:
            events=[];cursor=0
            while True:
                page=self.events(cursor,task_id,1000);events+=page
                if len(page)<1000:break
                cursor=page[-1]['event_seq']
            steps=(self.task(task_id) or {}).get('milestones',[])
            fallback=next((s['id'] for s in reversed(steps) if s['status']!='replaced'),None)
            with control.db() as db:rows=[dict(r) for r in db.execute("SELECT id,finished,result FROM actions WHERE task_id=? AND state='succeeded' ORDER BY finished",(task_id,))]
            for row in rows:
                result=json.loads(row['result'] or '{}');path=result.get('image_path')
                if not path:continue
                matched=next((e for e in events if e.get('action_id')==row['id'] or (isinstance(e.get('result'),dict) and e['result'].get('action_id')==row['id'])),{})
                failures=[e for e in events if e['kind']=='milestone_capture_unavailable' and 0<=seconds(e.get('time'))-seconds(row['finished'])<5]
                step_id=matched.get('step_id') or (min(failures,key=lambda e:seconds(e['time']))['step_id'] if failures else fallback)
                try:
                    with self.db() as db:before=db.execute('SELECT count(*) FROM artifacts').fetchone()[0]
                    self.add_artifact(task_id,step_id,path,'recovered',row['finished'])
                    with self.db() as db:after=db.execute('SELECT count(*) FROM artifacts').fetchone()[0]
                    count+=after-before
                except (OSError,ValueError):continue
        return count

    def artifact(self, identifier, task_id=None):
        """截图路径。带 task_id 时校验归属：其他任务的截图不因 ID 可猜而可读。"""
        with self.db() as db:
            row = db.execute('SELECT * FROM artifacts WHERE id=?', (identifier,)).fetchone()
        if not row:
            raise KeyError(identifier)
        if task_id is not None and row['task_id'] != task_id:
            raise ValueError('截图不属于当前任务：' + identifier)
        path = Path(row['path']).resolve()
        if not path.is_relative_to((ROOT / 'runtime' / 'p1-control').resolve()):
            raise ValueError('Capture path escaped controller directory')
        return path

    def screenshot_refs(self, identifiers, task_id=None):
        if not isinstance(identifiers,list) or not 1<=len(identifiers)<=4 or any(not isinstance(i,str) for i in identifiers) or len(set(identifiers))!=len(identifiers):
            raise ValueError('请选择1到4张不同的已登记截图编号')
        pictures=[]
        for identifier in identifiers:
            try:path=self.artifact(identifier)
            except (KeyError,ValueError):raise ValueError('截图不存在或已清空：'+identifier) from None
            if not path.is_file():raise ValueError('截图文件已不可用：'+identifier)
            with self.db() as db:row=db.execute('SELECT id,task_id,step_id,time,kind FROM artifacts WHERE id=?',(identifier,)).fetchone()
            pictures.append({**dict(row),'url':'/api/artifacts/'+identifier})
        return pictures

    def screenshot_catalog(self,limit=12,task_id=None):
        """截图目录。task_id 给定时只返回该任务的截图，避免挤占其他任务的目录。"""
        with self.db() as db:
            if task_id is None:
                rows=db.execute('SELECT id,task_id,step_id,time,kind FROM artifacts ORDER BY time DESC,rowid DESC LIMIT ?',(limit,)).fetchall()
            else:
                rows=db.execute('SELECT id,task_id,step_id,time,kind FROM artifacts WHERE task_id=? ORDER BY time DESC,rowid DESC LIMIT ?',(task_id,limit)).fetchall()
        return [dict(row) for row in rows]

    def tool_begin(self, call_id, task_id, tool, arguments=None):
        canonical=json.dumps(arguments,sort_keys=True,ensure_ascii=False,separators=(',',':')) if arguments is not None else None
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM tool_requests WHERE call_id=?', (call_id,)).fetchone()
            if row:
                if row['task_id'] != task_id or row['tool'] != tool:
                    raise ValueError('Tool replay identity mismatch')
                if row['arguments'] != canonical:
                    raise ValueError('Tool replay arguments mismatch')
                if row['state'] != 'finished':
                    raise RuntimeError('Previous tool dispatch is unresolved; do not replay')
                return json.loads(row['result'])
            db.execute('INSERT INTO tool_requests(call_id,task_id,tool,state,result,arguments) VALUES(?,?,?,?,?,?)', (call_id, task_id, tool, 'running', None,canonical))
        return None

    def tool_finish(self, call_id, result):
        with self.db() as db:
            db.execute("UPDATE tool_requests SET state='finished',result=? WHERE call_id=?",
                       (json.dumps(clean_display(result), ensure_ascii=False), call_id))

    def events(self, after=0, task_id=None, limit=300):
        with self.db() as db:
            rows = db.execute('SELECT * FROM events WHERE seq>? AND (? IS NULL OR task_id=?) ORDER BY seq LIMIT ?',
                              (after, task_id, task_id, min(limit, 1000))).fetchall()
        return [{'time':r['time'],**json.loads(r['data']), 'event_seq': r['seq'], 'task_id': r['task_id']} for r in rows]

    def event_cursor(self):
        """Notifications need an indexed sequence only, never model payloads."""
        with self.db() as db:return db.execute('SELECT coalesce(max(seq),0) FROM events').fetchone()[0]

    def reasoning_report(self,task_id,step_id=None):
        from .reasoning_report import report
        with self.db() as db:
            if not db.execute('SELECT 1 FROM tasks WHERE id=?',(task_id,)).fetchone():raise KeyError(task_id)
            rows=db.execute("""SELECT seq,time,json_extract(data,'$.phase') AS phase,
                json_extract(data,'$.turn') AS turn,json_extract(data,'$.step_id') AS step_id,
                json_extract(data,'$.plan_revision') AS revision,json_extract(data,'$.settings') AS settings,
                json_extract(data,'$.configured_planning_settings') AS configured,
                json_extract(data,'$.reasoning_trace') AS trace,
                json_extract(data,'$.context.reasoning_policy') AS policy,
                json_extract(data,'$.context.plan.current_step_id') AS current_step,
                json_extract(data,'$.context.plan.steps') AS steps
                FROM events WHERE task_id=? AND kind='model_request' ORDER BY seq""",(task_id,)).fetchall()
        return report(task_id,rows,step_id)

    def workflow_graph(self,task_id,full=False):
        from .workflow_graph import build
        task=self.task(task_id)
        if not task:raise KeyError(task_id)
        with self.db() as db:
            latest=db.execute('SELECT coalesce(max(seq),0) FROM events WHERE task_id=?',(task_id,)).fetchone()[0]
            artifacts=[dict(r) for r in db.execute('SELECT id,path,step_id,time,kind FROM artifacts WHERE task_id=?',(task_id,))]
            messages=[dict(r) for r in db.execute('SELECT * FROM messages WHERE task_id=? ORDER BY time,rowid',(task_id,))]
            key=(task_id,latest,len(artifacts),task['state'],len(messages),full,task.get('qq',{}).get('version'))
            cache=dict(getattr(self,'_workflow_cache',{}))
            if key in cache:return cache[key]
            rows=db.execute("SELECT seq,time,kind,data FROM events WHERE task_id=? AND kind IN ('plan_updated','native_tool_result','model_response','planning_requested','agent_feedback') ORDER BY seq",(task_id,)).fetchall()
            arguments={r['call_id']:json.loads(r['arguments'] or '{}') for r in db.execute('SELECT call_id,arguments FROM tool_requests WHERE task_id=?',(task_id,))}
        records=[]
        for row in rows:
            value=json.loads(row['data'])
            records.append({'seq':row['seq'],'time':row['time'],'kind':row['kind'],'value':value,
                            'step_id':value.get('step_id'),'tool':value.get('tool'),
                            'arguments':arguments.get(value.get('call_id'),{})})
        result={**build(task,records,artifacts,limit=None if full else 180),'event_seq':latest}
        from .message_links import associate
        result=associate(result,messages,records,task)
        if len(cache)>=4:cache.pop(next(iter(cache)))
        cache[key]=result;self._workflow_cache=cache
        return result

    def snapshot(self, limit=50):
        with self.db() as db:
            tasks = [dict(r) for r in db.execute('SELECT * FROM tasks ORDER BY created DESC LIMIT ?', (min(limit, 500),))]
            messages = [message_row(r) for r in db.execute('SELECT * FROM messages ORDER BY time DESC,rowid DESC LIMIT 150')][::-1]
            sequence = db.execute('SELECT coalesce(max(seq),0) FROM events').fetchone()[0]
            attach_qq(db, tasks)
            for task in tasks:
                task['result'] = json.loads(task['result']) if task['result'] else None
                task['milestones'] = [json.loads(r['data']) for r in db.execute('SELECT data FROM milestones WHERE task_id=? ORDER BY rowid', (task['id'],))]
                task['artifacts'] = [{k: r[k] for k in ('id','step_id','time','kind')} for r in db.execute('SELECT * FROM artifacts WHERE task_id=?', (task['id'],))]
        return {'conversation_id': self.conversation_id, 'tasks': tasks, 'messages': messages, 'event_seq': sequence}

    def task(self, identifier):
        with self.db() as db:
            row=db.execute('SELECT * FROM tasks WHERE id=?',(identifier,)).fetchone()
            if row is None:return None
            task=dict(row)
            attach_qq(db, [task])
            task['result']=json.loads(task['result']) if task['result'] else None
            task['milestones']=[json.loads(r['data']) for r in db.execute('SELECT data FROM milestones WHERE task_id=? ORDER BY rowid',(identifier,))]
            task['artifacts']=[{k:r[k] for k in ('id','step_id','time','kind')} for r in db.execute('SELECT * FROM artifacts WHERE task_id=?',(identifier,))]
            return task

    def messages(self, before=None):
        with self.db() as db:
            boundary=db.execute('SELECT rowid,time FROM messages WHERE id=?',(before,)).fetchone() if before else None
            if boundary:
                rows=db.execute('SELECT * FROM messages WHERE time<? OR (time=? AND rowid<?) ORDER BY time DESC,rowid DESC LIMIT 150',(boundary['time'],boundary['time'],boundary['rowid']))
            else:rows=db.execute('SELECT * FROM messages ORDER BY time DESC,rowid DESC LIMIT 150')
            return [message_row(r) for r in rows][::-1]

    def task_messages(self, identifier):
        with self.db() as db:return [message_row(r) for r in db.execute('SELECT * FROM messages WHERE task_id=? ORDER BY time,rowid',(identifier,))]

    def neighbors(self,identifier):
        with self.db() as db:
            task=db.execute('SELECT created,id FROM tasks WHERE id=?',(identifier,)).fetchone()
            if not task:return {'previous':None,'next':None}
            earlier=db.execute('SELECT id,goal FROM tasks WHERE (created,id)<(?,?) ORDER BY created DESC,id DESC LIMIT 1',(task['created'],identifier)).fetchone()
            later=db.execute('SELECT id,goal FROM tasks WHERE (created,id)>(?,?) ORDER BY created,id LIMIT 1',(task['created'],identifier)).fetchone()
        return {'previous':dict(earlier) if earlier else None,'next':dict(later) if later else None}

    def usage_totals(self):
        """Canonical provider usage supersedes duplicate model/summary UI events."""
        with self.db() as db:
            latest=db.execute("SELECT coalesce(max(seq),0) FROM events WHERE kind IN ('model_usage','model_response','task_summary')").fetchone()[0]
            if getattr(self,'_usage_cache',(None,None))[0]==latest:return self._usage_cache[1]
            rows=db.execute("SELECT task_id,kind,data FROM events WHERE kind IN ('model_usage','model_response','task_summary') ORDER BY seq").fetchall()
        groups={};last_run={}
        for row in rows:
            event=json.loads(row['data']);task=row['task_id']
            if event.get('run_id'):last_run[task]=event['run_id']
            run=event.get('run_id') or last_run.get(task,'legacy')
            category='skill_learning' if event.get('source')=='experience_candidate' or str(run).startswith('learning-') else 'main_task'
            group=(task,run,category)
            value=event.get('value')
            usage=event.get('usage') or (value.get('usage') if isinstance(value,dict) else None)
            if not isinstance(usage,dict):continue
            bucket=groups.setdefault(group,{'canonical':[],'fallback':[]})
            bucket['canonical' if row['kind']=='model_usage' else 'fallback'].append(usage)
        def empty():return {'input_tokens':0,'output_tokens':0,'total_tokens':0,'cached_input_tokens':0,'cache_measured_input_tokens':0,'model_calls':0,'cache_measured_calls':0}
        total=empty();categories={'main_task':empty(),'skill_learning':empty()}
        def number(value):return value if type(value) in {int,float} and value>=0 else 0
        for (_,_,category),bucket in groups.items():
            for usage in bucket['canonical'] or bucket['fallback']:
                incoming=number(usage.get('input_tokens',usage.get('prompt_tokens',0)))
                outgoing=number(usage.get('output_tokens',usage.get('completion_tokens',0)))
                details=usage.get('input_token_details') or usage.get('prompt_tokens_details') or {}
                cache=details.get('cache_read',details.get('cached_tokens',usage.get('prompt_cache_hit_tokens')))
                for target in (total,categories[category]):
                    target['input_tokens']+=incoming;target['output_tokens']+=outgoing
                    target['total_tokens']+=number(usage.get('total_tokens',incoming+outgoing));target['model_calls']+=1
                    if cache is not None:
                        target['cached_input_tokens']+=min(incoming,number(cache));target['cache_measured_input_tokens']+=incoming;target['cache_measured_calls']+=1
        for target in (total,*categories.values()):
            target['cache_hit_rate']=target['cached_input_tokens']/target['cache_measured_input_tokens'] if target['cache_measured_input_tokens'] else None
        total.update(categories)
        self._usage_cache=(latest,total)
        return total

    def clear_history(self):
        """Explicit user reset. Keep preferences and the independent action audit."""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='event_inbox'").fetchone():
                for table in ('reply_outbox','event_waits','task_steps','task_runs','task_routes','event_inbox'):db.execute('DELETE FROM '+table)
            for table in ('tasks','messages','events','milestones','artifacts','tool_requests','submissions'):
                db.execute('DELETE FROM '+table)
            identifier=str(uuid.uuid4())
            db.execute("UPDATE settings SET value=? WHERE key='conversation_id'",(identifier,))
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('legacy_import_disabled','true'))
        # Generation also invalidates a separate index instance lazily. Never
        # rebuild deleted history from the independent action audit.
        knowledge=getattr(self,'_knowledge',None)
        if knowledge:knowledge.clear()
        library=getattr(self,'_library',None)
        if library is None and (self.directory/'agent-library.sqlite3').exists():library=self.library()
        if library:library.clear_task_history()
        from .user_images import clear
        clear(self)
        return identifier

    def knowledge(self):
        with self._knowledge_lock:
            if not hasattr(self,'_knowledge'):
                from .knowledge import Knowledge
                self._knowledge=Knowledge(self)
            return self._knowledge

    def library(self):
        with self._knowledge_lock:
            if not hasattr(self,'_library'):
                from .agent_library import AgentLibrary
                self._library=AgentLibrary(self)
            return self._library

    def history_search(self, query='', limit=10):
        with self.db() as db:
            match='%'+query+'%'
            rows = db.execute('SELECT id,goal,state,created,result FROM tasks WHERE goal LIKE ? OR id LIKE ? OR result LIKE ? ORDER BY created DESC LIMIT ?',
                              (match,match,match,min(limit, 30))).fetchall()
        return [{**dict(r),'result':json.loads(r['result']) if r['result'] else None} for r in rows]

    def import_legacy(self, directory=None):
        if self.setting('legacy_import_disabled',False):return 0
        count = 0
        for path in sorted(Path(directory or ROOT / 'runtime' / 'p2').glob('chat-*/events.jsonl')):
            with self.db() as db:
                if db.execute('SELECT 1 FROM tasks WHERE legacy_session=?', (path.parent.name,)).fetchone():
                    # Repair display timestamps from the original import without
                    # interpreting any legacy event as a new instruction.
                    db.execute("UPDATE messages SET time=(SELECT created FROM tasks WHERE id=messages.task_id) WHERE role='user' AND task_id IN (SELECT id FROM tasks WHERE legacy_session=?)",(path.parent.name,))
                    continue
            try:
                events = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
                request = next(e for e in events if e['kind'] == 'user_message')
            except (OSError, ValueError, StopIteration):
                continue
            task_id = self.create_task(request['text'], path.parent.name)
            for event in events:
                if event['kind'] in {'plan_updated','session_finished','task_summary'}:
                    self.event(task_id, event)
                if event['kind'] == 'task_summary':
                    self.message(task_id, 'assistant', event['value']['text'])
            with self.db() as db:
                db.execute('UPDATE tasks SET created=? WHERE id=?', (request['time'], task_id))
                db.execute("UPDATE messages SET time=? WHERE task_id=? AND role='user'",(request['time'],task_id))
                db.execute("UPDATE tasks SET state='historical' WHERE id=? AND state='queued'", (task_id,))
            count += 1
        return count
