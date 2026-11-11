"""P2 v0: bounded tasks and independent verification over the existing P1 queue."""
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

from acma.control import ROOT, Store, TERMINAL, VM_ID, WORKSPACE


class Paused(Exception):
    pass


class NeedsReview(Exception):
    pass


def check_task(task):
    required={'goal','files','window','click_labels','completion','budget'}
    if not required <= set(task) or set(task)-required-{'allowed_tools'}:
        raise ValueError('Unexpected or missing task fields')
    allowed=task.get('allowed_tools',['write_text','fill_text','click'])
    if not isinstance(allowed,list) or any(not isinstance(tool,str) or tool not in {'write_text','fill_text','click'} for tool in allowed) or len(set(allowed))!=len(allowed):
        raise ValueError('Invalid allowed_tools; an empty list means read-only')
    if not isinstance(task['goal'], str) or not 1 <= len(task['goal']) <= 4000:
        raise ValueError('Invalid goal')
    files = task['files']
    if not isinstance(files, list) or len(files) > 8 or any(not isinstance(x,str) for x in files) or len({x.casefold() for x in files}) != len(files):
        raise ValueError('At most eight unique files')
    for name in files:
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,59}\.txt', name)
                or name.split('.')[0].upper() in {'CON','PRN','AUX','NUL', *('COM'+str(i) for i in range(10)), *('LPT'+str(i) for i in range(10))}):
            raise ValueError('Only simple non-device .txt filenames')
    window = task['window']
    if window is not None:
        if set(window) != {'pid', 'window_id', 'title'} or any(type(window[k]) is not int or window[k] <= 0 for k in ('pid','window_id')):
            raise ValueError('Exact window identity required')
        if not isinstance(window['title'], str) or not (window['title'].startswith('ACMA Browser Control Test - ') or re.match(r'^\*?ACMA-P1-[0-9a-f]{32} - ', window['title'])):
            raise ValueError('Only dedicated P1 test windows')
    if not isinstance(task['click_labels'], list) or len(task['click_labels']) > 8 or any(not isinstance(x,str) or not 1 <= len(x) <= 100 for x in task['click_labels']):
        raise ValueError('Invalid allowed buttons')
    budget = task['budget']
    limits = {'actions': 100, 'model_calls': 30, 'seconds': 1800}
    if set(budget) != set(limits) or any(type(budget[k]) is not int or not 1 <= budget[k] <= v for k,v in limits.items()):
        raise ValueError('Invalid task budget')
    if not isinstance(task['completion'], list) or not 1 <= len(task['completion']) <= 8:
        raise ValueError('Independent completion checks required')
    for condition in task['completion']:
        check_condition(task, condition)
    return task


def check_condition(task, condition):
    if not isinstance(condition, dict) or set(condition) != {'kind','target','equals'}:
        raise ValueError('Expected kind, target, equals')
    if not isinstance(condition['equals'], str) or len(condition['equals'].encode('utf-8')) > 4096:
        raise ValueError('Expected text exceeds budget')
    kind, target = condition['kind'], condition['target']
    if kind == 'file_equals' and target in task['files']:
        return
    if kind == 'field_equals' and task['window'] and isinstance(target,str) and 1 <= len(target) <= 100:
        return
    raise ValueError('Condition outside task scope')


class TaskStore:
    def __init__(self, directory=ROOT / 'runtime' / 'p2'):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / 'tasks.sqlite3'
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, record TEXT NOT NULL)')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, task):
        check_task(task)
        record = {'id': uuid.uuid4().hex, 'task': task, 'state': 'ready', 'created': time.time(),
                  'actions': 0, 'model_calls': 0, 'events': []}
        with self.db() as db:
            db.execute('INSERT INTO tasks VALUES (?,?)', (record['id'], json.dumps(record,ensure_ascii=False)))
        return record['id']

    def get(self, task_id):
        with self.db() as db:
            row = db.execute('SELECT record FROM tasks WHERE id=?', (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        return json.loads(row[0])

    def save(self, record):
        with self.db() as db:
            db.execute('UPDATE tasks SET record=? WHERE id=?', (json.dumps(record,ensure_ascii=False), record['id']))

    def claim(self, task_id):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            records = [json.loads(r[0]) for r in db.execute('SELECT record FROM tasks')]
            if any(r['state'] == 'running' for r in records):
                raise NeedsReview('A task is running or crashed during execution; do not replay it')
            record = next((r for r in records if r['id'] == task_id), None)
            if record is None:
                raise KeyError(task_id)
            if record['state'] not in {'ready','paused'}:
                raise NeedsReview('Task state does not allow execution')
            record['state'] = 'running'
            db.execute('UPDATE tasks SET record=? WHERE id=?', (json.dumps(record,ensure_ascii=False), task_id))
            return record

    def reconcile(self, task_id, evidence, p1_store):
        """Operator-only reconciliation. Does not dispatch or resume anything."""
        if not isinstance(evidence,str) or len(evidence.strip())<20:
            raise ValueError('Independent reconciliation evidence required')
        if p1_store.mode()!='paused':
            raise NeedsReview('P1 must be confirmed paused before task reconciliation')
        with p1_store.db() as p1:
            if p1.execute("SELECT 1 FROM actions WHERE state IN ('queued','running','unknown') LIMIT 1").fetchone():
                raise NeedsReview('Unresolved P1 actions block task reconciliation')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT record FROM tasks WHERE id=?',(task_id,)).fetchone()
            if not raw:raise KeyError(task_id)
            record=json.loads(raw[0])
            if record['state']!='needs_review':raise NeedsReview('Only needs_review tasks can be reconciled')
            record['events'].append({'kind':'operator_reconciled','time':time.time(),
                                    'previous_state':record['state'],'previous_detail':record.get('detail'),
                                    'evidence':evidence})
            record['state']='paused'
            db.execute('UPDATE tasks SET record=? WHERE id=?',(json.dumps(record,ensure_ascii=False),task_id))
        return record


class QueueDispatcher:
    """Uses an already running P1 viewer/worker; never starts a second worker."""
    def __init__(self, store=None, wait_seconds=135):
        self.store = store or Store()
        self.wait_seconds = wait_seconds

    def mode(self):
        return self.store.mode()

    def pause(self):
        if self.mode() == 'running':
            self.store.control('pause_requested')
        return self.mode()

    def submit(self, spec, task_id):
        return self.store.submit(spec, task_id)

    def wait(self, action_id, deadline):
        until = min(time.time() + self.wait_seconds, deadline)
        while True:
            row = self.store.get(action_id)
            if row['state'] in TERMINAL:
                return row
            if (self.mode() != 'running' and row['spec'].get('kind')!='observe') or time.time() >= until:
                row = self.store.get(action_id)
                if row['state'] in TERMINAL:
                    return row
                # Close admission, preserve the exact action ID; never submit it twice.
                if self.mode() == 'running':
                    self.store.control('pause_requested')
                raise NeedsReview('Pending P1 action ' + action_id + '; inspect it before continuing')
            time.sleep(.15)


def agent_namespace(session):return 'agent-'+uuid.uuid5(uuid.NAMESPACE_URL,session).hex

def agent_workspace(session):return WORKSPACE+'\\P2-'+agent_namespace(session)


def file_script(task_id, filename, text=None):
    """Only callers that passed task policy supply a filename or text."""
    root = WORKSPACE + '\\P2-' + task_id
    payload = base64.b64encode((text or '').encode('utf-8')).decode('ascii')
    return _file_script_body(root, filename, payload, text is not None)


def _file_script_body(root, filename, payload, write):
    script = ["$ErrorActionPreference='Stop'", "$root='"+root+"'", "$path=Join-Path $root '"+filename+"'",
              "$probe=$path; while($probe){ if(Test-Path -LiteralPath $probe){ $item=Get-Item -LiteralPath $probe -Force; if($item.Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Reparse point refused'} }; $probe=Split-Path -Parent $probe }"]
    if write:
        script.append("[IO.Directory]::CreateDirectory($root)|Out-Null; [IO.File]::WriteAllText($path,[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"+payload+"')),[Text.UTF8Encoding]::new($false))")
    script.append("$result=if(Test-Path -LiteralPath $path){ $item=Get-Item -LiteralPath $path; if($item.PSIsContainer -or $item.Length -gt 4096){throw 'File type/size refused'}; @{exists=$true;content=[IO.File]::ReadAllText($path,[Text.Encoding]::UTF8)} }else{ @{exists=$false;content=$null} }; $result|ConvertTo-Json -Compress")
    return '\n'.join(script)


class Engine:
    def __init__(self, tasks, dispatcher, model):
        self.tasks, self.dispatcher, self.model = tasks, dispatcher, model

    def event(self, record, kind, **data):
        record['events'].append({'time':time.time(),'kind':kind,**data})
        self.tasks.save(record)

    def gate(self, record):
        if self.dispatcher.mode() != 'running':
            raise Paused('P1 is not running; explicitly resume P1 before continuing')
        if time.time() >= record['created'] + record['task']['budget']['seconds']:
            raise NeedsReview('Task wall-clock budget exhausted')

    def call(self, record, kind, **spec):
        self.gate(record)
        if record['actions'] >= record['task']['budget']['actions']:
            raise NeedsReview('Action budget exhausted')
        record['actions'] += 1
        self.event(record, 'dispatch_intent', kind_of_action=kind, operation=spec.get('tool', 'command'))
        action_id = self.dispatcher.submit({'vm_id':VM_ID,'kind':kind,**spec},record['id'])
        self.event(record, 'submitted', action_id=action_id)
        row = self.dispatcher.wait(action_id,record['created']+record['task']['budget']['seconds'])
        self.event(record, 'returned', action_id=action_id, state=row['state'])
        if row['state'] not in {'succeeded','unverified'}:
            raise NeedsReview('Action '+action_id+' returned '+row['state'])
        return row['result']

    def file(self, record, name, text=None):
        result=self.call(record,'command',script=file_script(record['id'],name,text),timeout_ms=10000,output_limit=32768)
        if result.get('exit_code') != 0 or result.get('stdout_truncated') or result.get('stderr_truncated'):
            raise NeedsReview('Guest file operation failed or output truncated')
        return json.loads(result['stdout'])

    def observe(self, record, purpose='state', *, include_files=True):
        started=time.monotonic()
        task=record['task']
        snapshot={'files': {name:self.file(record,name) for name in task['files']} if include_files else {}, 'elements':[]}
        if task['window']:
            window=task['window']
            result=self.call(record,'observe',tool='get_window_state',arguments={
                'pid':window['pid'],'window_id':window['window_id'],'session':record.get('desktop_session','acma-p2-'+record['id']),
                'include_screenshot':False,'tree_format':'elements','max_elements':100})
            title=result.get('window_title','')
            expected_title=window['title']
            if 'ACMA-P1-' in expected_title:
                title,expected_title=title.removeprefix('*'),expected_title.removeprefix('*')
            if result.get('pid') != window['pid'] or result.get('window_id') != window['window_id'] or title != expected_title or not result.get('elements_complete'):
                raise NeedsReview('Window identity/title changed or tree incomplete')
            snapshot['elements']=[{k:e[k] for k in ('role','label','value','element_token','enabled','actions') if k in e} for e in result.get('elements',[])]
        self.event(record,'observation',purpose=purpose,elapsed_seconds=time.monotonic()-started,
                   file_count=len(snapshot['files']),element_count=len(snapshot['elements']),
                   scope='full' if include_files else 'window_only')
        return snapshot

    @staticmethod
    def verify(snapshot, condition):
        if condition['kind']=='file_equals':
            file=snapshot['files'].get(condition['target'],{})
            return file.get('exists') is True and file.get('content')==condition['equals']
        fields=[e for e in snapshot['elements'] if e.get('role')=='Edit' and e.get('label')==condition['target']]
        return len(fields)==1 and fields[0].get('value')==condition['equals']

    def act(self, record, decision, snapshot):
        if set(decision) != {'type','tool','arguments','expect'} or not isinstance(decision['arguments'],dict):
            raise ValueError('Invalid action decision')
        task=record['task']; args=decision['arguments']; tool=decision['tool']; expected=decision['expect']
        if tool not in task.get('allowed_tools',['write_text','fill_text','click']):
            raise ValueError('Tool is not authorized for this task')
        check_condition(task,expected)
        fresh=self.observe(record,'precondition')
        def semantic(state):
            return {'files':state['files'], 'elements':[
                {k:v for k,v in e.items() if k not in {'element_token','actions'}} for e in state['elements']]}
        unchanged=semantic(snapshot)==semantic(fresh)
        self.event(record,'precondition',passed=unchanged,before=snapshot,after=fresh)
        if not unchanged:
            raise NeedsReview('Observed state changed during decision; inspect human/application edits before writing')
        snapshot=fresh
        if tool=='write_text':
            if set(args)!={'file','text'} or args['file'] not in task['files'] or expected!={'kind':'file_equals','target':args['file'],'equals':args['text']}:
                raise ValueError('File operation outside scope or mismatching expectation')
            self.file(record,args['file'],args['text'])
        elif tool in {'fill_text','click'} and task['window']:
            if set(args)!=({'label','text'} if tool=='fill_text' else {'label'}):
                raise ValueError('Unsupported desktop parameters')
            if tool=='fill_text' and expected!={'kind':'field_equals','target':args['label'],'equals':args['text']}:
                raise ValueError('Text expectation mismatch')
            if tool=='click' and args['label'] not in task['click_labels']:
                raise ValueError('Button not authorized')
            role='Edit' if tool=='fill_text' else 'Button'
            fields=[e for e in snapshot['elements'] if e.get('role')==role and e.get('label')==args['label'] and e.get('enabled') and e.get('element_token')]
            if len(fields)!=1:
                raise NeedsReview('Target element absent or ambiguous')
            window=task['window']; parameters={k:window[k] for k in ('pid','window_id')}
            parameters.update(session=record.get('desktop_session','acma-p2-'+record['id']),element_token=fields[0]['element_token'],delivery_mode='foreground')
            self.call(record,'desktop',tool='click',arguments=parameters)
            if tool=='fill_text':
                # Use the verified P1 foreground route, including classic Edit
                # controls that advertise set_value but have no ValuePattern.
                def unchanged_editor():
                    current=self.observe(record,'fill_guard',include_files=False)
                    if semantic(current)['elements']!=semantic(snapshot)['elements']:
                        raise NeedsReview('Editor changed during fill; no further input')
                    matches=[e for e in current['elements'] if e.get('role')=='Edit' and e.get('label')==args['label'] and e.get('enabled')]
                    if len(matches)!=1 or not matches[0].get('element_token'):
                        raise NeedsReview('Editor unavailable after focus')
                    return matches[0]['element_token']
                parameters['element_token']=unchanged_editor()
                keys={k:v for k,v in parameters.items() if k!='element_token'}
                self.call(record,'desktop',tool='press_key',arguments={**keys,'key':'a','modifiers':['ctrl']})
                parameters['element_token']=unchanged_editor()
                self.call(record,'desktop',tool='type_text',arguments={**parameters,'text':args['text']})
        else:
            raise ValueError('Tool not allowed')
        after=self.observe(record,'post_action')
        passed=self.verify(after,expected)
        self.event(record,'verification',condition=expected,passed=passed,before=snapshot,after=after)
        if not passed:
            raise NeedsReview('Post-action verification did not match; no automatic retry')

    def run(self, task_id):
        record=self.tasks.claim(task_id)
        record.pop('detail',None)
        record['desktop_session']='acma-p2-'+record['id']+'-'+uuid.uuid4().hex[:12]
        run_started=time.monotonic()
        self.event(record,'run_started',desktop_session=record['desktop_session'])
        try:
            while True:
                self.gate(record)
                self.event(record,'step_started')
                snapshot=self.observe(record,'decision')
                if record['model_calls']>=record['task']['budget']['model_calls']:
                    raise NeedsReview('Model call budget exhausted')
                self.gate(record)
                record['model_calls']+=1
                self.event(record,'model_call_reserved')
                started=time.monotonic()
                try:
                    reply=self.model.decide({'task':record['task'],'observation':snapshot,
                                         'tools':record['task'].get('allowed_tools',['write_text','fill_text','click']),
                                         'protocol':'acma.decision.v1',
                                         'recent_steps':[{k:e[k] for k in ('kind','decision','condition','passed') if k in e}
                                                         for e in record['events'] if e['kind'] in {'decision','verification'}][-6:],
                                         'remaining_actions':record['task']['budget']['actions']-record['actions']})
                except Exception as error:
                    self.event(record,'model_call_failed',elapsed_seconds=time.monotonic()-started,
                               error_type=type(error).__name__)
                    raise
                decision=reply['decision']
                self.event(record,'decision',decision=decision,usage=reply.get('usage',{}),elapsed_seconds=time.monotonic()-started)
                self.gate(record)
                if decision=={'type':'finish'}:
                    final=self.observe(record,'final')
                    checks=[self.verify(final,c) for c in record['task']['completion']]
                    self.event(record,'final_verification',passed=all(checks),checks=checks,observation=final)
                    if not all(checks): raise NeedsReview('Final completion criteria not met')
                    record['state']='verified'; break
                if decision=={'type':'ask_human'}:
                    record['state']='paused'; break
                if decision.get('type')!='act': raise ValueError('Unknown decision type')
                self.act(record,decision,snapshot)
        except Paused as error:
            record['state']='paused'; record['detail']=str(error)
        except Exception as error:
            record['state']='needs_review'; record['detail']=type(error).__name__+': '+str(error)[:500]
        finally:
            try:
                record['controller_mode_after'] = self.dispatcher.pause()
            except Exception:
                record['state']='needs_review'
                record['detail']='Could not confirm pause request; inspect P1 before continuing'
            self.event(record,'run_finished',state=record['state'],elapsed_seconds=time.monotonic()-run_started)
            self.tasks.save(record)
        return record
