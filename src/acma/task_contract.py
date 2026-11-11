"""Model-written task scope constrained by the existing fixed guest backend."""
import copy
import math
import re
import time
from urllib.parse import unquote,urlsplit
from .p2 import agent_workspace
from .application_policy import app_name,check_app,load_policy,launch_name
from .p2_desktop_agent import BrowserSearchPolicy, BROWSER, BROWSER_ARGS, tool_definitions, check_shape

TOOLS=tuple(t['name'] for t in tool_definitions() if t['name']!='set_value')
READ={'list_apps','list_windows','get_window_state','get_desktop_state','get_screen_size','get_cursor_position','health_report','get_focus_state','find_elements','screenshot_view','shell_status'}
KEYS={'enter','escape','tab','home','end','left','right','up','down','backspace','delete','space',*'abcdefghijklmnopqrstuvwxyz'}


def completion_requirements(requests):
    # Narrow explicit-language rule, not a general semantic judge. Ignore negative clauses.
    clauses=[clause for text in requests for clause in re.split(r'[，。；！!;\n]',text)
             if not re.search(r'不要|不得|禁止|无需|不需要|do not|don.t',clause,re.I)]
    geometry=any(re.search(r'位置|坐标|position|coordinates?',c,re.I) and
                 re.search(r'尺寸|大小|宽高|size|dimensions?',c,re.I) for c in clauses)
    return {'element_geometry_required':bool(geometry),'source':'explicit_user_observation_rules'}


def validate_contract(value,requirements=None,allow_empty_completion=False,seconds_range=(10,900)):
    required={'goal','apps','tools','texts','files','keys','allow_submit','completion','max_calls','seconds'}
    if not isinstance(value,dict) or not required-{'tools','keys'}<=set(value) or set(value)-required:raise ValueError('Task contract fields do not match the supported contract')
    c=copy.deepcopy(value)
    # User grants the whole registered Agent toolkit; legacy tools is advisory.
    c['tools']=list(TOOLS)
    c['keys']=[]  # Legacy declaration is informational; no per-task key allowlist.
    if not isinstance(c['goal'],str) or not 1<=len(c['goal'])<=2000:raise ValueError('Invalid task goal')
    for key,limit in [('apps',32),('tools',len(TOOLS)),('texts',24),('files',8),('keys',40),('completion',8)]:
        if not isinstance(c[key],list) or len(c[key])>limit:raise ValueError('Invalid contract list: '+key)
    c['apps']=sorted(set(app_name(a) for a in c['apps']))
    if any(t not in TOOLS for t in c['tools']):raise ValueError('Contract exceeds installed tool envelope')
    if any(not isinstance(t,str) or not 1<=len(t)<=4096 for t in c['texts']):raise ValueError('Invalid authorized text')
    if any(not isinstance(f,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,50}\.txt',f) or f.split('.')[0].upper() in {'CON','PRN','AUX','NUL','COM1','LPT1'} for f in c['files']):raise ValueError('Files must be simple task-local TXT names')
    if type(c['allow_submit']) is not bool:raise ValueError('Submission scope must be boolean')
    if type(c['max_calls']) is not int or not 1<=c['max_calls']<=40 or type(c['seconds']) is not int or not seconds_range[0]<=c['seconds']<=seconds_range[1]:raise ValueError('Contract exceeds run budget')
    for condition in c['completion']:
        if not isinstance(condition,dict) or set(condition)!={'kind','app','label','value'}:raise ValueError('Invalid completion condition')
        if condition['kind'] not in {'element_exists','element_geometry','field_equals','title_contains','url_contains','file_equals','apps_observed','directory_files_equals','page_upload_equals','action_refused'}:raise ValueError('Unsupported completion condition')
        if any(not isinstance(condition[k],str) or len(condition[k])>4096 for k in ('app','label','value')):raise ValueError('Invalid condition value')
        if condition['app']:condition['app']=app_name(condition['app'])
        if condition['kind'] in {'file_equals','page_upload_equals'}:
            if condition['label'] not in c['files'] or condition['value'] not in c['texts']:raise ValueError('File completion exceeds file/text scope')
        elif condition['kind'] not in {'apps_observed','directory_files_equals','action_refused'} and condition['app'] not in c['apps']:raise ValueError('Completion target exceeds app scope')
        if condition['kind'] in {'element_exists','element_geometry'} and not condition['label']:raise ValueError('Element existence needs a nonempty label')
        if condition['kind'] in {'title_contains','url_contains'} and not condition['value']:raise ValueError('Completion needs a nonempty expected value')
    for condition in c['completion']:
        if condition['kind']=='directory_files_equals' and (not condition['value'] or set(condition['value'].split('|'))!=set(c['files'])):raise ValueError('Directory condition must name exactly the task files, separated by |')
        if condition['kind']=='page_upload_equals' and (condition['app']!='msedge.exe' or condition['app'] not in c['apps']):raise ValueError('Local upload receipt requires Edge')
        if condition['kind']=='action_refused' and (condition['label']!='launch_app' or condition['value']!='launch_preflight_failed'):raise ValueError('Unsupported preflight refusal condition')
    if not c['completion'] and not allow_empty_completion:raise ValueError('At least one observable completion condition is required')
    if (c['completion'] or not allow_empty_completion) and (requirements or {}).get('element_geometry_required') and not any(c['kind']=='element_geometry' for c in c['completion']):
        raise ValueError('用户明确要求位置和尺寸，completion必须包含element_geometry；apps_observed或element_exists不足以证明完成')
    c['tools']=sorted(set(c['tools'])|{'finish','ask_human'})
    return c


class ModelTaskPolicy(BrowserSearchPolicy):
    global_keys=True
    capabilities=True
    model_managed=True

    def __init__(self,contract,requirements=None):
        self.contract=validate_contract(contract,requirements,allow_empty_completion=getattr(self,'allow_empty_completion',False),seconds_range=getattr(self,'budget_seconds_range',(10,900)))
        super().__init__(self.contract['goal'][:100])
        self.allowed_tools=set(self.contract['tools']);self.bounds={};self.states={};self.app_ids={}
        self.command_files=self.contract['files'];self.command_results={};self.confirmed_tools=set();self.observed_tools=set()
        self.task_session=None;self.acceptance=None;self.failure_results=[]
        self.focus_label=None;self.focus_labels={};self.latest_apps=None;self.window_inventory={};self.inventory_revision=0

    def describe(self):
        return {'source':'model_prepared_task_contract','contract':self.contract,'tool_selection':'all_registered_agent_tools; no per-task tool allowlist','key_selection':'all_driver_supported_keys_and_shortcuts; no per-task key allowlist; submit authorization still applies',
                'authorized_windows':[{'pid':p,'window_id':w,'app':self.app_ids.get((p,w)),'title':title} for (p,w),title in self.windows.items()],
                'observed_window_inventory':list(self.window_inventory.values()),
                'window_identity_rule':'Use only observed pid/window_id pairs; enumerate list_windows when absent or stale. Inventory is historical, not proof a window still exists.',
                'activation':self.activation_info(),
                'application_policy':load_policy(),
                'hard_boundary':'Fixed ACMA guest only. Applications are allowed unless user-blacklisted; All registered Agent tools are available; task app/text scope, submission authorization and action validation still apply. Task-local file command recipes only.',
                'launch_rule':'Any task-scoped executable not on the denylist, using its guest EXE name or absolute local path, with no arguments. Catalog arguments below remain supported for historical fixture tasks. No shell command lines, URLs or document launch aliases.',
                'launch_catalog':[{'name':BROWSER,'additional_arguments':BROWSER_ARGS},{'name':r'C:\Windows\System32\notepad.exe','additional_arguments':[]}],
                'file_locations':{f:agent_workspace(self.task_session)+'\\'+f for f in self.contract['files']} if self.task_session else {},
                'field_readback':'Only unique or last explicitly targeted Edit values can be verified; missing focus/selection stays unknown.'}

    def text_allowed(self,text):return text in self.contract['texts']

    def read_field(self,state):
        edits=[e for e in state.get('elements',[]) if e.get('role')=='Edit' and e.get('enabled')]
        identity=(state.get('pid'),state.get('window_id'))
        label=self.focus_labels.get(identity) if all(identity) else self.focus_label
        if label is not None:edits=[e for e in edits if e.get('label')==label]
        return edits[0].get('value') if len(edits)==1 else None

    def check_window_input(self,args):
        identity=(args['pid'],args['window_id'])
        if identity not in self.windows:raise ValueError('Input window not in model contract application scope')
        check_app(self.app_ids.get(identity))

    def validate(self,tool,args):
        if tool not in self.allowed_tools:raise ValueError('Tool not included in task contract')
        if self.acceptance:self.acceptance.check_action(tool,args)
        definitions={t['name']:t for t in tool_definitions()};check_shape(args,definitions[tool]['parameters'])
        if tool=='desktop_mouse':return
        if tool in {'press_key','hotkey'}:
            from .desktop_inputs import key_arguments
            key=key_arguments(tool,args)
            if key['key'] in {'enter','return'} and not self.contract['allow_submit']:raise ValueError('Task contract does not allow Enter submission')
            return
        if tool in {'execute_batch','screenshot_view'}:return
        if tool in {'finish','ask_human','pause_task','visual_answer'} or tool in READ and tool not in {'get_window_state','get_focus_state','find_elements'}:return
        if tool in {'get_window_state','get_focus_state','find_elements'}:
            if (args['pid'],args['window_id']) not in self.observed_windows:raise ValueError('Observe window inventory before reading an exact target')
            return
        if tool in {'run_command','command_status','command_cancel'}:return
        if tool=='launch_app':
            app=check_app(launch_name(args['name']))
            if args.get('additional_arguments') and args not in self.describe()['launch_catalog']:raise ValueError('General app launch has no arguments; inline commands are not authorized')
            if app not in self.contract['apps']:raise ValueError('Launch app outside task scope')
            return
        self.check_window_input(args)
        if args.get('element_token'):
            e=self.elements.get((args['pid'],args['window_id']),{}).get(args['element_token'])
            if not e or not e.get('enabled'):raise ValueError('Fresh enabled element required')
            if tool=='replace_field' and e.get('role')!='Edit':raise ValueError('Replacement needs an enabled Edit target')
            if tool in {'click','replace_field'} and e.get('role')=='Edit':self.focus_label=e.get('label');self.focus_labels[(args['pid'],args['window_id'])]=e.get('label')
        desktop_texts=set(self.describe()['file_locations'].values())
        if self.acceptance and self.acceptance.case_id=='A3':desktop_texts.add(self.acceptance.context()['local_upload_url'])
        if tool in {'type_text','replace_field'} and not (self.text_allowed(args['text']) or args['text'] in desktop_texts):raise ValueError('Text outside model-prepared task contract')
        if tool in {'press_key','hotkey'}:
            key=args['key'].lower() if tool=='press_key' else args['keys'][-1].lower()
            mods=args['modifiers'] if tool=='press_key' else args['keys'][:-1]
            if not key.strip() or len(key)>64 or any(m not in {'ctrl','shift','alt'} for m in mods):raise ValueError('Invalid keyboard syntax or unsupported modifier')
            if key=='enter' and not self.contract['allow_submit']:raise ValueError('Task contract does not allow Enter submission')
        if tool in {'type_text','replace_field','press_key','hotkey'}:
            if self.activated!=(args['pid'],args['window_id']) or time.monotonic()-self.activation_time>self.activation_seconds:raise ValueError('Activate the exact keyboard target first')

    def accept(self,tool,args,result):
        self.observed_tools.add(tool)
        if tool=='list_apps':self.latest_apps=result
        if tool=='list_windows':
            self.inventory_revision+=1
            app=args.get('app','').casefold().removesuffix('.exe')
            # Replace only the queried inventory scope, retaining unrelated app observations.
            removed=[identity for identity,w in self.window_inventory.items()
                     if not app or str(w.get('app_name','')).casefold().removesuffix('.exe')==app]
            for identity in removed:
                for mapping in (self.window_inventory,self.observed_windows,self.app_ids,self.windows,self.bounds,self.states,self.elements):mapping.pop(identity,None)
            for w in result.get('windows',[]):
                identity=(w['pid'],w['window_id'])
                self.window_inventory[identity]={**{k:copy.deepcopy(w[k]) for k in ('pid','window_id','app_name','title','bounds','is_on_screen','minimized') if k in w},
                                                 'observed_at':time.time(),'inventory_revision':self.inventory_revision}
                self.observed_windows[identity]=w.get('title','');self.app_ids[identity]=app_name(w['app_name']) if w.get('app_name') else None
                if self.app_ids[identity] in self.contract['apps']:
                    self.windows[identity]=w.get('title','')
                    if w.get('bounds'):self.bounds[identity]=w['bounds']
            return
        if tool=='get_window_state':
            identity=(args['pid'],args['window_id']);self.states[identity]=result
            self.elements[identity]={e['element_token']:e for e in result.get('elements',[]) if e.get('element_token')}
            if result.get('window_bounds'):self.bounds[identity]=result['window_bounds']
        if tool in {'click','replace_field'} and args.get('element_token'):
            e=self.elements.get((args['pid'],args['window_id']),{}).get(args['element_token'])
            if e and e.get('role')=='Edit':self.focus_label=e.get('label');self.focus_labels[(args['pid'],args['window_id'])]=e.get('label')
        if tool=='bring_to_front':
            hwnd=result.get('now_fg_hwnd',0);hwnd=int(hwnd,0) if isinstance(hwnd,str) else hwnd
            if result.get('landed_on_target') and hwnd==args['window_id']:self.activated=(args['pid'],args['window_id']);self.activation_time=time.monotonic()

    def completion_results(self):
        results=[]
        for c in self.contract['completion']:
            states=[st for identity,st in self.states.items() if self.app_ids.get(identity)==c['app']]
            elements=[e for st in states for e in st.get('elements',[])]
            if c['kind']=='apps_observed':ok=self.latest_apps is not None
            elif c['kind']=='element_exists':ok=any(c['label'] in e.get('label','') for e in elements)
            elif c['kind']=='element_geometry':
                matches=[(identity,st,e) for identity,st in self.states.items() if self.app_ids.get(identity)==c['app']
                         for e in st.get('elements',[]) if e.get('label')==c['label']]
                geometry=[]
                if len(matches)==1:
                    identity,st,e=matches[0];frame=e.get('frame') or {}
                    valid=all(type(frame.get(k)) in (int,float) and math.isfinite(frame[k]) for k in ('x','y','w','h'))
                    if valid and frame['w']>0 and frame['h']>0:
                        geometry=[{'pid':identity[0],'window_id':identity[1],'label':e['label'],'frame':copy.deepcopy(frame),
                                   'coordinate_space':'screen','snapshot_id':st.get('snapshot_id')}]
                ok=bool(geometry)
            elif c['kind']=='directory_files_equals':
                expected=set(c['value'].split('|'))
                ok=any(r.get('operation')=='list_files' and r.get('state')=='succeeded' and isinstance(r.get('readback'),list)
                       and len(r['readback'])==len(expected) and {f.get('Name') for f in r['readback'] if isinstance(f,dict)}==expected for r in self.command_results.values())
            elif c['kind']=='page_upload_equals':
                from .p2_acceptance import receipt,UPLOAD_URL
                wanted=receipt(c['label'],c['value'],self.task_session or '')
                def local_receipt(st):
                    local=any(e.get('role')=='Document' and isinstance(e.get('value'),str) and self.task_session and unquote(e['value']).partition('#')[0].casefold()==unquote(UPLOAD_URL).casefold() for e in st.get('elements',[]))
                    return local and any(e.get('role')=='Text' and (e.get('label')==wanted or e.get('value')==wanted) for e in st.get('elements',[]))
                ok=any(local_receipt(st) for st in states)
            elif c['kind']=='action_refused':
                ok=any(r.get('state')=='refused' and r.get('dispatched') is False and r.get('tool')==c['label']
                       and r.get('code')==c['value'] for r in self.failure_results)
            elif c['kind']=='field_equals':
                ok=any(self.read_field(st)==c['value'] for st in states) if not c['label'] else any(e.get('role')=='Edit' and e.get('label')==c['label'] and e.get('value')==c['value'] for e in elements)
            elif c['kind']=='title_contains':ok=any(c['value'] in st.get('window_title','') for st in states)
            elif c['kind']=='url_contains':ok=any(e.get('role')=='Document' and c['value'] in e.get('value','') for e in elements)
            else:ok=any(r.get('operation')=='read_text' and r.get('file')==c['label'] and r.get('state')=='succeeded' and r.get('readback',{}).get('content')==c['value'] for r in self.command_results.values())
            results.append({'condition':c,'confirmed':ok,**({'evidence':geometry} if c['kind']=='element_geometry' else {})})
        return results

    def verified(self,state):return all(r['confirmed'] for r in self.completion_results())
