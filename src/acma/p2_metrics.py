"""Timing reports from P2 events, P1 timestamps and existing SSH audit records."""
import csv
from datetime import datetime
import json
from pathlib import Path
import statistics


def interval_ms(start, end):
    if start is None or end is None:
        return None
    if isinstance(start,str): start=datetime.fromisoformat(start).timestamp()
    if isinstance(end,str): end=datetime.fromisoformat(end).timestamp()
    value=(end-start)*1000
    return round(value,3) if value>=0 else None


def audit_ms(response_file):
    if not response_file:
        return None
    path=Path(response_file)
    if not path.name.endswith('.response.json'):
        return None
    audit=path.with_name(path.name.replace('.response.json','.audit.json'))
    try:
        data=json.loads(audit.read_text(encoding='utf-8'))
        return interval_ms(data.get('started_at'),data.get('finished_at'))
    except (OSError,ValueError,TypeError):
        return None


def collect(record, p1_store, event_start=0):
    """Only collect the selected run's events, avoiding double-count on resume."""
    events=record['events'][event_start:]
    actions=[]; models=[]; observations=[]; steps=[]
    for event in events:
        kind=event['kind']
        if kind=='submitted':
            row=p1_store.get(event['action_id']); spec=row['spec']; result=row.get('result') or {}
            actions.append({'task_id':record['id'],'action_id':row['id'],'kind':spec['kind'],
                'operation':spec.get('tool',spec['kind']),'state':row['state'],
                'queue_ms':interval_ms(row.get('submitted'),row.get('started')),
                'worker_ms':interval_ms(row.get('started'),row.get('finished')),
                'action_total_ms':interval_ms(row.get('submitted'),row.get('finished')),
                'focus_roundtrip_ms':audit_ms((result.get('focus_verification') or {}).get('response_file')),
                'last_transport_roundtrip_ms':audit_ms(result.get('response_file'))})
        elif kind in {'decision','model_call_failed'}:
            usage=event.get('usage') or {}; timings=usage.get('inference_timings') or {}
            models.append({'task_id':record['id'],'state':'completed' if kind=='decision' else 'failed',
                'turn_ms':round(event['elapsed_seconds']*1000,3),
                'http_ms':round(usage['http_elapsed_seconds']*1000,3) if 'http_elapsed_seconds' in usage else None,
                'prompt_ms':timings.get('prompt_ms'),'generation_ms':timings.get('predicted_ms'),
                'generation_tokens_per_second':timings.get('predicted_per_second'),
                'prompt_tokens':usage.get('prompt_tokens'),'completion_tokens':usage.get('completion_tokens')})
        elif kind=='observation':
            observations.append({'task_id':record['id'],'purpose':event['purpose'],
                                 'elapsed_ms':round(event['elapsed_seconds']*1000,3),
                                 'scope':event.get('scope'),'file_count':event.get('file_count'),
                                 'element_count':event.get('element_count')})
    step_start=None
    for event in events:
        if event['kind']=='step_started': step_start=event['time']
        if step_start is not None and event['kind'] in {'verification','final_verification','run_finished'}:
            steps.append({'task_id':record['id'],'terminal_event':event['kind'],
                          'elapsed_ms':interval_ms(step_start,event['time']),
                          'passed':event.get('passed'),'state':event.get('state')})
            step_start=None
    return {'actions':actions,'model_calls':models,'observations':observations,'steps':steps}


def stats(values):
    values=sorted(float(v) for v in values if v is not None)
    if not values: return {'n':0,'mean_ms':None,'p50_ms':None,'p95_ms':None,'max_ms':None}
    def percentile(p):
        index=(len(values)-1)*p; lower=int(index); upper=min(lower+1,len(values)-1)
        return values[lower]+(values[upper]-values[lower])*(index-lower)
    return {'n':len(values),'mean_ms':round(statistics.mean(values),3),
            'p50_ms':round(percentile(.5),3),'p95_ms':round(percentile(.95),3),'max_ms':round(values[-1],3)}


def export(cases, directory):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    records={key:[] for key in ('actions','model_calls','observations','steps')}
    case_rows=[]
    for case in cases:
        case_rows.append({k:v for k,v in case.items() if k not in {'metrics','window'}})
        for key in records:
            records[key].extend({'case':case['name'],**row} for row in case.get('metrics',{}).get(key,[]))
    def csv_file(name,rows):
        if not rows: return
        fields=list(dict.fromkeys(k for row in rows for k in row))
        with (directory/(name+'.csv')).open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=fields);writer.writeheader();writer.writerows(rows)
    csv_file('cases',case_rows)
    for key,rows in records.items(): csv_file(key,rows)
    summary={'model_turn':stats(r['turn_ms'] for r in records['model_calls']),
             'model_http':stats(r['http_ms'] for r in records['model_calls']),
             'queue':stats(r['queue_ms'] for r in records['actions']),
             'worker':stats(r['worker_ms'] for r in records['actions']),
             'focus_roundtrip':stats(r['focus_roundtrip_ms'] for r in records['actions']),
             'step':stats(r['elapsed_ms'] for r in records['steps']),
             'by_operation':{tool:stats(r['action_total_ms'] for r in records['actions'] if r['operation']==tool)
                             for tool in sorted({r['operation'] for r in records['actions']})},
             'observation_by_purpose':{purpose:stats(r['elapsed_ms'] for r in records['observations'] if r['purpose']==purpose)
                                      for purpose in sorted({r['purpose'] for r in records['observations']})}}
    (directory/'timing-summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return summary
