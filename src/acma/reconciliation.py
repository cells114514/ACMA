"""Read-only inspection and evidence-linked reconciliation; never replay actions."""
import json


def pending(store, task_id=None):
    """未决动作。task_id 给定时只返回该任务的；默认全局，供安全对账使用。"""
    with store.db() as db:
        if task_id is None:
            rows=db.execute("SELECT id,task_id,state,submitted,started,finished,spec,result FROM actions WHERE state IN ('queued','running','unknown') ORDER BY submitted").fetchall()
        else:
            rows=db.execute("SELECT id,task_id,state,submitted,started,finished,spec,result FROM actions WHERE state IN ('queued','running','unknown') AND task_id=? ORDER BY submitted",(task_id,)).fetchall()
    result=[]
    for row in rows:
        item=dict(row);spec=json.loads(item.pop('spec'));value=json.loads(item.pop('result') or '{}')
        item.update(tool=spec.get('tool',spec.get('kind')),kind=spec.get('kind'),arguments=spec.get('arguments',{}),
                    result={k:value[k] for k in ('error','effect','job_id','dispatched','response_file','observed_at') if k in value})
        if spec.get('kind')=='command':
            item['command']={'script':spec.get('script','')[:4000],'script_truncated':len(spec.get('script',''))>4000,'cwd':spec.get('cwd')}
        # Explicit execution-layer no-send evidence; do not infer from timeout.
        error=value.get('error','')
        item['confirmed_not_sent']=bool(value.get('dispatched') is False or
            (isinstance(error,str) and error.startswith('foreground_unavailable:') and 'no mouse input was sent' in error))
        result.append(item)
    return result


def reconcile(store, action_id, outcome, reason, evidence_ids, ledger):
    if outcome not in {'failed','succeeded','cancelled'} or not isinstance(reason,str) or len(reason.strip())<10:
        raise ValueError('对账需明确failed/succeeded/cancelled及至少10字的事实理由；不能猜测或重发')
    row=next((r for r in pending(store) if r['id']==action_id),None)
    if row and row['state']=='queued' and outcome=='cancelled':
        # A queued row is not dispatched. Claim and retirement serialize on
        # SQLite; if the worker wins, never cancel it as if it were unsent.
        from .control import now
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            value={'dispatched':False,'resolution':{'previous_state':'queued','outcome':'cancelled','reason':reason,'time':now()}}
            changed=db.execute("UPDATE actions SET state='cancelled',finished=?,result=? WHERE id=? AND state='queued'",
                               (now(),json.dumps(value,ensure_ascii=False),action_id)).rowcount
            if changed!=1:raise ValueError('原动作已离开队列，请重新读取原回执，不能假定尚未派发')
            db.execute('INSERT INTO events(time,kind,detail) VALUES(?,?,?)',(now(),'resolution',json.dumps({'action_id':action_id,**value})))
        return {'action_id':action_id,'outcome':'cancelled','pending_actions':pending(store),'replayed':False,'attribution':'undispatched_queue_retired'}
    if not row or row['state']!='unknown':raise ValueError('只能对账unknown动作；排队或运行中请等待原回执，不能抹除')
    if outcome=='cancelled':raise ValueError('unknown不能直接取消；仅尚未派发的queued动作可记cancelled')
    if row['confirmed_not_sent']:
        if outcome!='failed':raise ValueError('原回执明确未发送，只能记为failed')
        proof={'source':'original_no_dispatch_receipt','action_id':action_id,'result':row['result']}
    else:
        if not isinstance(evidence_ids,list) or not evidence_ids or any(type(i) is not int for i in evidence_ids):
            raise ValueError('结果不明时须先只读观察，引用本任务实际成功读取的evidence_ids')
        from .task_contract import READ
        selected=[e for e in ledger if e.get('event_id') in evidence_ids]
        if len(selected)!=len(set(evidence_ids)):raise ValueError('证据编号不属于当前任务')
        for entry in selected:
            value=entry.get('result',{})
            if entry.get('call',{}).get('tool') not in READ or value.get('error') or value.get('readback_source')=='cached_observation':
                raise ValueError('对账仅接受成功的新鲜只读观察证据；不能用旧动作或缓存替代')
            if not value.get('action_id'):raise ValueError('缺少实际采集动作编号，不能对账')
            observed=store.get(value['action_id'])
            if observed['state']!='succeeded' or observed['spec']['kind']!='observe' or not row['finished'] or observed['submitted']<=row['finished']:
                raise ValueError('观察必须在未知动作结束之后成功采集')
        proof={'source':'model_judgment_from_readonly_evidence','evidence_ids':evidence_ids,'observations':selected}
    store.resolve(action_id,outcome,json.dumps({'reason':reason,'proof':proof,'replayed':False},ensure_ascii=False))
    return {'action_id':action_id,'outcome':outcome,'pending_actions':pending(store),'replayed':False,'attribution':proof['source']}
