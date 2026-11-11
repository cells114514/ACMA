"""Deterministic, bounded progress evidence; never plans or dispatches actions."""
from collections import deque
import hashlib
import json

from acma.p2_feedback import field_value


def intent(tool,args,element=None):
    element=element or {}
    target={k:args[k] for k in ('pid','window_id') if k in args}
    if tool in {'run_command','command_status','command_cancel'}:
        target.update({k:args[k] for k in ('operation','file','action_id') if k in args})
    if tool in {'click','replace_field'}:
        target.update(role=element.get('role'),label=element.get('label'),automation_id=element.get('automation_id'))
    descriptor={'tool':tool,'target':target}
    if tool=='press_key':descriptor.update(key=args['key'].lower(),modifiers=sorted(args.get('modifiers',[])))
    if tool in {'type_text','replace_field'}:descriptor['text_sha256']=hashlib.sha256(args['text'].encode('utf-8')).hexdigest()
    if tool=='list_windows':descriptor['app']=args.get('app','').casefold().removesuffix('.exe')
    if tool in {'list_windows','get_window_state'}:
        descriptor['refresh_mode']='force' if args.get('force_refresh') else 'reuse_allowed'
    if tool=='launch_app':descriptor['app']=args.get('name','').casefold()
    return descriptor


def scope(descriptor):
    target=descriptor['target']
    return (target.get('pid'),target.get('window_id')) if 'window_id' in target else ('app',descriptor.get('app'))


def evidence(observation,focus,policy,tool,args,result=None):
    """Known facts only: tokens, times, geometry and diagnostic strings are excluded."""
    facts={};observation=observation or {};focus=focus or {};result=result or {}
    if tool=='command_status' and 'state' in result:
        facts['command.state']=(args.get('action_id'),result['state'],result.get('exit_code'),result.get('tree_terminated'))
    same=('window_id' not in args or (observation.get('pid'),observation.get('window_id'))==(args['pid'],args['window_id']))
    if same and observation.get('fresh'):
        value=field_value(policy,observation)
        if value is not None:facts['target.value']=value
        if observation.get('window_title') is not None:facts['window.title']=observation['window_title']
        elements=observation.get('elements',[])
        docs=tuple(sorted(str(e['value']) for e in elements if e.get('role')=='Document' and isinstance(e.get('value'),str)))
        if docs:facts['document.urls']=docs
        facts['menus']=tuple(sorted((str(e.get('role')),str(e.get('label')),bool(e.get('enabled'))) for e in elements if e.get('role') in {'MenuItem','Menu','Dialog'}))
        facts['visible.content']=tuple(sorted((str(e.get('role')),str(e.get('label'))) for e in elements if e.get('role') in {'Heading','Hyperlink','Text'}))
        if type(observation.get('is_loading')) is bool:facts['loading']=observation['is_loading']
        if 'scroll_position' in observation:facts['scroll.position']=observation['scroll_position']
    target_matches=('window_id' not in args or 'window_id' not in focus or
                    (focus.get('pid'),focus.get('window_id'))==(args['pid'],args['window_id']))
    if target_matches:
        fg=focus.get('window_foreground',{})
        if fg.get('status')=='known':facts['window.foreground']=(fg.get('is_target'),fg.get('window_id'))
        control=focus.get('control_focus',{})
        if control.get('status')=='known':
            facts['focus.control']=tuple(control.get(k) for k in ('native_window_id','label','role','automation_id','belongs_to_target'))
        selected=focus.get('selection',{})
        if selected.get('status')=='known':facts['selection']=tuple(selected.get(k) for k in ('start','end','length','is_empty'))
        if 'caret' in focus and focus['caret'].get('status')=='known':facts['caret']=focus['caret'].get('position')
    if tool=='list_windows' and 'windows' in result:
        facts['inventory.windows']=tuple(sorted((w.get('pid'),w.get('window_id'),str(w.get('title'))) for w in result['windows']))
    if tool=='list_apps' and 'apps' in result:
        facts['inventory.apps']=tuple(sorted((str(a.get('name')),a.get('pid',0),bool(a.get('active'))) for a in result['apps'] if a.get('running') or a.get('active')))
    if tool=='get_screen_size' and 'width' in result and 'height' in result:
        facts['screen.size']=(result['width'],result['height'],result.get('scale_factor'))
    return related(tool,args,facts)


def related(tool,args,facts):
    keys=None
    if tool=='bring_to_front':keys={'window.foreground'}
    elif tool in {'type_text','replace_field'}:keys={'target.value','document.urls'}
    elif tool=='click':keys={'target.value','focus.control','selection','caret','menus','document.urls'}
    elif tool=='press_key':keys={'target.value','focus.control','selection','caret','menus','document.urls','loading','window.title'}
    elif tool=='scroll':keys={'scroll.position','visible.content','document.urls'}
    elif tool=='list_windows':keys={'inventory.windows'}
    elif tool=='list_apps':keys={'inventory.apps'}
    elif tool=='get_screen_size':keys={'screen.size'}
    return facts if keys is None else {k:v for k,v in facts.items() if k in keys}


def observable(tool,args,facts):
    if tool=='bring_to_front':return 'window.foreground' in facts
    if tool=='click':return bool({'focus.control','selection','caret'} & facts.keys())
    if tool in {'type_text','replace_field'}:return 'target.value' in facts
    if tool=='scroll':return 'scroll.position' in facts
    if tool=='press_key':
        key=args['key'].lower()
        if key=='enter':return 'document.urls' in facts
        if key in {'a','home','end'}:return bool({'selection','caret'} & facts.keys())
        return bool({'focus.control','menus'} & facts.keys())
    return bool(facts)


class ProgressMonitor:
    def __init__(self,window=6,threshold=3):
        self.window=deque(maxlen=window);self.threshold=threshold
        self.warned={};self.previous_reads={};self.sequence=0;self.feedback=None

    @staticmethod
    def key(descriptor):return json.dumps(descriptor,sort_keys=True,ensure_ascii=False)

    def _expire(self):
        self.warned={k:w for k,w in self.warned.items() if self.sequence-w['sequence']<self.window.maxlen}
        self.feedback=next(reversed(self.warned.values()))['feedback'] if self.warned else None

    def before(self,descriptor):
        self._expire()
        item=self.warned.get(self.key(descriptor))
        return {**item['feedback'],'status':'pause_before_dispatch','dispatched':False} if item else None

    def skip(self,descriptor):
        self.sequence+=1;self.window.append({'key':self.key(descriptor),'scope':scope(descriptor),'outcome':'refused'});self._expire()

    def record(self,descriptor,args,before,after,waiting=False):
        self.sequence+=1;key=self.key(descriptor);tool=descriptor['tool']
        if tool in {'list_apps','list_windows','get_screen_size'}:
            before={**self.previous_reads.get(key,{}),**before};self.previous_reads[key]=after.copy()
        changed=any(k not in before or before[k]!=v for k,v in after.items())
        if changed:
            outcome='changed_or_new_evidence'
            self.warned={k:w for k,w in self.warned.items() if w['scope']!=scope(descriptor)}
            for item in self.window:
                if item['scope']==scope(descriptor):item['outcome']='superseded'
        elif waiting:outcome='waiting'
        elif observable(tool,args,after):outcome='known_no_change'
        else:outcome='unobservable'
        self.window.append({'key':key,'scope':scope(descriptor),'outcome':outcome})
        eligible={'known_no_change','unobservable'}
        count=sum(r['key']==key and r['outcome'] in eligible for r in self.window)
        warning=None
        if outcome in eligible and count>=self.threshold and key not in self.warned:
            uncertain=outcome=='unobservable'
            warning={'status':'warning','classification':'repeated_without_new_evidence' if uncertain else 'known_no_progress',
                     'intent':descriptor,'repeat_count':count,'window_size':self.window.maxlen,
                     'reason':('Repeated attempts yielded no new evidence; focus/effect is unobservable, not proven failed.' if uncertain
                               else 'Repeated action on the same target has no observed relevant change or new evidence.'),
                     'next':'Choose a different strategy, inspect new evidence, or ask_human. Repeating this intent again will pause before dispatch.'}
            self.warned[key]={'scope':scope(descriptor),'sequence':self.sequence,'feedback':warning}
        self._expire()
        return {'outcome':outcome,'repeat_count':count,'window_size':self.window.maxlen,'intent':descriptor,'warning':warning}
