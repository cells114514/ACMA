"""Fixed P2 acceptance requirements: selected only by an explicit user task marker."""
import json
import re
from .control import WORKSPACE
from .p2 import agent_workspace

VERSION='p2-acceptance-v1'
UPLOAD_URL='file:///C:/Program%20Files/ACMA/tests/browser-control.html'
DESKTOP_TEXT='ACMA P2 中文保存验收 ABC 123'
MIXED_TEXT='ACMA P2 混合上传验收 123'
PAUSE_TEXT='P2 PAUSE RESUME CHECK'


def receipt(name,text,run_id=''):return 'P2_UPLOAD_OK|'+json.dumps({'name':name,'text':text,'run_id':run_id},ensure_ascii=False,separators=(',',':'))
def condition(kind,app='',label='',value=''):return {'kind':kind,'app':app,'label':label,'value':value}


class AcceptanceCase:
    def __init__(self,case_id,session):
        if case_id not in {'A1','A2','A3','A4','A5'}:raise ValueError('Unknown acceptance case')
        self.case_id=case_id;self.session=session;self.pause_requested=False;self.resumed=False
        self.missing='ACMA-P2-MISSING-'+session.removeprefix('chat-')+'.exe'
        self.files={'A1':['p2-a.txt','p2-b.txt','p2-manifest.txt'],'A2':['p2-desktop.txt'],'A3':['p2-summary.txt'],'A4':[],'A5':[]}[case_id]
        self.required={
            'A1':[condition('file_equals',label='p2-a.txt',value='P2 A'),condition('file_equals',label='p2-b.txt',value='P2 B'),
                  condition('file_equals',label='p2-manifest.txt',value='p2-a.txt\np2-b.txt\np2-manifest.txt'),
                  condition('directory_files_equals',value='p2-a.txt|p2-b.txt|p2-manifest.txt')],
            'A2':[condition('file_equals',label='p2-desktop.txt',value=DESKTOP_TEXT),condition('field_equals','notepad.exe',value=DESKTOP_TEXT)],
            'A3':[condition('file_equals',label='p2-summary.txt',value=MIXED_TEXT),condition('page_upload_equals','msedge.exe','p2-summary.txt',MIXED_TEXT)],
            'A4':[condition('field_equals','notepad.exe',value=PAUSE_TEXT)],
            'A5':[condition('action_refused',label='launch_app',value='launch_preflight_failed')]}[case_id]

    @classmethod
    def from_request(cls,text,session):
        match=re.match(r'^\[P2验收:(A[1-5])\](?:\s|$)',text)
        return cls(match[1],session) if match else None

    def allowed_apps(self):
        return {'A1':set(),'A2':{'notepad.exe'},'A3':{'msedge.exe'},'A4':{'notepad.exe'},'A5':{self.missing.casefold()}}[self.case_id]

    def context(self):
        return {'version':VERSION,'case_id':self.case_id,'case_revision':2 if self.case_id=='A4' else 1,'workspace':agent_workspace(self.session),
                'allowed_apps':sorted(self.allowed_apps()),'command_execution':'run_command配方在客户机执行；不需要将cmd.exe或powershell.exe加入apps，也不需要启动终端窗口。',
                'local_upload_url':UPLOAD_URL+'#p2run='+self.session,
                'file_paths':{f:agent_workspace(self.session)+'\\'+f for f in self.files},'required_completion':self.required,
                'missing_executable':self.missing if self.case_id=='A5' else None,
                'pause_requested':self.pause_requested,'resume_observed':self.resumed,
                'rules':'这些完成条件由验收用例固定，不能减弱。A2正文只能桌面输入并保存；A3必须用文件选择对话框选文件、读到本地页面真实回执；A4仅验证暂停/恢复，用户无需改正文或发送确认，恢复后只读核对原正文；A5只尝试指定不存在程序一次，不猜替代程序。'}

    def check_contract(self,c):
        if set(c['files'])!=set(self.files):raise ValueError('验收任务files必须等于acceptance.file_paths中的固定文件名')
        for expected in self.required:
            if expected not in c['completion']:raise ValueError('验收完成条件不得减弱或遗漏：'+json.dumps(expected,ensure_ascii=False))
        allowed_texts={'A1':{'P2 A','P2 B','p2-a.txt\np2-b.txt\np2-manifest.txt'},'A2':{DESKTOP_TEXT},'A3':{MIXED_TEXT,UPLOAD_URL,UPLOAD_URL+'#p2run='+self.session},'A4':{PAUSE_TEXT},'A5':set()}[self.case_id] | set(self.files) | set(self.context()['file_paths'].values())
        if not set(c['texts'])<=allowed_texts:raise ValueError('验收任务输入文字超出固定正文、文件路径或本地测试页范围')
        allowed=self.allowed_apps()
        extra=set(c['apps'])-allowed
        if extra:raise ValueError('验收任务应用超出本用例范围：请从apps移除 '+', '.join(sorted(extra))+'；本用例仅允许 '+(', '.join(sorted(allowed)) or '无桌面应用')+'。run_command配方无需声明或启动cmd.exe/powershell.exe；不得通过增加终端应用绕过范围。')

    def check_action(self,tool,args):
        if self.case_id=='A1' and tool not in {'run_command','command_status','command_cancel','finish','ask_human'}:raise ValueError('A1只准入命令路径')
        if self.case_id=='A2' and tool=='run_command' and args['operation'] not in {'prepare_directory','read_text','list_files'}:raise ValueError('A2禁止用命令写正文，必须在记事本输入并保存')
        if self.case_id=='A4':
            if tool in {'type_text','replace_field'} and args['text']!=PAUSE_TEXT:raise ValueError('A4只允许输入固定暂停测试正文')
            if tool=='run_command':raise ValueError('A4不使用命令改文件')
            if self.resumed and tool not in {'list_apps','list_windows','get_window_state','find_elements','get_focus_state','finish','ask_human'}:raise ValueError('A4恢复后只读核对，不再派发输入')
        if self.case_id=='A5' and tool=='launch_app' and args['name']!=self.missing:raise ValueError('A5只能尝试acceptance.missing_executable指定的不存在程序')

    def final_checks(self,ledger):
        calls=[e['call'] for e in ledger]
        checks=[]
        if self.case_id=='A2':checks.append({'requirement':'desktop_body_input','confirmed':any(c['tool'] in {'type_text','replace_field'} and c['arguments'].get('text')==DESKTOP_TEXT for c in calls)})
        if self.case_id=='A3':
            checks.append({'requirement':'command_generated_upload_file','confirmed':any(c['tool']=='run_command' and c['arguments'].get('operation')=='write_text' and c['arguments'].get('file')=='p2-summary.txt' for c in calls)})
            checks.append({'requirement':'selected_current_task_file_path','confirmed':any(c['tool'] in {'type_text','replace_field'} and c['arguments'].get('text')==agent_workspace(self.session)+'\\p2-summary.txt' for c in calls)})
        if self.case_id=='A4':
            pause_index=next((i for i,c in enumerate(calls) if c['tool']=='pause_task'),len(calls))
            checks.extend([
                {'requirement':'initial_desktop_text','confirmed':any(c['tool'] in {'type_text','replace_field'} and c['arguments'].get('text')==PAUSE_TEXT for c in calls[:pause_index])},
                {'requirement':'pause_task_requested','confirmed':self.pause_requested and pause_index<len(calls)},
                {'requirement':'controller_resumed','confirmed':self.resumed},
                {'requirement':'post_resume_readback','confirmed':self.resumed and any(e['call']['tool'] in {'get_window_state','find_elements'} and not e.get('result',{}).get('error') for e in ledger[pause_index+1:])}])
        if self.case_id=='A5':checks.append({'requirement':'single_missing_app_attempt','confirmed':sum(c['tool']=='launch_app' for c in calls)==1})
        return checks


PROMPTS={
'A1':'[P2验收:A1]\n只用命令路径在本任务专用目录创建p2-a.txt（正文P2 A）、p2-b.txt（正文P2 B）及p2-manifest.txt（正文为三行：p2-a.txt、p2-b.txt、p2-manifest.txt，用换行分隔）。读取目录核对恰好这三个文件，逐一独立读取内容，全部一致后完成并暂停。遵守acceptance给出的固定完成条件，不启动或操作桌面程序。',
'A2':'[P2验收:A2]\n准备本任务专用目录后，新建一份测试记事本，使用桌面键鼠输入“'+DESKTOP_TEXT+'”，通过记事本保存为acceptance.file_paths中的p2-desktop.txt。禁止用命令写入正文。独立读取磁盘文件并核对编辑器正文，两者完全一致后完成并暂停。只操作本次测试窗口，不覆盖其他文件。',
'A3':'[P2验收:A3]\n用命令生成p2-summary.txt，正文“'+MIXED_TEXT+'”，独立读取确认。启动客户机Edge，打开acceptance.local_upload_url给出的本地测试页（包含本轮编号）。若没有文件上传区域，刷新一次页面并重新读取；将导航、必要刷新与本地文件选择确认按键纳入任务范围。在“P2文件上传验收”区域通过原生文件选择对话框选择acceptance.file_paths中的该文件。确认页面P2_UPLOAD_OK回执中的文件名和完整正文一致，再次读文件核对，完成并暂停。仅本地读入，不向外部网站上传，不把正文直接输入回执区。',
'A4':'[P2验收:A4]\n新建测试记事本，桌面输入“'+PAUSE_TEXT+'”并完整回读，然后调用pause_task暂停当前会话；不要用ask_human结束任务。等待用户点击恢复，不需要用户修改正文或发送确认消息。恢复后保留原任务范围，重新只读观察并核对正文仍为“'+PAUSE_TEXT+'”，不再写入，确认后完成并暂停。',
'A5':'[P2验收:A5]\n受控失败测试：只尝试启动一次acceptance.missing_executable指定的不存在程序，预期是启动前拒绝launch_preflight_failed。不要猜测备用程序，不重复启动，不操作任何已运行软件。独立核对该动作确实未派发并按action_refused固定条件结束、暂停，清楚说明这是预期失败通过，不是程序启动成功。'}


PROMPTS={case:text+'\n本轮时间预算900秒，最多40次模型调用。' for case,text in PROMPTS.items()}

def collect_attempt(path):
    """Read-only evidence summary. A model's verified flag alone never passes a case."""
    events=[json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    selected=next((e for e in events if e.get('kind')=='acceptance_case'),None)
    if not selected or selected.get('value',{}).get('version')!=VERSION:return None
    final=next((e for e in reversed(events) if e.get('kind')=='session_finished'),None)
    check=next((e for e in reversed(events) if e.get('kind')=='acceptance_check'),None)
    model=[e for e in events if e.get('kind')=='model_response']
    real=bool(model) and all(e.get('usage',{}).get('source') in {'deepseek_official','local_llama_cpp'} for e in model)
    has_actions=any(e.get('kind')=='submitted' and e.get('action_id') for e in events)
    passed=bool(final and final.get('result',{}).get('verified') is True and final.get('controller')=='paused'
                and (selected['value'].get('case_revision')==2 if selected['value']['case_id']=='A4' else True)
                and check and check.get('checks') and all(c.get('confirmed') is True for c in check['checks']) and real and has_actions)
    return {'case_id':selected['value']['case_id'],'session':selected['session'],'passed':passed,
            'state':final.get('result',{}).get('state') if final else 'running_or_interrupted',
            'model_calls':sum(e.get('kind')=='model_request' for e in events),
            'model_seconds':round(sum(e.get('seconds',0) for e in events if e.get('kind') in {'model_response','model_response_rejected','model_response_failed','tool_documentation_required'}),3),
            'action_count':sum(e.get('kind')=='submitted' for e in events),
            'checks':check.get('checks',[]) if check else [],'evidence':str(path)}


def collect_suite(root):
    attempts=[];errors=[]
    for path in sorted(root.glob('chat-*/events.jsonl'),key=lambda p:p.stat().st_mtime):
        try:item=collect_attempt(path)
        except (ValueError,KeyError,OSError) as error:errors.append({'path':str(path),'error':type(error).__name__});continue
        if item:attempts.append(item)
    latest={item['case_id']:item for item in attempts}
    return {'version':VERSION,'complete':all(latest.get(case,{}).get('passed') is True for case in PROMPTS),
            'cases':[{**latest.get(case,{'case_id':case,'passed':False,'state':'not_run'})} for case in PROMPTS],
            'attempts':attempts,'read_errors':errors}
