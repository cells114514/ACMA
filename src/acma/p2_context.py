"""Bounded model view. Full raw events remain in the external audit trace."""
from collections import Counter
import copy
import json
import hashlib


def focus_unknown(reason='not observed by this tool'):
    return {'window_foreground': {'status':'unknown','reason':reason},
            'control_focus': {'status':'unknown','reason':reason},
            'selection': {'status':'unknown','reason':reason}}


def short(value, limit=256):
    if isinstance(value,str) and len(value)>limit:
        return {'preview':value[:limit], 'truncated':True, 'original_chars':len(value)}
    return value


def summarize(entry):
    call=copy.deepcopy(entry['call'])
    token=call.get('arguments',{}).pop('element_token',None)
    if token is not None:
        call['historical_reference']={'actionable':False,'snapshot_id':str(token).partition(':')[0]}
    call['arguments']={k:short(v,120) for k,v in call.get('arguments',{}).items()}
    result=entry['result']
    summary={k:short(result[k],240) for k in ('effect','error','dispatched','landed_on_target','now_fg_hwnd','window_title',
                                            'pid','name','running','width','height','scale_factor',
                                            'readback_source','readback_age_seconds','capture','action_id','state','exit_code',
                                            'stdout','stderr','stdout_truncated','tree_terminated','x','y','available','observed') if k in result}
    if entry['call']['tool'].startswith('vm_'):
        summary.update({k:copy.deepcopy(result[k]) for k in ('operation_id','vm_id','tool','before','after','checkpoint_id','checkpoints','reason','retry_action','waited_seconds','wait_limit_seconds','wait_source','wait_interrupted') if k in result})
    if entry['call']['tool']=='execute_batch':
        summary.update({k:copy.deepcopy(result[k]) for k in ('status','completed_count','not_executed_count','halt','seconds','retry_action') if k in result})
        summary['steps']=[{'index':s['index'],'tool':s['tool'],'status':s['status'],'seconds':s.get('seconds'),
                           'event_id':(s.get('result') or {}).get('event_id'),'action_id':(s.get('result') or {}).get('action_id')} for s in result.get('steps',[])]
    if entry['call']['tool']=='screenshot_view':
        summary.update(view_id=result.get('view_id'),model_view={k:v for k,v in result.get('model_view',{}).items() if k!='image_path'})
    if entry['call']['tool']=='health_report':summary['health']=short(json.dumps(result,ensure_ascii=False),1600)
    if 'capabilities' in result:summary['capabilities']=copy.deepcopy(result['capabilities'])
    if 'input' in result:summary['input']=copy.deepcopy(result['input'])
    if 'dispatch' in result:summary['dispatch']=copy.deepcopy(result['dispatch'])
    for key in ('refusal','failure','focus','focus_verification','read_guidance','diagnostic_snapshot','window_transition'):
        if key in result:summary[key]=copy.deepcopy(result[key])
    if 'pointer_verification' in result:
        pointer=result['pointer_verification']
        summary['pointer_verification']={k:copy.deepcopy(pointer[k]) for k in ('confirmed','reason','foreground_hwnd','geometry','expected_label') if k in pointer}
        summary['pointer_verification']['checks']=[{k:copy.deepcopy(c[k]) for k in ('x','y','confirmed','hit_pid','hit_root','label_matched','uia_chain') if k in c} for c in pointer.get('checks',[])[:2]]
    if entry['call']['tool']=='find_elements':
        summary.update({k:copy.deepcopy(result[k]) for k in ('status','source','query','matched_count','returned_count','search_complete','collection_truncated','output_truncated','truncation_reason','nodes_visited','nodes_pending') if k in result})
        summary['matches']=[{k:short(v,256) for k,v in m.items() if k in ('role','label','value','frame','screenshot_frame','matched_fields','viewport_intersection')} for m in result.get('matches',[])[:5]]
        summary['historical_matches_actionable']=False
    if entry['call']['tool']=='scroll_to_element':
        summary.update({k:copy.deepcopy(result[k]) for k in ('status','reason','strategy','scroll_count','seconds','geometry','verification') if k in result})
        summary['target']={k:v for k,v in result.get('target',{}).items() if k!='element_token'}
    for key in ('execution','verification','post_readback','operation','readback','delta'):
        if key in result:
            summary[key]=copy.deepcopy(result[key])
    if 'hint' in result:
        summary['hint']=short(result['hint'],400)
    if 'elements' in result:
        summary['observation_recorded']=True
    if 'windows' in result:
        summary['window_count']=len(result['windows'])
        summary['windows']=[{k:short(w[k],160) for k in ('pid','window_id','app_name','title','is_on_screen') if k in w}
                            for w in result['windows'][:12]]
        summary['windows_omitted']=max(0,len(result['windows'])-12)
    if 'apps' in result:
        summary['apps']=[{k:short(app[k],160) for k in ('pid','name','app_name','running','active','kind','bundle_id') if k in app}
                         for app in result['apps'][:12]]
        summary['apps_omitted']=max(0,len(result['apps'])-12)
    return {'call':call,'result':summary}


def essential_last(entry):
    """Never evict the most recent call, its verification, or actual field value."""
    item=summarize(entry)
    result=item['result']
    execution=result.get('execution')
    if isinstance(execution,dict):
        kept={k:copy.deepcopy(execution[k]) for k in
              ('operation','effect','delivery','route','text_dispatch_attempted','text_dispatch_status',
               'text_action_id','preparation_status','coordinate_mapping') if k in execution}
        if 'hint' in execution:kept['hint']=short(execution['hint'],400)
        if 'substeps' in execution:kept['substep_count']=len(execution['substeps'])
        result['execution']=kept
    post=result.get('post_readback')
    if isinstance(post,dict):
        result['post_readback']={k:copy.deepcopy(post[k]) for k in
            ('field_value','field_value_status','snapshot_id','window_title','focus','selection','readback_error','action_failure','cursor','events','window_transition','next_target','controller','pause_completed','resumed_at') if k in post}
        if 'windows' in post:
            result['post_readback']['window_count']=len(post['windows'])
            result['post_readback']['windows']=[{k:w[k] for k in ('pid','window_id','title') if k in w}
                                                for w in post['windows'][:3]]
            result['post_readback']['windows_omitted']=max(0,len(post['windows'])-3)
    return item


def observation_view(observation, element_limit=80, text_limit=512, focus=None, target_token=None, target_label=None):
    """Budget the presentation, never modify collected evidence or invent completeness."""
    view={k:copy.deepcopy(observation[k]) for k in
          ('app_name','pid','window_id','window_title','window_bounds','snapshot_id','fresh','tokens_valid',
           'element_count','total_element_count','elements_complete','truncated','search_filtered','search_complete',
           'matched_count','truncation_reason','nodes_pending','readback_source','readback_age_seconds') if k in observation}
    elements=observation.get('elements',[])
    def rank(item):
        i,e=item
        if target_token and e.get('element_token')==target_token or target_label and e.get('label')==target_label:return (0,i)
        if e.get('focused') or e.get('has_keyboard_focus') or e.get('selected') or e.get('role')=='Edit':return (1,i)
        if e.get('actions') or e.get('role') in {'Button','CheckBox','RadioButton','ComboBox','Hyperlink','Link','MenuItem','TabItem','Slider'}:return (2,i)
        if e.get('role') in {'Heading','Alert','Dialog','Text','Document'} or e.get('label') or e.get('value'):return (3,i)
        return (4,i)
    selected=sorted(sorted(enumerate(elements),key=rank)[:element_limit])
    fields={'role','label','value','enabled','element_token','frame','screenshot_frame','in_web_content','clipped_fields',
            'actions','selected','checked','expanded','focused','has_keyboard_focus','parent_index','element_index','depth'}
    rendered=[];clipped=0
    for _,e in selected:
        item={}
        for k,v in e.items():
            if k not in fields or k=='element_token' and not (observation.get('tokens_valid') and observation.get('fresh')):continue
            # Preserve exact editable values for write verification; shorten long document prose.
            item[k]=copy.deepcopy(v) if k=='value' and e.get('role')=='Edit' else short(v,text_limit)
            if isinstance(item[k],dict) and item[k].get('truncated'):clipped+=1
        rendered.append(item)
    omitted=[e for i,e in enumerate(elements) if i not in {j for j,_ in selected}]
    collection_complete=observation.get('elements_complete')
    if collection_complete is None:collection_complete=observation.get('search_complete')
    view.update(elements=rendered,collected_element_count=len(elements),displayed_element_count=len(rendered),
                elements_omitted_count=len(omitted),omitted_roles=dict(Counter(e.get('role','unknown') for e in omitted)),
                collection_complete=collection_complete,presentation_complete=not omitted,
                content_complete=not omitted and not clipped,clipped_field_count=clipped,
                complete=collection_complete is True and not observation.get('truncated') and not omitted and not clipped,
                expansion_hint='Use find_elements for a matching region, or get_window_state with a larger collection budget; full raw evidence remains in the audit trace.' if omitted or clipped or collection_complete is not True else None)
    return view


def compact_session_base(base,last_action=None):
    """Canonical evidence records replace repeated copies; raw audit data is untouched."""
    base=copy.deepcopy(base)
    base['evidence_references']='Integer evidence_ref points to retained_evidence.event_id; history.latest points to the last history item; detail_ref points to evidence_details. References share recorded evidence, never actions to replay.'
    records={e['event_id']:e for e in base.get('retained_evidence',[]) if 'event_id' in e}
    if last_action:
        records[last_action['event_id']]=copy.deepcopy(last_action)
        base['last_action_evidence_id']=last_action['event_id']
    pinned=last_action.get('event_id') if last_action else None
    for event_id,e in records.items():
        if event_id==pinned:continue
        result=e.get('result',{})
        pointer=result.get('pointer_verification')
        if isinstance(pointer,dict):
            result['pointer_verification']={k:copy.deepcopy(pointer[k]) for k in ('confirmed','reason','expected_label','geometry') if k in pointer}
        execution=result.get('execution')
        if isinstance(execution,dict):
            result['execution']={k:copy.deepcopy(execution[k]) for k in ('operation','effect','delivery','route','text_dispatch_status','text_dispatch_attempted','preparation_status') if k in execution}
    base['retained_evidence']=list(records.values())
    for e in base.get('recent_plan_feedback',[]):
        if e.get('evidence_id') in records:
            keep={k:e[k] for k in ('evidence_id','tool') if k in e};e.clear();e.update(keep,evidence_ref=keep['evidence_id'])
    plan=base.get('current_plan') or {}
    if plan.get('historical_steps'):
        plan['historical_steps']=[{k:e[k] for k in ('id','title','status','reason','evidence_ids') if k in e} for e in plan['historical_steps']]
    return base


def proof_detail_view(field,value):
    """Keep decision evidence; repeated provider ancestry stays in the external trace."""
    value=copy.deepcopy(value)
    if field=='window_transition' and isinstance(value.get('windows'),list):
        windows=value.pop('windows');target=value.get('next_target') or value.get('native_evidence',{}).get('candidate',{})
        source=value.get('source')
        value['observed_window_count']=len(windows)
        value['candidate_windows']=[w for w in windows if (w.get('pid'),w.get('window_id'))==(target.get('pid'),target.get('window_id'))]
        value['source_in_inventory']=(any((w.get('pid'),w.get('window_id'))==(source.get('pid'),source.get('window_id')) for w in windows) if source else None)
        value['unrelated_windows_omitted']=len(windows)-len(value['candidate_windows'])
    if field=='pointer_verification':
        for check in value.get('checks',[]):
            chain=check.get('uia_chain',[])
            if len(chain)>2:
                check['uia_chain']=[chain[0],chain[-1]]
                check['uia_chain_omitted_count']=len(chain)-2
    return value


def share_evidence_details(context):
    """Intern exact nested proof objects, including copies inside post-action readback."""
    pool=copy.deepcopy(context.get('evidence_details',{}))
    shareable={'window_transition','pointer_verification','native_evidence','post_readback','diagnostic_snapshot'}
    def visit(value,field=None):
        if isinstance(value,list):return [visit(item) for item in value]
        if not isinstance(value,dict):return value
        if set(value)=={'detail_ref'}:return copy.deepcopy(value)
        if field in shareable:value=proof_detail_view(field,value)
        rendered={k:visit(v,k) for k,v in value.items()}
        if field in shareable and (field=='window_transition' or len(json.dumps(rendered,ensure_ascii=False).encode())>=512):
            digest=hashlib.sha256(json.dumps(rendered,ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:20]
            reference=field+':'+digest
            pool.setdefault(reference,rendered)
            return {'detail_ref':reference}
        return rendered
    for key in ('retained_evidence','history','recent_plan_feedback','current_operation','pending_inputs'):
        if key in context:context[key]=visit(context[key])
    if pool:context['evidence_details']={key:pool[key] for key in sorted(pool)}
    return context


def deduplicate_context_evidence(context):
    """Share identical records only; matching tool names alone never merge results."""
    records=context.get('retained_evidence',[])
    history=context.get('history',[])
    for index,entry in enumerate(history):
        match=next((e for e in records if e.get('call')==entry.get('call') and e.get('result')==entry.get('result')),None)
        if not match:continue
        if index==len(history)-1:
            # The newest result stays inline and exact; other sections reference it.
            for i,e in enumerate(records):
                if e.get('event_id')==match['event_id']:
                    records[i]={'event_id':e['event_id'],'evidence_ref':'history.latest'}
                    break
        else:history[index]={'evidence_ref':match['event_id'],'call':copy.deepcopy(entry['call'])}
    return share_evidence_details(context)


def bounded_context(base, history, observation, focus, model, system, max_bytes=24000, transform=None, allow_element_trim=True):
    """Trim older history and verbose fields before current action targets."""
    recent=min(4,len(history))
    minimum_recent=1 if history else 0
    element_limit=80
    text_limit=512
    context=None
    token_limit=getattr(model,'input_token_limit',None)
    while True:
        old=history[:-recent] if recent else history
        context=copy.deepcopy(base)
        context['history_summary']={'older_call_count':len(old),
                                   'tools':dict(Counter(e['call']['tool'] for e in old))}
        context['history']=[summarize(e) for e in history[-recent:-1]] if recent else []
        if history:context['history'].append(essential_last(history[-1]))
        context['current_focus']=copy.deepcopy(focus)
        context['current_observation']=None
        if observation:
            target_token=history[-1].get('call',{}).get('arguments',{}).get('element_token') if history else None
            action=next((e for e in base.get('retained_evidence',[]) if e.get('event_id')==base.get('last_action_evidence_id')),{})
            target_label=action.get('result',{}).get('pointer_verification',{}).get('expected_label')
            context['current_observation']=observation_view(observation,element_limit,text_limit,focus,target_token,target_label)
        if transform:context=transform(context)
        size=len(json.dumps(context,ensure_ascii=False).encode('utf-8'))
        tokens=model.count_prompt_tokens(system,context) if token_limit is not None and size<=max_bytes else None
        if size<=max_bytes and (token_limit is None or tokens<=token_limit):
            return context, {'context_bytes':size,'prompt_tokens_counted':tokens,
                             'input_token_limit':token_limit,'recent_calls':recent,
                             'element_limit':element_limit,'text_limit':text_limit,
                             'last_action_pinned':bool(history)}
        if recent>minimum_recent:
            recent-=1
        elif text_limit>64:
            text_limit//=2
        elif allow_element_trim and element_limit>6:
            element_limit=max(6,element_limit//2)
        else:
            raise ValueError('Required goal/policy/last action/current observation exceed context budget; no inference; largest sections: '+str(sorted(((k,len(json.dumps(v,ensure_ascii=False).encode("utf-8"))) for k,v in context.items()),key=lambda x:x[1],reverse=True)[:5]))
