"""Display recorded request settings without reconstructing missing history."""
import json

PHASES={'plan':'规划','act':'执行','verify':'验收'}


def effort(settings):
    if not isinstance(settings,dict):return 'unknown'
    if settings.get('thinking')=='disabled':return 'none'
    value=settings.get('reasoning_effort')
    return value if settings.get('thinking')=='enabled' and value in {'low','high','max'} else 'unknown'


def planned(phase,settings,policy,steps,step_id,trace):
    if trace:
        return trace.get('planned_effort','unknown'),trace.get('source','日志记录'),trace.get('reason') or '日志未记录选择理由。'
    if phase=='plan':return effort(settings),'历史规划设置','日志未单独记录规划强度的选择理由。'
    if not policy:return 'unknown','历史记录缺失','该历史请求没有记录计划强度和选择理由，不能用当前设置补填。'
    if phase=='verify':return policy.get('verification','unknown'),'整体验收设置',policy.get('reason') or '日志未记录选择理由。'
    step=next((s for s in steps if s.get('id')==step_id),{})
    selected=step.get('thinking','inherit')
    if selected!='inherit':return selected,'步骤单独指定',('该步骤指定此强度。整体选择理由：'+policy['reason']) if policy.get('reason') else '日志未单独记录步骤选择理由。'
    return policy.get('execution','unknown'),'继承整体执行设置',policy.get('reason') or '日志未记录选择理由。'


def report(task_id,rows,step_id=None):
    rows=list(rows)
    groups={phase:{'phase':phase,'title':title,'scope':'step' if phase=='act' and step_id else 'task','planned':[], 'actual':[], 'reasons':[], 'requests':[]} for phase,title in PHASES.items()}
    for row in rows:
        row=dict(row)
        def value(key,default):
            return json.loads(row[key]) if isinstance(row.get(key),str) else row.get(key) if row.get(key) is not None else default
        phase=row.get('phase');phase={'prepare':'plan','diagnostic':'act'}.get(phase,phase)
        if phase not in groups:continue
        request_step=row.get('step_id') or row.get('current_step')
        if phase=='act' and step_id and request_step!=step_id:continue
        group=groups[phase];trace=value('trace',{})
        plan,source,reason=planned(phase,value('configured',{}),value('policy',{}),value('steps',[]),request_step,trace)
        choice={'effort':plan,'source':source,'revision':row.get('revision')}
        if choice not in group['planned']:group['planned'].append(choice)
        if reason not in group['reasons']:group['reasons'].append(reason)
        actual=effort(value('settings',{}))
        bucket=next((x for x in group['actual'] if x['effort']==actual),None)
        if bucket:bucket['calls']+=1
        else:group['actual'].append({'effort':actual,'calls':1})
        group['requests'].append({'event_seq':row['seq'],'time':row['time'],'turn':row.get('turn'),'step_id':request_step,
                                  'revision':row.get('revision'),'planned_effort':plan,'actual_effort':actual})
    if step_id and not groups['act']['planned']:
        for row in reversed(rows):
            row=dict(row)
            steps=json.loads(row['steps']) if isinstance(row.get('steps'),str) else row.get('steps') or []
            policy=json.loads(row['policy']) if isinstance(row.get('policy'),str) else row.get('policy') or {}
            if policy and any(s.get('id')==step_id for s in steps):
                plan,source,reason=planned('act',{},policy,steps,step_id,{})
                groups['act']['planned'].append({'effort':plan,'source':source,'revision':row.get('revision')})
                groups['act']['reasons'].append(reason)
                break
    return {'task_id':task_id,'step_id':step_id,'phases':list(groups.values()),
            'note':'实际强度来自每轮请求日志中的发送配置，不表示模型内部实际思考长度。规划与验收是任务级记录，执行按当前里程碑筛选；缺失字段不按当前设置补填。'}
