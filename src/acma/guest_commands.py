"""Generic PowerShell and explicit durable background jobs on the fixed guest."""
import json
import math
import ntpath
import re
import time

TERMINAL={'succeeded','failed','timed_out','cancelled','stopped','refused'}


def definitions(legacy):
    def obj(properties,required):return {'type':'object','properties':properties,'required':required,'additionalProperties':False}
    common={'command':{'type':'string','minLength':1,'maxLength':16000},'cwd':{'type':'string'},
            'env':{'type':'object','additionalProperties':{'type':'string'}},'output_limit_bytes':{'type':'integer','minimum':256,'maximum':65536}}
    regular=obj({**common,'timeout_seconds':{'type':'number','minimum':.1,'maximum':120},'wait_seconds':{'type':'number','minimum':0,'maximum':30}},['command'])
    background=obj({**common,'timeout_seconds':{'anyOf':[{'type':'number','minimum':.1,'maximum':2147483},{'type':'null'}]}},['command'])
    status=obj({'shell_id':{'type':'string'},'stdout_offset':{'type':'integer','minimum':0},'stderr_offset':{'type':'integer','minimum':0},'max_bytes':{'type':'integer','minimum':4,'maximum':65536}},['shell_id'])
    return [
        {'name':'run_command','description':'通过SSH在固定客户机执行完整PowerShell命令/多行脚本，默认任务目录及UTF-8，支持env、超时、短等待异步返回；退出码0不等于目标完成，文件/系统任务优先命令并独立核对。保留旧operation配方兼容。','parameters':{'anyOf':[regular,legacy]}},
        {'name':'shell_start','description':'在客户机启动长期后台PowerShell脚本，返回shell_id。默认无运行时限，跨SSH断开和Agent任务到期继续运行；由shell_status读取增量输出、shell_stop请求结束，不重复启动。','parameters':background},
        {'name':'shell_status','description':'凭shell_id只读查询原后台进程及分段输出，offset为UTF-8字节位置，返回next_offsets；不会启动或恢复Shell。','parameters':status},
        {'name':'shell_stop','description':'请求停止指定shell_id及其子进程；只代表停止请求，随后shell_status确认实际退出，不回滚已发生效果。','parameters':obj({'shell_id':{'type':'string'}},['shell_id'])}]


def validate_parameters(args,background=False):
    allowed={'command','cwd','env','output_limit_bytes','timeout_seconds'}| (set() if background else {'wait_seconds'})
    if set(args)-allowed or not isinstance(args.get('command'),str) or not 1<=len(args['command'])<=16000 or '\0' in args['command']:raise ValueError('Full guest PowerShell command required, at most 16000 characters')
    cwd=args.get('cwd')
    if cwd is not None and (not isinstance(cwd,str) or not re.match(r'^[A-Za-z]:[\\/]',cwd) or '\0' in cwd or not ntpath.isabs(cwd)):raise ValueError('cwd must be a guest absolute drive path')
    env=args.get('env',{})
    if not isinstance(env,dict) or len(env)>64 or any(not isinstance(k,str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}',k) or not isinstance(v,str) or '\0' in v or len(v)>4096 for k,v in env.items()) or sum(len(k)+len(v) for k,v in env.items())>16000:raise ValueError('Invalid process-only environment')
    if len({k.casefold() for k in env})!=len(env):raise ValueError('Environment names are case-insensitive on Windows')
    timeout=args.get('timeout_seconds',None if background else 30)
    if timeout is None and not background or timeout is not None and (type(timeout) not in (int,float) or not math.isfinite(timeout) or not .1<=timeout<=(2147483 if background else 120)):raise ValueError('Invalid guest command timeout')
    wait=args.get('wait_seconds',3)
    if not background and (type(wait) not in (int,float) or not math.isfinite(wait) or not 0<=wait<=30):raise ValueError('Invalid wait_seconds')
    limit=args.get('output_limit_bytes',65536 if background else 32768)
    if type(limit) is not int or not 256<=limit<=65536:raise ValueError('Invalid output_limit_bytes')


def shells(store,limit=10):
    with store.db() as db:
        rows=db.execute("SELECT id,task_id,submitted,state,result FROM actions WHERE json_extract(spec,'$.command_v2')=1 AND json_extract(spec,'$.background')=1 ORDER BY submitted DESC LIMIT ?",(limit,)).fetchall()
    return [{'shell_id':r['id'],'origin_task_id':r['task_id'],'created_at':r['submitted'],'start_action_state':r['state'],
        'last_observed_state':json.loads(r['result'] or '{}').get('last_shell_state'),'instruction':'Startup/last observation only; query shell_status for live process state.'} for r in rows]


class GuestCommands:
    def __init__(self,bridge):self.bridge=bridge;self.store=bridge.control

    def generic(self,action_id):
        try:return self.store.get(action_id)['spec'].get('command_v2') is True
        except KeyError:return False

    def run(self,args,background=False):
        validate_parameters(args,background)
        b=self.bridge
        from .control import VM_ID
        from .p2 import agent_workspace
        signature=json.dumps(args,sort_keys=True)
        jobs=b.engine.agent.command_jobs
        if any(j.get('generic') and j.get('signature')==signature and j.get('background',False)==background and ((self.store.get(identifier).get('result') or {}).get('last_shell_state') not in TERMINAL if background else self.store.get(identifier)['state'] not in TERMINAL) for identifier,j in jobs.items()):raise ValueError('Command already submitted and not safely repeatable; query original action_id/shell_id')
        timeout=args.get('timeout_seconds',None if background else 30)
        milliseconds=0 if timeout is None else int(1000*timeout)
        if not background:milliseconds=min(milliseconds,max(100,int(b.remaining()*1000)))
        spec={'vm_id':VM_ID,'kind':'command','command_v2':True,'background':background,'script':args['command'],
              'cwd':args.get('cwd',agent_workspace(b.task_id)),'env':args.get('env',{}),'timeout_ms':milliseconds,'output_limit':args.get('output_limit_bytes',65536 if background else 32768)}
        action=b.engine.dispatcher.submit(spec,b.task_id)
        jobs[action]={'generic':True,'background':background,'signature':signature,'origin_run_id':b.run_id}
        b.emit({'kind':'submitted','tool':'shell_start' if background else 'run_command','action_id':action})
        if background:
            row=b.engine.dispatcher.wait(action,b.deadline())
            if row['state']!='succeeded':return {**self.response(row),'shell_id':action}
            return {**self.response(row),'shell_id':action,'state':'succeeded','shell_state':(row.get('result') or {}).get('state','starting'),
                    'persistent':True,'verification':{'status':'waiting'},'instruction':'后台脚本已登记；任务结束不会终止它。使用shell_status核对进程，shell_stop后仍需确认退出；不要重复启动。'}
        until=time.monotonic()+min(args.get('wait_seconds',3),b.remaining())
        while time.monotonic()<until:
            b.check_budget();row=self.store.get(action)
            if row['state'] in TERMINAL|{'unknown'}:break
            time.sleep(min(.1,max(0,until-time.monotonic())))
        return self.response(self.store.get(action))

    def response(self,row):
        value=row.get('result') or {};state=row['state'];identity=row.get('identity') or {}
        out={'action_id':row['id'],'state':state,'dispatch':{'submitted':True,'dispatched':value.get('dispatched',False if state in {'queued','refused','cancelled'} else None),'started':value.get('process_started',False if state in {'queued','refused','cancelled'} else None)},
             'target':{'vm_id':row['spec']['vm_id'],'computer':value.get('computer'),'user_sid':value.get('user_sid'),'cwd':value.get('cwd',row['spec'].get('cwd')),'shell':'powershell'},
             'origin':{'task_id':row['task_id'],'run_id':identity.get('run_id'),'step_id':identity.get('step_id')},
             'exit_code':value.get('exit_code'),'stdout':value.get('stdout',''),'stderr':value.get('stderr',''),
             'output':{'stdout_truncated':bool(value.get('stdout_truncated',value.get('output_truncated',False))),'stderr_truncated':bool(value.get('stderr_truncated',value.get('output_truncated',False))),
                       'stdout_bytes':value.get('stdout_bytes',len(value.get('stdout','').encode('utf-8'))),'stderr_bytes':value.get('stderr_bytes',len(value.get('stderr','').encode('utf-8')))},
             'timing':{'submitted_at':row['submitted'],'started_at':value.get('started_at'),'finished_at':value.get('finished_at'),'elapsed_seconds':value['elapsed_ms']/1000 if value.get('elapsed_ms') is not None else None},
             'termination':{'cancel_requested':self.store.command_cancel_requested(row['id']),'timed_out':bool(value.get('timed_out')),'exit_confirmed':bool(value.get('exit_confirmed')),'tree_terminated':bool(value.get('tree_terminated'))},'error':value.get('error'),'result_json':None,
             'verification':{'status':'confirmed' if state=='succeeded' else 'waiting' if state in {'queued','running'} else 'unknown' if state=='unknown' else 'mismatch'}}
        out['output'].update(stdout_retained_bytes=value.get('stdout_retained_bytes',len(out['stdout'].encode('utf-8'))),stderr_retained_bytes=value.get('stderr_retained_bytes',len(out['stderr'].encode('utf-8'))))
        if out['stdout'] and not any(out['output'][k] for k in ('stdout_truncated','stderr_truncated')):
            try:out['result_json']=json.loads(out['stdout'])
            except ValueError:pass
        if state in {'queued','running','unknown'}:out['instruction']='查询原action_id；未结束或结果未知不重复执行，不视为目标完成。'
        return out

    def status(self,action_id):
        row=self.store.get(action_id)
        if not row['spec'].get('command_v2'):raise ValueError('Not a generic command')
        if row['spec'].get('background'):raise ValueError('Use shell_status for a persistent Shell')
        if row['state']=='unknown':
            from .control import VM_ID
            action=self.bridge.engine.dispatcher.submit({'vm_id':VM_ID,'kind':'observe','tool':'shell_status','arguments':{'shell_id':action_id,'resource_kind':'command'}},self.bridge.task_id)
            receipt=self.bridge.engine.dispatcher.wait(action,self.bridge.deadline());value=receipt.get('result') or {}
            if receipt['state']=='succeeded':
                state=value.get('shell_state','unknown');value.pop('shell_state',None)
                if state in TERMINAL and value.get('exit_confirmed'):
                    self.store.finish(action_id,state,value);row=self.store.get(action_id)
                else:row={**row,'state':state,'result':value}
        return self.response(row)

    def cancel(self,action_id):
        row=self.store.get(action_id)
        if row['state']!='unknown':return self.store.cancel_command(action_id,row['task_id'])
        from .control import VM_ID
        action=self.bridge.engine.dispatcher.submit({'vm_id':VM_ID,'kind':'shell_control','tool':'shell_stop','arguments':{'shell_id':action_id,'resource_kind':'command'}},self.bridge.task_id)
        result=self.bridge.engine.dispatcher.wait(action,self.bridge.deadline())
        return {'action_id':action_id,'state':'cancel_requested' if result['state']=='succeeded' else 'unknown','stop_request':result.get('result'),'verification':{'status':'waiting'},'instruction':'查询原command_status确认结束；不重发原命令。'}

    def shell(self,name,args):
        identifier=args['shell_id']
        if not isinstance(identifier,str) or not re.fullmatch('[0-9a-f]{32}',identifier):raise ValueError('Invalid shell_id')
        original=self.store.get(identifier)
        if not original['spec'].get('command_v2') or not original['spec'].get('background'):raise ValueError('shell_id is not a registered persistent guest job')
        if original['state'] not in {'succeeded','unknown'}:return {**self.response(original),'shell_id':identifier,'instruction':'启动未确认；先核对原启动动作，不重启。'}
        from .control import VM_ID
        spec={'vm_id':VM_ID,'kind':'observe' if name=='shell_status' else 'shell_control','tool':name,'arguments':args}
        action=self.bridge.engine.dispatcher.submit(spec,self.bridge.task_id)
        if name=='shell_stop':self.bridge.emit({'kind':'submitted','tool':name,'action_id':action})
        row=self.bridge.engine.dispatcher.wait(action,self.bridge.deadline());value=row.get('result') or {}
        return {**value,'state':row['state'],'shell_id':identifier,'origin_task_id':original['task_id'],'query_action_id':action,
                'verification':{'status':'waiting' if name=='shell_stop' and value.get('shell_state') not in TERMINAL else 'unknown' if value.get('shell_state')=='unknown' or row['state']!='succeeded' else 'confirmed'},
                'instruction':'状态查询不启动进程；停止请求不代表已退出，必要时再次shell_status核对。'}

    def pending(self):
        if not self.bridge.engine.agent:return []
        return [identifier for identifier,j in self.bridge.engine.agent.command_jobs.items() if j.get('generic') and not j.get('background') and self.store.get(identifier)['state'] not in TERMINAL]
