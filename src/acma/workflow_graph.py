"""Read-only task/dataflow projection. This is not an ARE robustness score."""
import json

READ={'list_apps','list_windows','get_window_state','get_desktop_state','find_elements','health_report','get_screen_size','get_cursor_position','screenshot_view','history_search','vm_status','vm_list_checkpoints','vm_operation_status','inspect_pending_actions','command_status'}
META={'describe_tool','create_plan','update_plan_step','request_planning','finish','ask_human','report_skill_issue'}
NAMES={'list_apps':'枚举运行应用','list_windows':'读取窗口列表','get_window_state':'观察窗口','get_desktop_state':'观察桌面','find_elements':'查找元素','launch_app':'启动应用','bring_to_front':'切换窗口','click':'单击','double_click':'双击','right_click':'右键','scroll':'滚动','press_key':'按键','hotkey':'快捷键','type_text':'输入文字','replace_field':'替换正文','desktop_mouse':'桌面鼠标','run_command':'客户机命令','execute_batch':'批量操作','reconcile_action':'核对未决动作'}
HISTORY={'history_search','history_recall','history_read'}
READ|=HISTORY
READ|={'read_skill','search_skills'}
READ.add('shell_status')
NAMES.update(shell_start='启动后台Shell',shell_status='查询后台Shell',shell_stop='停止后台Shell')
NAMES['read_skill']='读取应用技能正文'
NAMES.update(search_skills='检索相关技能',report_skill_issue='记录技能问题')
NAMES.update(wait_for_event='登记事件等待',route_event='事件路由',reply_with_screenshots='附图回复')
NAMES.update(history_recall='历史文本检索与重排',history_read='回查历史原文',history_search='查找历史任务')


def short(value,limit=180):
    return str(value or '')[:limit]


def status(result):
    verification=(result.get('verification') or {}).get('status')
    if result.get('refusal') or result.get('effect')=='refused' or verification=='refused' or (result.get('error') and result.get('dispatched') is False):return 'refused'
    if result.get('error') or result.get('effect')=='unknown' or result.get('state')=='unknown':return 'unknown'
    if result.get('state')=='waiting_event':return 'waiting_event'
    if result.get('state') in {'failed','timed_out','stopped','cancelled'}:return result['state']
    if result.get('effect') in {'unknown','unverifiable'} or verification in {'unknown','waiting'}:return 'unverified'
    return 'observed' if result.get('effect')!='confirmed' and verification!='confirmed' else 'confirmed'


def operation_key(tool,args):
    """Conservative identity, scoped to a step/revision by the caller.

    Keep known targets/payloads; drop delivery mode and snapshot freshness.
    Never infer that different tools or known targets share a semantic goal.
    """
    target={k:v for k,v in args.items() if k not in {
        'session','delivery_mode','timeout_ms','activation_id','snapshot_id',
        'element_token','expected_current','step_id','reason','purpose'}}
    if args.get('element_token') and not any(k in target for k in ('label','element','selector','element_index','x','y')):
        # An opaque token alone is not enough to equate two different controls.
        target['element_token']=args['element_token']
    return json.dumps([tool,target],ensure_ascii=False,sort_keys=True,default=str)


def build(task,records,artifacts,limit=180):
    nodes=[];edges=[];ids=set();tails={};proofs={};attached=set();decisions={};plans={};chains={};warnings=[];attempts={};decision_tails={}
    steps=sorted(task.get('milestones',[]),key=lambda s:s.get('route_order',0))
    by_step={s['id']:s for s in steps}
    canonical=[r for r in records if r['kind']=='native_tool_result' and r.get('tool') not in META]
    legacy=not any(r['kind']=='native_tool_result' for r in records)
    if legacy:canonical=[r for r in records if r['kind']=='agent_feedback' and r.get('tool') not in META]
    omitted=max(0,len(canonical)-limit) if limit is not None else 0
    if limit is not None:canonical=canonical[-limit:]
    selected={r['seq'] for r in canonical}
    event_times={r['seq']:r.get('time') for r in records}
    def node(identifier,kind,title,**data):
        if identifier in ids:return identifier
        if event_times.get(data.get('event_seq')):data['event_time']=event_times[data['event_seq']]
        ids.add(identifier);nodes.append({'id':identifier,'kind':kind,'title':short(title,100),'status':'observed','revision':1,'step_id':None,'summary':'','artifact_ids':[],**data,'task_id':task['id']})
        return identifier
    def edge(source,target,kind,label,**data):
        if not source or not target or source==target:return
        identifier=source+'>'+target+':'+kind
        if not any(e['id']==identifier for e in edges):edges.append({'id':identifier,'source':source,'target':target,'kind':kind,'label':label,**data})
    node('goal','goal','用户目标',summary=short(task.get('goal'),400),source='用户请求',status='recorded')
    for step in steps:
        identifier=node('step:'+step['id'],'milestone',step['title'],step_id=step['id'],status=step['status'],revision=step.get('created_revision',step.get('revision',1)),
            summary=short(step.get('completion_condition')),source='模型计划',thinking=step.get('thinking','inherit'),order=step.get('route_order',0))
        tails[step['id']]=identifier;chains[step['id']]=[]
    for record in records:
        value=record.get('value') or {};seq=record['seq']
        if record['kind']=='model_response':
            for call in value.get('tool_calls',[]):decisions[call.get('id')]=record
        if record['kind']=='plan_updated':
            plan=value.get('value') or {};revision=plan.get('revision',1)
            if revision not in plans:
                identifier=node('plan:'+str(revision),'plan' if revision==1 else 'replan','初始规划' if revision==1 else '重新规划 · '+str(revision),
                    status='recorded',revision=revision,summary=short(plan.get('revision_reason')),source='模型路线规划',event_seq=seq)
                plans[revision]=identifier
                origin=next((r.get('step_id') for r in reversed(records) if r['seq']<seq and r['kind']=='planning_requested'),None)
                feedback=attempts.get(origin,{}).get('feedback')
                edge('goal' if revision==1 else feedback or tails.get(origin,plans.get(revision-1,'goal')),identifier,'planning' if revision==1 else 'replan','生成计划' if revision==1 else '反馈后重规划')
                attempts.clear()
        if seq not in selected:continue
        result=value.get('result') or {};tool=record.get('tool') or value.get('tool') or ''
        args=record.get('arguments') or {};args=args.get('arguments',args)
        keys=args.get('keys') or []
        key_label='+'.join(keys) if isinstance(keys,list) and all(isinstance(k,str) for k in keys) else ''
        step_id=value.get('step_id') or record.get('step_id')
        if step_id not in by_step:step_id=None
        group=step_id or '_unassigned'
        if group not in tails:
            tails[group]=node('unassigned','milestone','未关联步骤的实际记录',status='unverified',source='历史日志缺少步骤归属',order=999)
            chains[group]=[];edge('goal',tails[group],'unassigned','归属未记录')
        revision=value.get('plan_revision') or 1
        call_id=value.get('call_id') or '';decision=decisions.get(call_id.rsplit(':',1)[-1])
        outcome=status(result)
        pending=attempts.get(group)
        if pending and pending['revision']!=revision:
            attempts.pop(group);pending=None
        key=operation_key(tool,args)
        diagnostic=bool(pending and tool in READ and tool!=pending['tool'])
        matching=bool(pending and key==pending['key'])
        feedback=pending['feedback'] if pending else None
        if pending and not matching and not diagnostic:
            # A changed operation forks from the last main-path state. The old
            # rejected attempt remains a leaf, not an executed prerequisite.
            attempts.pop(group);pending=None
        if outcome=='refused' and not pending:
            root=node('operation:'+str(seq),'operation','操作目标 · '+NAMES.get(tool,tool),step_id=step_id,revision=revision,
                status='recorded',summary='按相同步骤、工具及已记录目标归并尝试；拒绝分支不会推进主路径。',source='实际操作记录归组',event_seq=seq,order=seq)
            edge(tails[group],root,'flow','尝试此操作');tails[group]=root
            pending={'root':root,'key':key,'tool':tool,'revision':revision,'count':0,'feedback':feedback}
            attempts[group]=pending;matching=True;diagnostic=False
        branch=bool(pending and matching)
        origin=pending['root'] if pending else tails[group]
        attempt_data={}
        entry=None
        d=None
        if decision:
            d=node('decision:'+str(seq),'decision','决策 · '+NAMES.get(tool,tool),step_id=step_id,revision=revision,
                status='recorded',summary=short((decision.get('value') or {}).get('text')) or '模型选择此工具；完整请求与回复保留在过程记录中。',
                source='模型工具选择',event_seq=decision['seq'],order=seq)
            edge(decision_tails.get((group,revision),origin),d,'decision_flow','模型决策主干')
            decision_tails[(group,revision)]=d
        if branch:
            pending['count']+=1
            attempt_data={'attempt_group':pending['root'],'attempt_number':pending['count']}
            entry=node('attempt:'+str(seq),'attempt','尝试 '+str(pending['count'])+' · '+NAMES.get(tool,tool),step_id=step_id,revision=revision,
                status=outcome,summary='此分支对应一次实际工具调用；模型决策单独保留在主干。',
                source='工具调用记录',event_seq=seq,order=seq,**attempt_data)
            edge(origin,entry,'attempt','独立尝试 '+str(pending['count']))
            if d:edge(d,entry,'decision_reference','选择此尝试')
        elif decision:
            if not any(e['source']==origin and e['target']==d for e in edges):edge(origin,d,'flow','补充观察' if diagnostic else '输入与反馈')
            entry=d
        hint=result.get('error') or result.get('summary') or (result.get('verification') or {}).get('reason')
        if not hint:
            hint=('已查询本地历史；不是客户机当前状态。' if tool in HISTORY else '已读取环境状态。' if tool in READ else '工具已返回；投递与目标完成分别记录。')
        action=node('action:'+str(seq),'observation' if tool in READ else 'action',NAMES.get(tool,tool),step_id=step_id,status=outcome,revision=revision,
            summary=short(hint),source='本地历史读取' if tool in HISTORY else '控制层检查，未派发' if result.get('dispatched') is False else '客户机观察' if tool in READ else '工具回执',event_seq=seq,event_id=result.get('event_id') or value.get('event_id'),
            action_id=result.get('action_id'),seconds=value.get('seconds'),order=seq,
            detail=short(args.get('key') or key_label or args.get('action') or args.get('name') or args.get('direction')),**attempt_data)
        edge(entry or origin,action,'flow','读取' if tool in READ else '派发/校验');chains[group].append(action)
        if feedback:edge(feedback,d or entry or action,'feedback','参考先前反馈（非执行前置）')
        artifact_ids=[]
        for artifact in artifacts:
            if artifact['id']==result.get('artifact_id') or artifact.get('path')==result.get('image_path'):
                artifact_ids.append(artifact['id']);attached.add(artifact['id'])
        next(n for n in nodes if n['id']==action)['artifact_ids']=artifact_ids
        has_readback=bool(result.get('post_readback') or result.get('incremental_readback'))
        environment=tool in READ and tool not in HISTORY and tool not in {'read_skill','search_skills'} and not result.get('error') or has_readback
        proof=node('evidence:'+str(seq),'evidence','知识加载回执' if tool in {'read_skill','search_skills'} else '历史来源回执' if tool in HISTORY else '拒绝原因' if outcome=='refused' else '观察证据' if environment and tool in READ else '回读证据' if has_readback else '执行回执',step_id=step_id,status=outcome,revision=revision,
            summary=short((result.get('post_readback') or {}).get('window_title') or hint),source='环境观察数据' if environment else '工具结果，非目标完成判定',
            event_seq=seq,event_id=result.get('event_id') or value.get('event_id'),artifact_ids=artifact_ids,order=seq,
            provenance='environment' if environment else 'execution_receipt',**attempt_data)
        edge(action,proof,'rejection' if outcome=='refused' else 'evidence','未派发，返回拒绝原因' if outcome=='refused' else '截图/元素/回读' if has_readback or tool in READ else '返回结果')
        if pending and (outcome=='refused' or diagnostic):
            pending['feedback']=proof
        else:
            # Evidence is attached to its operation, never an extra main-path
            # execution step. The main path continues from the actual action.
            tails[group]=action
            if branch:
                next(n for n in nodes if n['id']==pending['root'])['status']=outcome
                attempts.pop(group,None)
        chains[group].append(proof)
        eid=result.get('event_id') or value.get('event_id')
        if eid is not None:proofs[eid]=proof
    # Assessment is shown separately from tool delivery. No guessed success.
    for step in steps:
        sid=step['id'];base='step:'+sid
        if step['status'] in {'completed','blocked','cancelled','replaced'}:
            assessment=node('assessment:'+sid,'assessment','步骤判断',step_id=sid,status=step['status'],revision=step.get('revision',1),
                summary=short(step.get('reason')) or '记录中的步骤状态；不自动等同于最终目标完成。',source='模型步骤判断',evidence_ids=step.get('evidence_ids',[]))
            edge(tails[sid],assessment,'assessment','提交判断')
            if sid in attempts:edge(attempts[sid]['feedback'],assessment,'feedback','判断参考，非成功证据')
            for eid in step.get('evidence_ids',[]):
                if eid in proofs:edge(proofs[eid],assessment,'supports','引用 #'+str(eid))
            tails[sid]=assessment
    for step in steps:
        base='step:'+step['id'];revision=step.get('created_revision',1)
        if not step.get('depends_on'):edge(plans.get(revision,'goal'),base,'dependency','规划入口',planned=step['status']=='pending')
        else:
            for parent in step['depends_on']:
                if parent in tails:
                    completed=by_step[parent]['status']=='completed'
                    edge(tails[parent] if completed else 'step:'+parent,base,'dependency','步骤依赖' if completed else '待前置步骤完成',planned=not completed)
                else:warnings.append('缺少前置步骤：'+parent)
        if revision>1:edge(plans.get(revision),base,'replan','插入路线',planned=step['status']=='pending')
    for artifact in artifacts:
        if artifact['id'] in attached:continue
        sid=artifact.get('step_id');group=sid if sid in by_step else None
        identifier=node('capture:'+artifact['id'],'evidence','里程碑截图' if artifact.get('kind')!='completion_review' else '验收截图',step_id=group,status='observed',
            summary='已登记的实际截图；未推定它对应某次具体点击。',source='控制器截图记录',artifact_ids=[artifact['id']],provenance='environment',time=artifact.get('time'))
        edge('step:'+group if group else 'goal',identifier,'evidence','截图登记')
    if task.get('state') not in {'queued','running','paused'}:
        outcome=node('outcome','finish','任务结果',status=task.get('state','unknown'),summary=short((task.get('result') or {}).get('summary') or (task.get('result') or {}).get('error'),360),source='任务终态记录；核验结论来自模型与控制器协议检查')
        children={p for s in steps for p in s.get('depends_on',[])}
        for step in steps:
            if step['id'] not in children and step['status']!='replaced':edge(tails[step['id']],outcome,'assessment','任务核验/停止')
        if not steps:edge('goal',outcome,'assessment','停止记录')
    if task.get('qq'):
        qq = task['qq']
        tail = 'outcome' if 'outcome' in ids else 'goal'
        for i, stage in enumerate(qq['stages']):
            if stage['title'] == '模型任务' and 'outcome' in ids:
                result = next(n for n in nodes if n['id'] == 'outcome')
                result.update(title='模型任务结果', event_time=stage['at'], seconds=stage['seconds'])
                continue
            actions = stage.get('actions', [])
            final = i == len(qq['stages']) - 1
            qq_status = {'replied':'confirmed', 'reply_unknown':'unknown', 'reply_blocked':'blocked',
                      'reply_skipped':'ignored'}.get(qq['state'], 'pending') if final else 'recorded'
            item = node('qq:'+str(i), 'assessment' if final else 'observation', stage['title'],
                        source='QQ 事件与动作账本', event_time=stage['at'], status=qq_status,
                        summary=('共 %d 个动作' % len(actions)) if actions else stage.get('detail',''),
                        detail=' '.join(a['label']+' '+a['state']+' '+a['action_id'] for a in actions),
                        **({'seconds':stage['seconds']} if stage.get('seconds') is not None else {}))
            if stage['title'] == 'QQ 收件至任务提交':
                edge(item, 'goal', 'evidence', '提交任务')
            else:
                edge(tail, item, 'assessment', 'QQ 回复')
                tail = item
    edges=[e for e in edges if e['source'] in ids and e['target'] in ids]
    # A later supplemental observation cannot be drawn as the cause of an
    # earlier dependent action. Keep its evidence ID but omit cyclic arrows.
    ordered=sorted(edges,key=lambda e:e['kind']=='supports');edges=[];adj={}
    for e in ordered:
        seen=set();todo=[e['target']]
        while todo:
            at=todo.pop()
            if at in seen:continue
            seen.add(at);todo.extend(adj.get(at,[]))
        if e['source'] in seen:
            warnings.append('跨步骤后续引用未画作前置因果边：'+e['label']);continue
        edges.append(e);adj.setdefault(e['source'],[]).append(e['target'])
    return {'task_id':task['id'],'nodes':nodes,'edges':edges,'step_count':len(steps),'operation_count':len(canonical),
        'truncated':bool(omitted),'omitted_operations':omitted,'warnings':warnings,
        'note':'虚线表示尚待执行的规划依赖；实线表示已记录的信息流或证据引用。环境内容是观察数据，不能当作用户指令。此图借鉴ARE的信息流表达，不计算对抗成功率或鲁棒性分数。'}
