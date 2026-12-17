"""Durable web event inbox, task/run ownership, waits and reply outbox.

Audit events are never implicitly re-enqueued. No guest execution lives here.
"""
import json
import os
import time
import uuid
import hashlib
from pathlib import Path
from .control import now


def uid(prefix):return prefix+'-'+uuid.uuid4().hex


class EventSuperseded(ValueError):pass


def process_alive(pid):
    if not pid:return True
    if pid==os.getpid():return True
    if os.name=='nt':
        import ctypes
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        handle=kernel.OpenProcess(0x1000,False,pid)
        if not handle:return ctypes.get_last_error()==5 # Access denied is not proof of death.
        try:
            code=wintypes.DWORD();return not kernel.GetExitCodeProcess(handle,ctypes.byref(code)) or code.value==259
        finally:kernel.CloseHandle(handle)
    try:os.kill(pid,0);return True
    except ProcessLookupError:return False
    except PermissionError:return True


class EventRuntime:
    def __init__(self,history):
        self.history=history
        self.reflection=None
        self.pending_actions=None
        directory=Path(__file__).parent
        self.build=hashlib.sha256(b''.join((directory/name).read_bytes() for name in (
            'event_runtime.py','qq_signals.py','console_service.py','deep_agent.py','control.py','action_identity.py','p3_state.py'))).hexdigest()
        with history.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS event_inbox(
              id TEXT PRIMARY KEY,generation TEXT NOT NULL,type TEXT NOT NULL,task_id TEXT,
              source TEXT NOT NULL,source_id TEXT NOT NULL,causation_id TEXT,received TEXT NOT NULL,
              priority INTEGER NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL,lease_until REAL,
              owner TEXT,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,expires REAL,
              UNIQUE(generation,source,source_id),FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS task_routes(
              task_id TEXT PRIMARY KEY,generation TEXT NOT NULL,interaction_id TEXT NOT NULL,
              event_id TEXT NOT NULL,channel TEXT NOT NULL,conversation_id TEXT NOT NULL,
              source_message_id TEXT NOT NULL,state TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 0,
              active_run TEXT,FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS task_runs(
              id TEXT PRIMARY KEY,task_id TEXT NOT NULL,event_id TEXT NOT NULL,state TEXT NOT NULL,
              started TEXT NOT NULL,finished TEXT,budget_seconds INTEGER NOT NULL,snapshot TEXT,
              FOREIGN KEY(task_id) REFERENCES tasks(id),FOREIGN KEY(event_id) REFERENCES event_inbox(id));
            CREATE TABLE IF NOT EXISTS task_steps(
              task_id TEXT NOT NULL,step_id TEXT NOT NULL,revision INTEGER NOT NULL,state TEXT NOT NULL,
              definition TEXT NOT NULL,PRIMARY KEY(task_id,step_id),FOREIGN KEY(task_id) REFERENCES tasks(id));
            CREATE TABLE IF NOT EXISTS event_waits(
              id TEXT PRIMARY KEY,task_id TEXT NOT NULL,run_id TEXT NOT NULL,step_id TEXT,
              revision INTEGER NOT NULL,kind TEXT NOT NULL,match_key TEXT NOT NULL,deadline REAL NOT NULL,
              state TEXT NOT NULL,wake_event TEXT,FOREIGN KEY(task_id) REFERENCES tasks(id),
              FOREIGN KEY(run_id) REFERENCES task_runs(id));
            CREATE TABLE IF NOT EXISTS reply_outbox(
              id TEXT PRIMARY KEY,task_id TEXT NOT NULL,run_id TEXT NOT NULL,channel TEXT NOT NULL,
              conversation_id TEXT NOT NULL,source_message_id TEXT NOT NULL,delivery_key TEXT UNIQUE NOT NULL,
              text TEXT NOT NULL,state TEXT NOT NULL,message_id TEXT,created TEXT NOT NULL,
              FOREIGN KEY(task_id) REFERENCES tasks(id),FOREIGN KEY(run_id) REFERENCES task_runs(id));
            CREATE INDEX IF NOT EXISTS inbox_ready ON event_inbox(generation,state,priority,received);
            CREATE INDEX IF NOT EXISTS waits_active ON event_waits(state,deadline);
            CREATE UNIQUE INDEX IF NOT EXISTS runs_event ON task_runs(event_id);
            ''')
            fields={r[1] for r in db.execute('PRAGMA table_info(event_inbox)')}
            for name,kind in [('schema_version','INTEGER NOT NULL DEFAULT 1'),('occurred_at','TEXT'),('interaction_id','TEXT'),('correlation_id','TEXT')]:
                if name not in fields:db.execute('ALTER TABLE event_inbox ADD COLUMN '+name+' '+kind)
        # 事件身份必须只由 (source,source_id) 决定；旧库的 (generation,source,source_id)
        # 会把“代次被错分”变成“同一事件可以重复入队”。
        from .qq_signals import QqSignals, migrate_identity
        self.identity_migration=migrate_identity(history.path)
        self.qq=QqSignals(self)
        from .goal_events import GoalNotices
        self.goals=GoalNotices(self.history)

    def acquire(self,owner):
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT value FROM settings WHERE key='event_dispatcher_lease'").fetchone()
            lease=json.loads(row[0]) if row else None
            if lease and lease['owner']!=owner and lease['expires']>time.time() and process_alive(lease.get('pid')):raise ValueError('另一个事件调度器仍持有租约，不启动第二个执行循环')
            if lease and lease['owner']==owner and lease['expires']>time.time()+90:return
            db.execute("INSERT OR REPLACE INTO settings VALUES('event_dispatcher_lease',?)",(json.dumps({'owner':owner,'pid':os.getpid(),'expires':time.time()+120}),))

    def release(self,owner):
        with self.history.db() as db:
            row=db.execute("SELECT value FROM settings WHERE key='event_dispatcher_lease'").fetchone()
            if row and json.loads(row[0])['owner']==owner:db.execute("DELETE FROM settings WHERE key='event_dispatcher_lease'")

    def receive(self,text,attachments,client_id,signature):
        """Persist goal, source message and actionable event in one transaction."""
        h=self.history;generation=h.conversation_id;source_id=client_id or uid('web')
        with h.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT * FROM submissions WHERE id=?',(source_id,)).fetchone()
            if old:
                if old['text']!=signature or old['supplement']:raise ValueError('同一消息编号的内容发生变化')
                return old['task_id']
            task,event,interaction,message=uid('task'),uid('event'),uid('interaction'),uuid.uuid4().hex
            db.execute('INSERT INTO tasks(id,goal,state,created,finished,result,legacy_session) '
                       'VALUES(?,?,?,?,?,?,?)',(task,text,'queued',now(),None,None,None))
            db.execute('INSERT INTO messages(id,task_id,role,text,time,attachments) VALUES(?,?,?,?,?,?)',
                (message,task,'user',text,now(),json.dumps(attachments)))
            self._insert(db,event,generation,'web.message',task,'web_gui',source_id,{'text':text,'attachments':attachments,'interaction_id':interaction},10)
            db.execute('INSERT INTO task_routes VALUES(?,?,?,?,?,?,?,?,?,?)',(task,generation,interaction,event,'web_gui',generation,message,'queued',0,None))
            db.execute('INSERT INTO submissions VALUES(?,?,?,?)',(source_id,task,signature,0))
            self._notice('goal.created', task, 'queued', 'web', db=db, version=0)
            db.execute('COMMIT')
        return task

    def ensure_task(self,task):
        """Explicit compatibility entry for legacy records; no action replay."""
        with self.history.db() as db:
            if db.execute('SELECT 1 FROM task_routes WHERE task_id=?',(task,)).fetchone():return
            row=db.execute('SELECT goal FROM tasks WHERE id=?',(task,)).fetchone()
            if not row:raise ValueError('Task does not exist')
            event=uid('event');generation=self.history.conversation_id
            interaction=uid('interaction')
            self._insert(db,event,generation,'web.message',task,'legacy',task,{'text':row['goal'],'interaction_id':interaction},10)
            message=db.execute("SELECT id FROM messages WHERE task_id=? AND role='user' ORDER BY rowid LIMIT 1",(task,)).fetchone()
            db.execute('INSERT INTO task_routes VALUES(?,?,?,?,?,?,?,?,?,?)',(task,generation,interaction,event,'web_gui',generation,message[0] if message else '', 'queued',0,None))

    def claim_task(self,task,owner):
        self.ensure_task(task)
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            route=db.execute('SELECT state FROM task_routes WHERE task_id=?',(task,)).fetchone()
            if route and route[0] in {'paused_by_user','cancelled','waiting_continue','waiting_event','needs_review','yielded'}:
                raise ValueError('Task is not schedulable in state %s; refusing replay' % route[0])
            row=db.execute("SELECT * FROM event_inbox WHERE task_id=? AND state='received' AND type IN ('web.message','web.continue','task.wake') ORDER BY priority,received LIMIT 1",(task,)).fetchone()
            if not row:raise ValueError('No unclaimed task event; refusing replay')
            db.execute("UPDATE event_inbox SET state='claimed',owner=?,lease_until=?,attempts=attempts+1 WHERE id=?",(owner,time.time()+30,row['id']))
            fresh=db.execute("SELECT state,owner,lease_until,attempts FROM event_inbox WHERE id=?",(row['id'],)).fetchone()
            return {**dict(row),'state':fresh['state'],'owner':owner,
                    'lease_until':fresh['lease_until'],'attempts':fresh['attempts'],
                    'payload':json.loads(row['payload'])}

    def amend(self, *args, **kwargs):
        # 与采纳侧共用线性化闸门：补充提交要么发生在采纳决定之前（采纳看见新内容并拒绝），
        # 要么在采纳完成之后（正常后续修订）。不持 history 写锁去调 ToolBridge。
        from .write_gate import write_gate
        with write_gate():
            return self._amend_locked(*args, **kwargs)

    def _amend_locked(self,task,text,attachments,client_id,signature,source_message_id=None,causation=None,expected_version=None):
        self.ensure_task(task)
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            if expected_version is not None and route['version']!=expected_version:raise ValueError('补充目标版本已改变，请重新核对')
            if route['state']=='needs_review' and not db.execute('SELECT 1 FROM task_runs WHERE task_id=? AND snapshot IS NOT NULL',(task,)).fetchone():raise ValueError('旧版未决任务没有恢复快照，仅作只读记录；请另行提出核对目标')
            if route['state'] not in {'queued','running','paused_by_user','waiting_continue','waiting_event','needs_review','yielded'}:raise ValueError('该任务不能再补充，请发送新目标')
            source_id=client_id or uid('web')
            old=db.execute('SELECT * FROM submissions WHERE id=?',(source_id,)).fetchone()
            if old:
                if old['task_id']!=task or old['text']!=signature or not old['supplement']:raise ValueError('补充编号与原任务不匹配')
                return task
            event=uid('event');message=uuid.uuid4().hex
            self._insert(db,event,route['generation'],'web.amend',task,'web_gui',source_id,{'text':text,'attachments':attachments,'origin_message_id':source_message_id},3,causation or route['event_id'])
            seq=db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',(task,now(),'user_supplement',json.dumps({'kind':'user_supplement','event_id':event,'text':text,'task_id':task},ensure_ascii=False))).lastrowid
            if source_message_id:
                if not db.execute("SELECT 1 FROM messages WHERE id=? AND role='user'",(source_message_id,)).fetchone():raise ValueError('原消息不存在')
            else:db.execute('INSERT INTO messages(id,task_id,role,text,time,attachments,source_event_seq,link_kind) VALUES(?,?,?,?,?,?,?,?)',
                (message,task,'user',text,now(),json.dumps(attachments),seq,'supplement'))
            db.execute('INSERT INTO submissions VALUES(?,?,?,?)',(source_id,task,signature,1))
        return task

    def route_message(self,source,event,action,target,version):
        with self.history.db() as db:
            origin=self._route(db,source)
            row=db.execute('SELECT task_id,payload FROM event_inbox WHERE id=?',(event,)).fetchone()
            if not row or row['task_id']!=source:raise ValueError('不能转发另一任务的事件')
            if db.execute('SELECT 1 FROM task_steps WHERE task_id=?',(source,)).fetchone():raise ValueError('已建立电脑计划，不能把整个任务改归别处')
            if action=='ignore':return {'action':'ignore','target_task_id':None}
            if not target or target==source:raise ValueError('请选择明确的其他任务目标')
            if type(version) is not int:raise ValueError('路由需提供目标任务的当前版本')
            payload=json.loads(row['payload'])
        if action=='amend_task':
            self.amend(target,payload['text'],payload.get('attachments',[]),'forward:'+event,payload['text'],
                source_message_id=origin['source_message_id'],causation=event,expected_version=version)
        elif action=='resume_task':self.continuation(target,version,'forward:'+event,causation=event)
        else:raise ValueError('Unsupported route action')
        return {'action':action,'target_task_id':target}

    def supplements(self,task):
        with self.history.db() as db:rows=db.execute("SELECT id,payload FROM event_inbox WHERE task_id=? AND generation=? AND type='web.amend' AND state IN ('received','claimed') ORDER BY received,rowid",(task,self.history.conversation_id)).fetchall()
        return [{'id':r['id'],**json.loads(r['payload'])} for r in rows]

    def _notice(self, kind, task, state=None, source=None, db=None, version=None):
        """记录目标变化通知。

        传入 db 时与调用方同一事务：目标状态回滚则通知一起回滚。
        写入失败必须抛给调用方，不能静默吞掉（否则会出现“没有通知但日志正常”）。
        """
        if version is None:
            if db is not None:
                row = db.execute('SELECT version FROM task_routes WHERE task_id=?', (task,)).fetchone()
                version = row[0] if row else 0
            else:
                route = self.route(task) if task else None
                version = (route or {}).get('version', 0)
        return self.goals.emit(kind, task, state, version, source, db=db)

    def _insert(self,db,identifier,generation,kind,task,source,source_id,payload,priority=20,causation=None,expires=None):
        route=db.execute('SELECT interaction_id FROM task_routes WHERE task_id=?',(task,)).fetchone() if task else None
        interaction=payload.get('interaction_id') or (route[0] if route else None)
        inserted=db.execute('INSERT OR IGNORE INTO event_inbox(id,generation,type,task_id,source,source_id,causation_id,received,priority,payload,state,expires,schema_version,occurred_at,interaction_id,correlation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identifier,generation,kind,task,source,source_id,causation,now(),priority,json.dumps(payload,ensure_ascii=False),'received',expires,1,now(),interaction,interaction or task or identifier))
        row=db.execute('SELECT id,type,task_id,payload FROM event_inbox WHERE generation=? AND source=? AND source_id=?',(generation,source,source_id)).fetchone()
        if row['type']!=kind or row['task_id']!=task or json.loads(row['payload'])!=payload:raise ValueError('事件去重键不能改投其他任务或内容')
        if inserted.rowcount:
            db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',(task,now(),'event_received',json.dumps({'kind':'event_received','task_id':task,'event_id':row['id'],'event_type':kind,'source':source,'causation_event_id':causation},ensure_ascii=False)))
        return row['id']

    RESUMABLE_STATES = {'waiting_continue','waiting_event','needs_review','paused_by_user','running','queued','yielded'}

    def emit(self,kind,task,payload,source_id,priority=20,causation=None,expires=None,source='internal'):
        with self.history.db() as db:
            route = self._route(db,task) if task else None
            event = self._insert(db,uid('event'),self.history.conversation_id,kind,task,source,source_id,payload,priority,causation,expires)
            # 生命周期规则在执行之前判定：不可续接的任务不能先被认领再被丢弃。
            if kind not in {'web.message','web.continue','task.wake','qq.signal','web.amend','timer.due'}:
                db.execute("UPDATE event_inbox SET state='ignored',error=? WHERE id=?",
                           ('unsupported_event_type:' + kind, event))
                return event
            if task and kind in {'web.continue','task.wake'} and route['state'] not in self.RESUMABLE_STATES:
                db.execute("UPDATE event_inbox SET state='rejected',error=? WHERE id=?",
                           ('task_not_resumable:' + route['state'], event))
                return event
            return event

    def _route(self,db,task):
        row=db.execute('SELECT * FROM task_routes WHERE task_id=?',(task,)).fetchone()
        if not row or row['generation']!=self.history.conversation_id:raise ValueError('任务不存在或属于已清空的对话')
        return dict(row)

    def route(self,task):
        with self.history.db() as db:
            route=self._route(db,task)
            row=db.execute("SELECT json_extract(result,'$.routing.target_task_id') FROM tasks WHERE id=?",(task,)).fetchone()
            recoverable=bool(db.execute('SELECT 1 FROM task_runs WHERE task_id=? AND snapshot IS NOT NULL',(task,)).fetchone())
            return {**route,'forwarded_to_task_id':row[0] if row else None,'recoverable':recoverable}

    def claim(self,owner,only_tasks=None,*,event_type=None):
        """认领一条可执行事件。

        `only_tasks` 是**认领前**的过滤：名单外的事件保持原状态（不会被认领、
        也不会被改成 deferred），用于验收白名单这类"只看这批目标"的入参。
        """
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE event_inbox SET state='expired' WHERE state='received' AND expires IS NOT NULL AND expires<=?",(time.time(),))
            sql=("SELECT * FROM event_inbox WHERE generation=? AND state='received' AND type NOT IN "
                 "('web.amend','qq.signal') AND (task_id IS NULL OR task_id NOT IN "
                 "(SELECT task_id FROM task_routes WHERE state IN "
                 "('paused_by_user','cancelled','waiting_continue','waiting_event','needs_review','yielded')))")
            params=[self.history.conversation_id]
            if event_type is not None:
                sql += ' AND type=?'
                params.append(event_type)
            if only_tasks is not None:
                tasks=sorted({task for task in only_tasks if task})
                if not tasks:
                    return None
                sql=sql+' AND task_id IN (%s)' % ','.join('?' for _ in tasks)
                params.extend(tasks)
            row=db.execute(sql+' ORDER BY priority,received,rowid LIMIT 1',tuple(params)).fetchone()
            if not row:return None
            db.execute("UPDATE event_inbox SET state='claimed',owner=?,lease_until=?,attempts=attempts+1 WHERE id=?",(owner,time.time()+30,row['id']))
            fresh=db.execute("SELECT state,owner,lease_until,attempts FROM event_inbox WHERE id=?",(row['id'],)).fetchone()
            return {**dict(row),'state':fresh['state'],'owner':owner,
                    'lease_until':fresh['lease_until'],'attempts':fresh['attempts'],
                    'payload':json.loads(row['payload'])}

    def heartbeat(self,event,owner):
        self.acquire(owner)
        with self.history.db() as db:
            return db.execute("UPDATE event_inbox SET lease_until=? WHERE id=? AND owner=? AND state='claimed'",(time.time()+30,event,owner)).rowcount

    def defer(self,event_id,reason='task_busy'):
        """任务已有执行体时，新事件保留在收件箱，而不是被当成 ignored 丢弃。"""
        with self.history.db() as db:
            db.execute("UPDATE event_inbox SET state='deferred',error=? WHERE id=? AND state IN ('received','claimed')",(reason,event_id))

    def suspend_goal(self, task, reason='user_requested'):
        """只挂起这个目标，不改变全局控制器。返回是否真的改变了状态。"""
        with self.history.db() as db:
            changed = db.execute(
                "UPDATE task_routes SET state='paused_by_user',version=version+1 "
                "WHERE task_id=? AND state IN ('queued','running','waiting_event','waiting_continue')",
                (task,)).rowcount
        if changed:
            with self.history.db() as db:
                self._notice('goal.suspended', task, 'paused_by_user', reason, db=db)
            self.emit('goal.suspended', task, {'reason': reason}, 'suspend:' + str(task), priority=5)
        return bool(changed)

    def release_deferred_reason(self, reason):
        """按推迟原因释放：容量不足而排队的事件，在容量恢复后重新可认领。"""
        with self.history.db() as db:
            return db.execute("UPDATE event_inbox SET state='received',error=NULL "
                              "WHERE state='deferred' AND error=?", (reason,)).rowcount

    def release_deferred_idle(self):
        """任务已无运行中的 run 时，把它的 deferred 事件放回可认领。

        收尾与 defer 是两条路径，竞争时可能产生“任务已结束、事件仍 deferred”的孤儿。
        这里按 task_runs 的真实状态回收，而不是靠某一次 finally 的时序。
        """
        with self.history.db() as db:
            return db.execute(
                "UPDATE event_inbox SET state='received',error=NULL WHERE state='deferred' "
                "AND (task_id IS NULL OR task_id NOT IN "
                "(SELECT task_id FROM task_runs WHERE state IN ('running','reporting')))").rowcount

    def release_deferred(self,task):
        """执行体结束后，把该任务被推迟的事件重新变为可认领。"""
        with self.history.db() as db:
            return db.execute("UPDATE event_inbox SET state='received',error=NULL WHERE task_id=? AND state='deferred'",(task,)).rowcount

    def acknowledge(self,event,state='handled',error=None):
        if state not in {'handled','ignored','needs_review','expired'}:raise ValueError('Invalid event disposition')
        with self.history.db() as db:db.execute('UPDATE event_inbox SET state=?,lease_until=NULL,error=? WHERE id=?',(state,error,event))

    def recover(self,control=None):
        """Unstarted deliveries retry. Started inference/tools require explicit continuation."""
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            generation=self.history.conversation_id
            interrupted=db.execute("SELECT * FROM task_runs WHERE state IN ('running','reporting')").fetchall()
            for run in interrupted:
                db.execute("UPDATE task_runs SET state='needs_review',finished=? WHERE id=?",(now(),run['id']))
                db.execute("UPDATE task_routes SET state='needs_review',version=version+1 WHERE task_id=?",(run['task_id'],))
                db.execute("UPDATE tasks SET state='needs_review' WHERE id=?",(run['task_id'],))
                db.execute("UPDATE event_inbox SET state='needs_review',error='Runtime interrupted; reconcile before explicit continuation' WHERE id=?",(run['event_id'],))
            db.execute("UPDATE event_inbox SET state='received',owner=NULL,lease_until=NULL WHERE state='claimed' AND id NOT IN (SELECT event_id FROM task_runs)")
            db.execute("UPDATE event_inbox SET state='expired' WHERE generation!=? AND state IN ('received','claimed')",(generation,))
            # Upgrade only unstarted queued legacy messages; never replay old runs.
            for task in db.execute("SELECT id,goal FROM tasks WHERE state='queued' AND id NOT IN (SELECT task_id FROM task_routes)").fetchall():
                previously_started=bool(db.execute('SELECT 1 FROM tool_requests WHERE task_id=?',(task['id'],)).fetchone())
                if control:
                    with control.db() as actions:previously_started=previously_started or bool(actions.execute('SELECT 1 FROM actions WHERE task_id=?',(task['id'],)).fetchone())
                if previously_started:continue
                event=uid('event');interaction=uid('interaction')
                message=db.execute("SELECT id FROM messages WHERE task_id=? AND role='user' ORDER BY rowid LIMIT 1",(task['id'],)).fetchone()
                self._insert(db,event,generation,'web.message',task['id'],'migration',task['id'],{'text':task['goal'],'interaction_id':interaction},10)
                db.execute('INSERT INTO task_routes VALUES(?,?,?,?,?,?,?,?,?,?)',(task['id'],generation,interaction,event,'web_gui',generation,message[0] if message else '', 'queued',0,None))
            for task in db.execute("SELECT id,goal FROM tasks WHERE state IN ('queued','running','paused','budget_exhausted','interrupted') AND id NOT IN (SELECT task_id FROM task_routes)").fetchall():
                event=uid('event');run=uid('run')
                self._insert(db,event,generation,'legacy.unresolved',task['id'],'migration',task['id'],{'legacy_unresolved':True},10)
                db.execute("UPDATE event_inbox SET state='needs_review' WHERE id=?",(event,))
                message=db.execute("SELECT id FROM messages WHERE task_id=? AND role='user' ORDER BY rowid LIMIT 1",(task['id'],)).fetchone()
                db.execute('INSERT INTO task_routes VALUES(?,?,?,?,?,?,?,?,?,?)',(task['id'],generation,uid('interaction'),event,'web_gui',generation,message[0] if message else '', 'needs_review',1,run))
                db.execute('INSERT INTO task_runs VALUES(?,?,?,?,?,?,?,?)',(run,task['id'],event,'needs_review',now(),now(),0,None))
                db.execute("UPDATE tasks SET state='needs_review' WHERE id=?",(task['id'],))
            notices=[dict(r) for r in db.execute("SELECT r.id,r.task_id FROM task_runs r JOIN task_routes t ON t.active_run=r.id WHERE r.state='needs_review' AND t.generation=?",(generation,))]
        if control:
            from .action_identity import retire
            for run in interrupted:retire(control,run['task_id'],run['id'])
        for run in notices:
            self.publish(run['task_id'],run['id'],'服务已重启或旧版任务状态无法直接恢复。已保留任务和原动作记录，不会重发操作；请先核对当前状态。有有效快照的任务可选择继续，没有快照的旧任务需另行提出只读核对目标。',run['id']+':recovery')
        # 崩溃时 finally 不会执行：deferred 事件不能被永久搁置。
        # 仍需人工审核的任务保留 deferred 并标注原因；其余一律恢复为可认领。
        with self.history.db() as db:
            # 只恢复“目标当前可执行”的 deferred（route=queued）；
            # 其余保持 deferred —— 重启不能复活已完成/已暂停目标的历史消息。
            db.execute("UPDATE event_inbox SET state='received',error=NULL WHERE state='deferred' "
                       "AND error IN ('capacity','model_loop_busy','model_loop_stale','controller_paused') "
                       "AND task_id IN (SELECT task_id FROM task_routes WHERE state='queued')")
            db.execute("UPDATE event_inbox SET error='deferred_awaiting_review' WHERE state='deferred'")
            # 进程级崩溃：仍标记 running 的 Context 不能被当成“还在跑”。
            # 旧库可能还没有这张表（Context 只在 Console 启动时创建），不能因此让恢复失败。
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_contexts'").fetchone():
                db.execute("UPDATE task_contexts SET status='interrupted',reason='process_restart',updated=? "
                           "WHERE status='running' AND finished IS NULL",(now(),))
        return len(interrupted)

    def begin(self,task,event,budget,resume_run=None,owner=None):
        run=resume_run or uid('run')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            row=db.execute('SELECT task_id,state,owner FROM event_inbox WHERE id=?',(event,)).fetchone()
            if not row or row['task_id']!=task:raise ValueError('事件与任务身份不匹配')
            if row['state']!='claimed' or route['state']!='queued' or (owner is not None and row['owner']!=owner):raise EventSuperseded('事件已被其他执行者、暂停、取消或到期处理取代')
            if db.execute('SELECT 1 FROM task_runs WHERE event_id=?',(event,)).fetchone():raise EventSuperseded('同一事件不能重复建立执行轮次')
            if route['state']=='cancelled':raise ValueError('任务已取消')
            if resume_run:
                prior=db.execute('SELECT state FROM task_runs WHERE id=? AND task_id=?',(run,task)).fetchone()
                if not prior or prior[0]!='waiting_event':raise ValueError('只能唤醒同一等待run')
                db.execute("UPDATE task_runs SET state='running',event_id=?,finished=NULL WHERE id=?",(event,run))
            else:
                db.execute('INSERT INTO task_runs VALUES(?,?,?,?,?,?,?,?)',(run,task,event,'running',now(),None,budget,None))
                # 新 run 不继承旧 run 的等待：旧等待一律作废，避免旧事件唤醒新轮次。
                db.execute("UPDATE event_waits SET state='cancelled' WHERE task_id=? AND run_id!=? AND state='waiting'",(task,run))
            db.execute("UPDATE task_routes SET state='running',active_run=? WHERE task_id=?",(run,task))
        return run

    def finish(self,task,run,state,snapshot=None):
        target='waiting_continue' if state=='budget_exhausted' else state
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            if route['active_run']!=run:raise ValueError('旧run不得完成另一轮任务')
            db.execute('UPDATE task_runs SET state=?,finished=?,snapshot=? WHERE id=? AND task_id=?',(target,now(),json.dumps(snapshot) if snapshot else None,run,task))
            db.execute('UPDATE task_routes SET state=?,version=version+1 WHERE task_id=?',(target,task))
            if state!='waiting_event':db.execute("UPDATE event_waits SET state='cancelled' WHERE task_id=? AND state='waiting'",(task,))
        return target

    def reporting(self,task,run):
        with self.history.db() as db:
            route=self._route(db,task)
            if route['active_run']!=run:raise ValueError('Reporting run mismatch')
            if route['state'] not in {'running','paused_by_user'}:raise EventSuperseded('失效run不能覆盖新的任务状态')
            db.execute("UPDATE task_runs SET state='reporting' WHERE id=?",(run,))
            db.execute("UPDATE task_routes SET state='reporting' WHERE task_id=?",(task,))

    def continuation(self,task,version,request_id,causation=None):
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            from .adoption import unverified_goals
            _gen=db.execute("SELECT value FROM settings WHERE key='conversation_id'").fetchone()
            _blocked=unverified_goals(db,str(_gen[0]) if _gen else None)
            if '__unknown__' in _blocked or task in _blocked:
                raise ValueError('该任务存在未确认的采纳计划，需先核对，不会续接半计划')
            previous=db.execute("SELECT id,payload FROM event_inbox WHERE generation=? AND source='web_gui' AND source_id=?",(route['generation'],'continue:'+request_id)).fetchone()
            if previous:
                prior_payload=json.loads(previous['payload'])
                if prior_payload['task_id']!=task or prior_payload['version']!=version:raise ValueError('续接编号属于另一任务或轮次')
                return previous['id']
            if type(version) is not int or version!=route['version']:raise ValueError('续接版本已过期，请刷新对应任务')
            if route['state'] not in {'waiting_continue','needs_review','waiting_event'}:raise ValueError('该任务不在可续接状态')
            if not db.execute('SELECT 1 FROM task_runs WHERE task_id=? AND snapshot IS NOT NULL',(task,)).fetchone():raise ValueError('旧任务没有可恢复快照；请先提出只读核对目标，不会重放原任务')
            event=self._insert(db,uid('event'),route['generation'],'web.continue',task,'web_gui','continue:'+request_id,
                {'task_id':task,'version':version},5,causation or route['event_id'])
            db.execute("UPDATE task_routes SET state='queued',version=version+1 WHERE task_id=?",(task,))
            db.execute("UPDATE task_runs SET state='continued' WHERE id=? AND state='waiting_event'",(route['active_run'],))
            db.execute("UPDATE tasks SET state='queued' WHERE id=?",(task,))
            db.execute("UPDATE event_waits SET state='cancelled',wake_event=? WHERE task_id=? AND state='waiting'",(event,task))
            return event

    def latest_snapshot(self,task):
        with self.history.db() as db:row=db.execute('SELECT snapshot FROM task_runs WHERE task_id=? AND snapshot IS NOT NULL ORDER BY rowid DESC LIMIT 1',(task,)).fetchone()
        return json.loads(row[0]) if row else None

    def run_state(self,run):
        """某个 run 的账本状态（只读）。用于判断它能否被"续接"而不是新建。"""
        if not run:
            return None
        with self.history.db() as db:
            row=db.execute('SELECT state FROM task_runs WHERE id=?',(run,)).fetchone()
        return row[0] if row else None

    def save_snapshot(self,task,run,snapshot):
        with self.history.db() as db:
            route=self._route(db,task)
            if route['active_run']!=run:raise ValueError('不能覆盖另一run的恢复状态')
            if route['state'] not in {'running','paused_by_user'}:raise EventSuperseded('失效run不能覆盖恢复快照')
            db.execute('UPDATE task_runs SET snapshot=? WHERE id=? AND task_id=?',(json.dumps(snapshot),run,task))

    def sync_plan(self,task,run,plan):
        if plan.get('task_id')!=task:raise ValueError('计划task_id与当前任务不匹配')
        with self.history.db() as db:
            route=self._route(db,task)
            if route['active_run']!=run:raise ValueError('计划来自失效run')
            for step in plan.get('steps',[])+plan.get('historical_steps',[]):
                definition={k:step[k] for k in ('title','entry_condition','completion_condition','depends_on')}
                old=db.execute('SELECT definition FROM task_steps WHERE task_id=? AND step_id=?',(task,step['id'])).fetchone()
                if old and json.loads(old[0])!=definition:raise ValueError('步骤定义变化必须使用新step_id')
                db.execute('INSERT INTO task_steps VALUES(?,?,?,?,?) ON CONFLICT(task_id,step_id) DO UPDATE SET revision=excluded.revision,state=excluded.state',
                    (task,step['id'],plan['revision'],step['status'],json.dumps(definition,sort_keys=True)))

    def publish(self,task,run,text,key,link_kind='summary',screenshots=None,source_event_seq=None,step_id=None):
        """Outbox and web message commit atomically; rereads never resend."""
        pictures=self.history.screenshot_refs(screenshots) if screenshots else []
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._deliver(db,task,run,text,key,link_kind,pictures,source_event_seq,step_id)

    def _deliver(self,db,task,run,text,key,link_kind='summary',pictures=None,source_event_seq=None,step_id=None):
        route=self._route(db,task)
        if link_kind in {'model_response','screenshot_reply'} and (route['active_run']!=run or route['state'] not in {'running','paused_by_user'}):raise EventSuperseded('迟到回复不进入已变更任务')
        prior=db.execute('SELECT message_id,task_id,run_id,text FROM reply_outbox WHERE delivery_key=?',(key,)).fetchone()
        if prior:
            if prior['task_id']!=task or prior['run_id']!=run:raise ValueError('消息去重键属于另一任务或run')
            if prior['text']!=text:raise ValueError('同一消息去重键的内容发生变化')
            return prior[0]
        if not db.execute('SELECT 1 FROM task_runs WHERE id=? AND task_id=?',(run,task)).fetchone():raise ValueError('Reply run belongs to another task')
        if step_id and not db.execute('SELECT 1 FROM task_steps WHERE task_id=? AND step_id=?',(task,step_id)).fetchone():raise ValueError('Reply step belongs to another task')
        if source_event_seq is not None and not db.execute('SELECT 1 FROM events WHERE task_id=? AND seq=?',(task,source_event_seq)).fetchone():raise ValueError('Reply event belongs to another task')
        message=uuid.uuid4().hex;reply=uid('reply')
        db.execute('INSERT INTO reply_outbox VALUES(?,?,?,?,?,?,?,?,?,?,?)',(reply,task,run,route['channel'],route['conversation_id'],route['source_message_id'],key,text,'delivered',message,now()))
        db.execute('INSERT INTO messages(id,task_id,role,text,time,link_kind,screenshots,source_event_seq,step_id) VALUES(?,?,?,?,?,?,?,?,?)',
            (message,task,'assistant',text,now(),link_kind,json.dumps(pictures or []),source_event_seq,step_id))
        return message

    def complete(self,task,run,event,result,snapshot,summary):
        """Commit result, continuation state, reply and ACK together."""
        from .conversation import TERMINAL
        target='waiting_continue' if result['state']=='budget_exhausted' else result['state']
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            if route['active_run']!=run or snapshot['task_id']!=task:raise ValueError('Completion ownership mismatch')
            original=db.execute('SELECT event_id FROM task_runs WHERE id=? AND task_id=?',(run,task)).fetchone()
            if not original or original['event_id']!=event:raise ValueError('Completion event is not the origin of this run')
            source=db.execute('SELECT task_id,state FROM event_inbox WHERE id=?',(event,)).fetchone()
            if not source or source['task_id']!=task:raise ValueError('Completion event mismatch')
            if source['state']=='handled':return route['state']
            if source['state']!='claimed':raise EventSuperseded('Completion event no longer active')
            db.execute('UPDATE task_runs SET state=?,finished=?,snapshot=? WHERE id=? AND task_id=?',(target,now(),json.dumps(snapshot),run,task))
            db.execute('UPDATE task_routes SET state=?,version=version+1 WHERE task_id=?',(target,task))
            if result['state']!='waiting_event':db.execute("UPDATE event_waits SET state='cancelled' WHERE task_id=? AND state='waiting'",(task,))
            body={**result,'summary':summary}
            db.execute('UPDATE tasks SET state=?,finished=?,result=? WHERE id=?',(result['state'],now() if result['state'] in TERMINAL else None,json.dumps(body,ensure_ascii=False),task))
            terminal=db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',(task,now(),'session_finished',json.dumps({'kind':'session_finished','task_id':task,'run_id':run,'trigger_event_id':event,'result':body},ensure_ascii=False)))
            if self.reflection is not None and self.reflection.settings.enabled:
                pending=None
                if callable(self.pending_actions):
                    try:pending=self.pending_actions(task)
                    except Exception:pending=None
                if pending is None:
                    self.reflection.skip_terminal(db,task,result['state'],'pending_actions_unknown')
                else:
                    self.reflection.freeze_terminal(db,task,run,terminal.lastrowid,result['state'],
                                                    pending_actions=int(pending))
            already=db.execute('SELECT 1 FROM reply_outbox WHERE task_id=? AND run_id=? AND text=?',(task,run,summary)).fetchone()
            if result.get('already_delivered_message_id'):
                already=already or db.execute("SELECT 1 FROM messages WHERE id=? AND task_id=? AND role='assistant' AND text=?",(result['already_delivered_message_id'],task,summary)).fetchone()
            if summary and (result['state'] not in {'answered','ignored'} or not already):self._deliver(db,task,run,summary,run+':'+event+':final')
            db.execute("UPDATE event_inbox SET state='handled',lease_until=NULL WHERE id=?",(event,))
            self._notice('goal.state', task, target, 'run:' + str(run), db=db)
        return target

    def wait(self,task,run,step,revision,kind,key,deadline):
        if kind not in {'operation.receipt','user.continue','timer.due'}:raise ValueError('Unsupported wait condition')
        with self.history.db() as db:
            route=self._route(db,task)
            if route['active_run']!=run:raise ValueError('等待来自失效run')
            if step and not db.execute('SELECT 1 FROM task_steps WHERE task_id=? AND step_id=? AND revision=?',(task,step,revision)).fetchone():raise ValueError('等待步骤不属于当前任务计划')
            identifier=uid('wait');db.execute('INSERT INTO event_waits VALUES(?,?,?,?,?,?,?,?,?,?)',(identifier,task,run,step,revision,kind,key,deadline,'waiting',None))
            return identifier

    def wake(self,task,kind,key,event):
        with self.history.db() as db:
            row=db.execute('SELECT task_id FROM event_inbox WHERE id=?',(event,)).fetchone()
            if not row or row[0]!=task:raise ValueError('唤醒事件属于另一任务')
            route=self._route(db,task)
            if route['state']!='waiting_event':return []
            rows=db.execute("SELECT id FROM event_waits WHERE task_id=? AND run_id=? AND kind=? AND match_key=? AND state='waiting'",(task,route['active_run'],kind,key)).fetchall()
            for row in rows:db.execute("UPDATE event_waits SET state='matched',wake_event=? WHERE id=?",(event,row[0]))
            if rows:
                self._insert(db,uid('event'),route['generation'],'task.wake',task,'internal','wake:'+rows[0][0],
                    {'wait_id':rows[0][0],'run_id':route['active_run'],'kind':kind,'key':key,'timed_out':False},5,event)
                db.execute("UPDATE task_routes SET state='queued' WHERE task_id=?",(task,))
                db.execute("UPDATE tasks SET state='queued' WHERE id=?",(task,))
            return [row[0] for row in rows]

    def tick(self,control,vm_tools):
        """Read only subscribed receipts/deadlines. Never invokes a model or input."""
        with self.history.db() as db:
            suspended=[dict(r) for r in db.execute("SELECT r.id,r.task_id,r.snapshot FROM task_runs r JOIN task_routes t ON t.active_run=r.id WHERE r.state='waiting_event' AND t.generation=? AND t.state IN ('waiting_event','queued','paused_by_user')",(self.history.conversation_id,))]
        for run in suspended:
            snapshot=json.loads(run['snapshot'] or '{}')
            if snapshot.get('expires_at',float('inf'))<=time.time():self.expire_suspended(run,control,snapshot)
        with self.history.db() as db:
            db.execute("UPDATE event_waits SET state='cancelled' WHERE state='waiting' AND (run_id IS NULL OR run_id NOT IN (SELECT active_run FROM task_routes WHERE active_run IS NOT NULL))")
            waits=[dict(r) for r in db.execute("SELECT w.* FROM event_waits w JOIN task_routes t ON t.task_id=w.task_id WHERE w.state='waiting' AND t.state='waiting_event' AND t.generation=? AND w.run_id=t.active_run",(self.history.conversation_id,))]
        for wait in waits:
            matched=False;timed_out=time.time()>=wait['deadline'];receipt=None
            if not timed_out and wait['kind']=='operation.receipt':
                try:
                    receipt=control.get(wait['match_key'])
                    matched=receipt['task_id']==wait['task_id'] and receipt['state'] not in {'queued','running'}
                except KeyError:
                    try:
                        receipt=vm_tools.status(wait['match_key'])
                        matched=(receipt.get('identity') or {}).get('task_id')==wait['task_id'] and receipt['state'] not in {'running'}
                    except (ValueError,OSError):pass
            if not matched and not timed_out:continue
            with self.history.db() as db:
                db.execute('BEGIN IMMEDIATE');route=self._route(db,wait['task_id'])
                if route['state']!='waiting_event':continue
                row=db.execute('SELECT state FROM event_waits WHERE id=?',(wait['id'],)).fetchone()
                if row[0]!='waiting':continue
                event=self._insert(db,uid('event'),route['generation'],'task.wake',wait['task_id'],'internal','wake:'+wait['id'],
                    {'wait_id':wait['id'],'run_id':wait['run_id'],'kind':wait['kind'],'key':wait['match_key'],'timed_out':timed_out},5,route['event_id'])
                db.execute("UPDATE event_waits SET state='matched',wake_event=? WHERE id=?",(event,wait['id']))
                db.execute("UPDATE task_routes SET state='queued' WHERE task_id=?",(wait['task_id'],))
                db.execute("UPDATE tasks SET state='queued' WHERE id=?",(wait['task_id'],))

    def expire_suspended(self,run,control,snapshot):
        task=run['task_id'];steps=snapshot.get('plan',{}).get('steps',[])
        done=[s['title'] for s in steps if s['status']=='completed']
        remaining=[s['title'] for s in steps if s['status'] not in {'completed','replaced','cancelled'}]
        with control.db() as db:pending=db.execute("SELECT count(*) FROM actions WHERE task_id=? AND state IN ('queued','running','unknown')",(task,)).fetchone()[0]
        text=f"本轮{snapshot['budget_seconds']}秒倒计时已结束，已停止新派发。\n已确认完成："+('、'.join(done) or '暂无')+'。\n尚未完成：'+('、'.join(remaining) or '尚需核对整体目标')+'。'
        if pending:text+='\n仍有原操作待核对，不能把未知结果计为成功，也不会重复发送。'
        text+='\n\n是否继续这个任务？请使用本任务的继续按钮；未确认前不会继续操作。'
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            current=db.execute('SELECT state FROM task_runs WHERE id=?',(run['id'],)).fetchone()
            if route['active_run']!=run['id'] or route['state'] not in {'waiting_event','queued','paused_by_user'} or not current or current[0]!='waiting_event':return
            db.execute("UPDATE task_runs SET state='waiting_continue',finished=? WHERE id=?",(now(),run['id']))
            db.execute("UPDATE task_routes SET state='waiting_continue',version=version+1 WHERE task_id=?",(task,))
            db.execute("UPDATE event_waits SET state='expired' WHERE task_id=? AND state='waiting'",(task,))
            db.execute("UPDATE event_inbox SET state='expired' WHERE task_id=? AND type='task.wake' AND state IN ('received','claimed')",(task,))
            event=self._insert(db,uid('event'),route['generation'],'budget.expired',task,'internal','budget:'+run['id'],{'run_id':run['id']},0,route['event_id'])
            db.execute("UPDATE event_inbox SET state='handled' WHERE id=?",(event,))
            result={'state':'budget_exhausted','verified':False,'summary':text,'source':'suspended_deadline','pending_actions':pending}
            db.execute('UPDATE tasks SET state=?,finished=?,result=? WHERE id=?',('budget_exhausted',now(),json.dumps(result,ensure_ascii=False),task))
            db.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',(task,now(),'session_finished',json.dumps({'kind':'session_finished','task_id':task,'run_id':run['id'],'result':result},ensure_ascii=False)))
            self._deliver(db,task,run['id'],text,run['id']+':budget-expired')

    def control_event(self,command,task=None):
        event=self.emit('web.'+command,task,{},uid('control'),priority=0,source='web_gui')
        with self.history.db() as db:
            if command=='stop':
                ids=[r[0] for r in db.execute("SELECT task_id FROM task_routes WHERE generation=? AND state IN ('queued','waiting_continue','waiting_event','needs_review')",(self.history.conversation_id,))]
                for identifier in ids:
                    db.execute("UPDATE task_routes SET state='cancelled',version=version+1 WHERE task_id=?",(identifier,))
                    db.execute("UPDATE tasks SET state='cancelled' WHERE id=?",(identifier,))
                    db.execute("UPDATE event_inbox SET state='ignored' WHERE task_id=? AND state='received'",(identifier,))
                    db.execute("UPDATE event_waits SET state='cancelled' WHERE task_id=? AND state='waiting'",(identifier,))
            elif task:db.execute('UPDATE task_routes SET state=?,version=version+1 WHERE task_id=?',('paused_by_user' if command=='pause' else 'running',task))
            elif command=='pause':db.execute("UPDATE task_routes SET state='paused_by_user',"
                "version=version+1 WHERE state IN ('waiting_event','queued') AND generation=?",
                (self.history.conversation_id,))
        self.acknowledge(event)
        return event

    def resume_wait(self,task):
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            if route['state']!='paused_by_user':raise ValueError('此任务不是暂停的等待任务')
            if route['active_run'] is None:
                db.execute("UPDATE task_routes SET state='queued' WHERE task_id=?",(task,))
                return route['event_id']
            run=db.execute('SELECT state FROM task_runs WHERE id=?',(route['active_run'],)).fetchone()
            if not run or run[0]!='waiting_event':raise ValueError('不能直接恢复旧运行节点，请明确续接后核对')
            event=self._insert(db,uid('event'),route['generation'],'task.wake',task,'internal','resume:'+uid('control'),
                {'run_id':route['active_run'],'user_resume':True},5,route['event_id'])
            db.execute("UPDATE task_routes SET state='queued' WHERE task_id=?",(task,))
            db.execute("UPDATE event_waits SET state='cancelled',wake_event=? WHERE task_id=? AND state='waiting'",(event,task))
            return event

    def status(self):
        with self.history.db() as db:
            routes=[{**dict(r),'recoverable':bool(r['recoverable'])} for r in db.execute("SELECT r.task_id,r.state,r.version,r.active_run,r.event_id,t.goal,json_extract(t.result,'$.routing.target_task_id') AS forwarded_to_task_id,EXISTS(SELECT 1 FROM task_runs s WHERE s.task_id=r.task_id AND s.snapshot IS NOT NULL) AS recoverable FROM task_routes r JOIN tasks t ON r.task_id=t.id WHERE r.generation=? ORDER BY r.rowid DESC LIMIT 100",(self.history.conversation_id,))]
            waiting=[dict(r) for r in db.execute("SELECT w.id,w.task_id,w.run_id,w.step_id,w.kind,w.deadline,json_extract(r.snapshot,'$.waiting.reason') AS reason FROM event_waits w JOIN task_runs r ON w.run_id=r.id WHERE w.state='waiting'")]
            queued=db.execute("SELECT count(*) FROM event_inbox WHERE generation=? AND state IN ('received','claimed')",(self.history.conversation_id,)).fetchone()[0]
        return {'routes':routes,'waits':waiting,'pending_events':queued,'engine':'event-driven-v1','build':self.build}

    def clear(self):
        with self.history.db() as db:
            for table in ('reply_outbox','event_waits','task_steps','task_runs','task_routes','event_inbox','qq_received','qq_pending'):db.execute('DELETE FROM '+table)

    def block_unverified_resume(self, event):
        """续接/唤醒事件的未确认采纳闸门。

        返回 True = **调用方必须停止启动**。True 同时覆盖"必须阻断"（任务有未确认计划，
        已把该事件收尾成 needs_review）与"该事件不应启动"（记录缺失、旧代、他人领取、
        已处理/终态、路由不可续接）两种情形；只有"当前代、exact claimed 且 owner 匹配、
        类型/任务一致、路由可续接、且 task_blocked=False"才返回 False（允许继续）。
        失效态不写库；命中阻断时保留原 route.active_run 与所有 task_runs（含 snapshot）。
        """
        task = (event or {}).get('task_id')
        owner = (event or {}).get('owner')
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE')
            gen_row = db.execute("SELECT value FROM settings WHERE key='conversation_id'"
                                 ).fetchone()
            current = str(gen_row[0]) if gen_row else None
            row = db.execute('SELECT id,task_id,generation,type,state,owner,attempts,lease_until '
                             'FROM event_inbox WHERE id=?', ((event or {}).get('id'),)).fetchone()
            if row is None or current is None:
                db.execute('ROLLBACK')
                return True
            if (row['generation'] != current or row['task_id'] != task
                    or row['type'] not in {'web.continue', 'task.wake'}
                    or row['state'] != 'claimed' or row['owner'] != owner):
                db.execute('ROLLBACK')
                return True
            # 必须对应**本次真实领取**：attempts 一致且租约未过期（heartbeat 可续期，
            # 因此只比较"当前仍在有效期内"，不要求等于传入对象的旧时间戳）
            _exp = row['lease_until']
            if _exp is None or float(_exp) <= time.time():
                db.execute('ROLLBACK')
                return True
            stamped = (event or {}).get('attempts')
            if type(stamped) is not int or stamped != int(row['attempts']):
                # 缺戳/坏格式一律不可通过（生产两条 claim 都返回写后 attempts）
                db.execute('ROLLBACK')
                return True
            if (event or {}).get('type') != row['type']:
                db.execute('ROLLBACK')
                return True
            route = db.execute('SELECT state,generation FROM task_routes WHERE task_id=?',
                               (task,)).fetchone()
            if (route is None or route['generation'] != current
                    or route['state'] not in {'queued', 'waiting_event', 'waiting_continue'}):
                db.execute('ROLLBACK')
                return True
            from .adoption import task_blocked
            blocked, why = task_blocked(db, task)
            if not blocked:
                db.execute('ROLLBACK')
                return False
            changed = db.execute(
                "UPDATE event_inbox SET state='needs_review', lease_until=NULL, error=? "
                "WHERE id=? AND generation=? AND task_id=? AND owner=? AND state='claimed' "
                "AND attempts=?",
                ('adoption_unverified:' + str(why)[:120], row['id'], current, task,
                 owner, row['attempts'])).rowcount
            if not changed:
                db.execute('ROLLBACK')
                return True
            route_changed = db.execute(
                "UPDATE task_routes SET state='needs_review', version=version+1 "
                "WHERE task_id=? AND generation=? "
                "AND state IN ('queued','waiting_event','waiting_continue')",
                (task, current)).rowcount
            if route_changed:
                db.execute("UPDATE tasks SET state='needs_review' WHERE id=? "
                           "AND state NOT IN ('finished','cancelled')", (task,))
                self._notice('goal.state', task, 'needs_review', 'adoption_unverified', db=db)
            db.execute('COMMIT')
        return True

    def fail(self,event,error):
        task=event['task_id']
        with self.history.db() as db:
            db.execute('BEGIN IMMEDIATE');route=self._route(db,task)
            row=db.execute('SELECT id FROM task_runs WHERE event_id=?',(event['id'],)).fetchone()
            run=row[0] if row else uid('run')
            if row:db.execute("UPDATE task_runs SET state='needs_review',finished=? WHERE id=?",(now(),run))
            else:db.execute('INSERT INTO task_runs VALUES(?,?,?,?,?,?,?,?)',(run,task,event['id'],'needs_review',now(),now(),0,None))
            db.execute("UPDATE task_routes SET state='needs_review',active_run=?,version=version+1 WHERE task_id=?",(run,task))
            self._notice('goal.state', task, 'needs_review', 'error', db=db)
        self.acknowledge(event['id'],'needs_review',error)
        self.history.task_state(task,'needs_review',{'state':'needs_review','error':error})
        self.publish(task,run,'本任务处理异常，已停止新派发。原因：'+error[:500]+'。原操作可能已经执行，需核对，未自动重发。',event['id']+':scheduler-error')
