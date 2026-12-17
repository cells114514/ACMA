"""Durable plan projections. Never replay actions when loading a snapshot."""
import copy
import json
import os
import re
from pathlib import Path
from .control import now

STEP_ID_PATTERN = r'[A-Za-z][A-Za-z0-9_-]{0,39}'


class PlanState:
    def __init__(self,path,task_id):
        self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.data={'version':1,'task_id':task_id,'state':'created','revision':0,'steps':[],
                   'revisions':[],'actions':[],'feedback':{},'restart_requires_reconciliation':True}

    def save(self):
        temporary=self.path.with_suffix('.tmp')
        with temporary.open('w',encoding='utf-8') as f:
            json.dump(self.data,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
        os.replace(temporary,self.path)

    @staticmethod
    def validate_steps(steps):
        if not isinstance(steps,list) or not 1<=len(steps)<=16:raise ValueError('Plan needs 1..16 steps')
        ids=[s.get('id') for s in steps]
        if any(not isinstance(i,str) or not re.fullmatch(STEP_ID_PATTERN,i) for i in ids) or len(set(ids))!=len(ids):raise ValueError('Unique stable step IDs required')
        for s in steps:
            if not {'id','title','entry_condition','completion_condition','depends_on'}<=set(s) or set(s)-{'id','title','entry_condition','completion_condition','depends_on','status','evidence_ids','reason','thinking'}:raise ValueError('Invalid step fields')
            if s.get('thinking','inherit') not in {'inherit','none','low','high','max'}:raise ValueError('Invalid step thinking strength')
            if any(not isinstance(s[k],str) or not 1<=len(s[k])<=500 for k in ('title','entry_condition','completion_condition')):raise ValueError('Invalid step description')
            if not isinstance(s['depends_on'],list) or len(set(s['depends_on']))!=len(s['depends_on']) or any(d not in ids for d in s['depends_on']):raise ValueError('Unknown or duplicate step dependency')
        visiting=set();visited=set();by_id={s['id']:s for s in steps}
        def visit(i):
            if i in visiting:raise ValueError('Cyclic step dependencies')
            if i in visited:return
            visiting.add(i)
            for d in by_id[i]['depends_on']:visit(d)
            visiting.remove(i);visited.add(i)
        for i in ids:visit(i)

    @staticmethod
    def check_evidence(feedback,status,evidence):
        if any(str(e) not in feedback for e in evidence):raise ValueError('Unknown feedback evidence ID')
        if status=='completed' and not evidence:raise ValueError('Completion needs actual feedback evidence')
        if status=='completed':
            for evidence_id in evidence:
                record=feedback[str(evidence_id)]
                if isinstance(record.get('state'),str) and record['state'] in {'queued','running','unknown','failed','refused','timed_out','cancelled','stopped'}:
                    raise ValueError('Completion needs a successful receipt, not a pending or failed operation state')
                if record.get('tool') in {'update_plan_step','pause_task','finish','report_skill_issue'} or record.get('error') or (record.get('verification') or {}).get('status') in {'unknown','mismatch','refused','waiting'}:
                    raise ValueError('Completion needs successful execution or readback evidence, not unknown/failed/metadata feedback')

    def completed_with_readonly_evidence(self,step,evidence,reason):
        from .task_contract import READ
        from .vm_tools import READ as VM_READ
        result=copy.deepcopy(step)
        added=list(dict.fromkeys(e for e in evidence if e not in step['evidence']))
        if not added:return result
        self.check_evidence(self.data['feedback'],'completed',added)
        for evidence_id in added:
            record=self.data['feedback'][str(evidence_id)]
            readonly=record.get('tool') in READ | VM_READ | {'read_skill','search_skills','history_search','history_recall','history_read'} or (record.get('tool')=='run_command' and record.get('operation') in {'read_text','list_files'})
            if (not readonly or record.get('available') is False or record.get('observed') is False
                    or record.get('state') in {'failed','timed_out','stopped','unknown','refused'}):
                raise ValueError('Completed steps may only append successful read-only evidence')
        result['evidence']=list(step['evidence'])+added
        result.setdefault('evidence_additions',[]).append({'evidence_ids':added,'reason':reason,'time':now()})
        return result

    def prepare_revision(self,goal,steps,reason):
        self.validate_steps(steps)
        old={s['id']:s for s in self.data['steps']};new=[]
        core=('id','title','entry_condition','completion_condition','depends_on')
        for s in steps:
            previous=old.get(s['id'])
            if previous and previous['status']=='completed' and (any(previous[k]!=s[k] for k in core) or s.get('status','completed')!='completed'):
                raise ValueError('Completed step is immutable; add a new ID')
            if previous and previous['status']=='completed':
                new.append(self.completed_with_readonly_evidence(previous,s.get('evidence_ids',previous['evidence']),s.get('reason','')))
                continue
            status=s.get('status',previous['status'] if previous else 'pending')
            if status not in {'pending','in_progress','completed','blocked','cancelled'}:raise ValueError('Invalid model step status')
            evidence=s.get('evidence_ids',copy.deepcopy(previous.get('evidence',[])) if previous else [])
            if status=='completed' or evidence:self.check_evidence(self.data['feedback'],status,evidence)
            new.append({**{k:copy.deepcopy(s[k]) for k in core},'status':status,'evidence':evidence,
                        'thinking':s.get('thinking',(previous or {}).get('thinking','inherit')),
                        'reason':s.get('reason',(previous or {}).get('reason',''))})
        by_id={s['id']:s for s in new}
        if any(s['status'] in {'in_progress','completed'} and any(by_id[d]['status']!='completed' for d in s['depends_on']) for s in new):raise ValueError('Step dependencies are not complete')
        for i,s in old.items():
            if i not in by_id:new.append({**copy.deepcopy(s),'status':'completed' if s['status']=='completed' else 'replaced'})
        draft=copy.deepcopy(self.data)
        if draft['revision']:draft['revisions'].append({'revision':draft['revision'],'steps':copy.deepcopy(draft['steps'])})
        draft.update(goal=goal,revision=draft['revision']+1,steps=new,revision_reason=reason,state='running',updated_at=now())
        draft['current_step_id']=next((s['id'] for s in new if s['status'] not in {'completed','replaced','cancelled'} and all(by_id.get(d,{}).get('status')=='completed' for d in s['depends_on'])),None)
        return draft

    def revise(self,goal,steps,reason):
        self.data=self.prepare_revision(goal,steps,reason);self.save()

    def update_step(self,identifier,status,evidence,reason,persist=True):
        step=next((s for s in self.data['steps'] if s['id']==identifier),None)
        if not step or step['status'] in {'replaced','cancelled'}:raise ValueError('Active step ID required')
        if step['status']=='completed':
            if status!='completed':raise ValueError('Completed step cannot be rewritten')
            updated=self.completed_with_readonly_evidence(step,evidence,reason)
            if updated!=step:
                step.clear();step.update(updated)
                if persist:self.save()
            return
        if status not in {'pending','in_progress','completed','blocked','cancelled'}:raise ValueError('Invalid step status')
        self.check_evidence(self.data['feedback'],status,evidence)
        by_id={s['id']:s for s in self.data['steps']}
        if status in {'in_progress','completed'} and any(by_id[d]['status']!='completed' for d in step['depends_on']):raise ValueError('Step dependencies are not complete')
        step.update(status=status,evidence=list(evidence),reason=reason,assessment_source='model_with_linked_evidence')
        self.data['current_step_id']=identifier
        if status=='completed':self.data['current_step_id']=next((s['id'] for s in self.data['steps'] if s['status'] in {'pending','in_progress','blocked'} and all(by_id[d]['status']=='completed' for d in s['depends_on'])),None)
        if persist:self.save()

    def context(self):
        value={k:copy.deepcopy(self.data[k]) for k in ('task_id','state','goal','revision','revision_reason','steps','current_step_id') if k in self.data}
        for step in value['steps']:
            step['evidence_ids']=step.pop('evidence',[]);step.pop('assessment_source',None);step.pop('evidence_additions',None)
        value['historical_steps']=[s for s in value['steps'] if s['status']=='replaced']
        value['steps']=[s for s in value['steps'] if s['status']!='replaced']
        return value

    @classmethod
    def inspect(cls,path):
        value=json.loads(Path(path).read_text(encoding='utf-8'))
        return {**value,'restart_requires_reconciliation':True,'automatic_replay':False}
