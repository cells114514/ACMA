"""Global guest policy, with no model-predeclared app/text/file allowlists."""
import copy
import re
from .application_policy import app_name,check_app
from .task_contract import ModelTaskPolicy
from .p2 import agent_workspace


class AgentPolicy(ModelTaskPolicy):
    unrestricted=True
    allow_empty_completion=True
    budget_seconds_range=(1,86400) # Controller setting, never model-selected.

    def __init__(self,plan,requirements=None):
        apps={c['app'] for c in plan['completion'] if c['app']}
        files={c['label'] for c in plan['completion'] if c['kind'] in {'file_equals','page_upload_equals'}}
        for c in plan['completion']:
            if c['kind']=='directory_files_equals':files.update(c['value'].split('|'))
        contract={'goal':plan['goal'],'apps':sorted(apps),'files':sorted(files),'texts':list(dict.fromkeys(c['value'] for c in plan['completion'] if c['value'])),
                  'allow_submit':True,'completion':copy.deepcopy(plan['completion']),'max_calls':plan['max_calls'],'seconds':plan['seconds']}
        super().__init__(contract,requirements)

    def describe(self):
        value=super().describe()
        value['observed_input_windows']=value.pop('authorized_windows')
        value.update(source='global_guest_policy',contract={k:self.contract[k] for k in ('goal','completion','max_calls','seconds')},
                     hard_boundary='Fixed ACMA guest, global app denylist, observed identity/fresh references, input checks and supported task-local command recipes. No per-task app/text/key/submit allowlists.',
                     launch_rule='Any non-blacklisted supported guest executable; use observed guest path. Supported launch arguments only.',
                     key_selection='All supported keys and Enter are available; verify target, content and actual result.',
                     file_locations={f:agent_workspace(self.task_session)+'\\'+f for f in self.command_files} if self.task_session else {})
        return value

    def text_allowed(self,text):return isinstance(text,str)

    def validate(self,tool,args):
        if tool=='launch_app':
            from .application_policy import launch_name
            app=check_app(launch_name(args['name']))
            if app not in self.contract['apps']:self.contract['apps'].append(app)
        if tool=='run_command' and args.get('operation') in {'read_text','write_text'}:
            name=args.get('file','')
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,50}\.txt',name) or name.split('.')[0].upper() in {'CON','PRN','AUX','NUL','COM1','LPT1'}:raise ValueError('Supported task-local TXT basename required')
            if name not in self.command_files:self.command_files.append(name)
        super().validate(tool,args)

    def accept(self,tool,args,result):
        if tool=='list_windows':
            for w in result.get('windows',[]):
                if w.get('app_name'):
                    name=app_name(w['app_name'])
                    if name not in self.contract['apps']:self.contract['apps'].append(name)
        super().accept(tool,args,result)
