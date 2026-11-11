"""Local Tk viewer. Network and guest calls run only in the queue worker."""
import json
import threading
import queue
import uuid
from tkinter.scrolledtext import ScrolledText
import tkinter as tk
from tkinter import messagebox, ttk
from .control import Store, Worker, GuestBackend, VM_ID


def _schedule_poll(root, status, refresh, delay=500):
    """Keep viewer refresh alive and report recoverable UI/SQLite errors."""
    try:
        refresh()
    except Exception as error:
        try:
            status.set("查看器刷新失败：" + str(error)[:240])
        except tk.TclError:
            return
        delay = 1000
    try:
        root.after(delay, lambda: _schedule_poll(root, status, refresh))
    except tk.TclError:
        # The window was closed while the callback was running.
        return


def _event_belongs_to_session(event,session):
    """Restored display history cannot overwrite a newly selected task."""
    return session is None or event.get('session')==session


def cache_usage_caption(usage):
    hit=usage.get('cache_hit_tokens',0);miss=usage.get('cache_miss_tokens',0)
    return (' · 缓存命中 '+str(round(100*hit/(hit+miss),1))+'%（'+str(hit)+' tokens）') if hit+miss else ''


def main():
    from .model_session import ModelSession, RequestSettings, clean_display
    from .p3_session import PlannedSession
    from .p2_deepseek_model import DeepSeekChatModel
    root=tk.Tk();root.title('ACMA — Agent 控制台');root.geometry('1200x780');root.minsize(1000,650)
    style=ttk.Style(root)
    if 'vista' in style.theme_names():style.theme_use('vista')
    store=Store();worker=Worker(store,GuestBackend());worker_errors=[]
    def worker_run():
        try:worker.run()
        except Exception as error:worker_errors.append(str(error))
    worker_thread=threading.Thread(target=worker_run,daemon=True,name='acma-guest-worker');worker_thread.start()
    closing=[False];active=[None];agent_thread=[None];display_session=[None];ui_events=queue.Queue();events={};serial=[0];usage={'prompt_tokens':0,'completion_tokens':0,'seconds':0.0,'cache_hit_tokens':0,'cache_miss_tokens':0}
    status=tk.StringVar(value='ACMA / ACMA-GUEST');task_status=tk.StringVar(value='尚未开始任务');model_status=tk.StringVar(value='模型：DeepSeek 官方 · 按需截图');metadata=tk.StringVar(value='客户机截图；非实时视频')
    bar=ttk.Frame(root,padding=(12,8));bar.pack(fill='x')
    ttk.Label(bar,text='ACMA',font=('Microsoft YaHei UI',18,'bold')).pack(side='left');ttk.Label(bar,textvariable=status).pack(side='left',padx=20)
    def control(mode):
        try:store.control(mode)
        except (ValueError,RuntimeError) as error:messagebox.showerror('操作未执行',str(error))
    def cancel_task():
        if active[0]:active[0].cancel()
        else:control('pause_requested')
        task_status.set('已请求结束，等待当前模型请求或原子动作返回')
    for title,fn in [('暂停',lambda:control('pause_requested')),('恢复',lambda:control('resume_requested')),('结束任务',cancel_task)]:ttk.Button(bar,text=title,command=fn).pack(side='right',padx=3)
    panes=ttk.Panedwindow(root,orient='horizontal');panes.pack(fill='both',expand=True,padx=12,pady=(0,8))
    left=ttk.Frame(panes);right=ttk.Frame(panes);panes.add(left,weight=5);panes.add(right,weight=6)
    top=ttk.Frame(left);top.pack(fill='x',pady=(2,8));ttk.Label(top,text='客户机画面',font=('Microsoft YaHei UI',12,'bold')).pack(side='left')
    pending=set();image_info={};last_image=[None];root._acma_image=None
    def refresh_screen():
        if agent_thread[0] and agent_thread[0].is_alive():
            messagebox.showinfo('正在执行任务','任务期间显示 Agent 已采集的画面，不额外读取以免影响元素引用。');return
        if not pending:
            try:pending.add(store.submit({'vm_id':VM_ID,'kind':'observe','tool':'get_desktop_state','arguments':{}},'viewer-observe'))
            except Exception as error:metadata.set(str(error))
    ttk.Button(top,text='读取桌面画面',command=refresh_screen).pack(side='right')
    preview=tk.Canvas(left,background='#e8edf2',highlightthickness=0);preview.pack(fill='both',expand=True)
    preview.create_text(18,20,text='任务截图会自动显示在这里',anchor='nw',fill='#53677a')
    ttk.Label(left,textvariable=metadata,wraplength=620).pack(anchor='w',pady=6)
    rows=ttk.Treeview(left,columns=('operation','state','id'),show='headings',height=8)
    for key,title,width in [('operation','动作',150),('state','状态',100),('id','动作 ID',250)]:rows.heading(key,text=title);rows.column(key,width=width,stretch=key=='id')
    rows.pack(fill='x',pady=(5,0))
    notebook=ttk.Notebook(right);notebook.pack(fill='both',expand=True)
    chat_page=ttk.Frame(notebook,padding=8);trace_page=ttk.Frame(notebook,padding=8);scope_page=ttk.Frame(notebook,padding=8)
    notebook.add(chat_page,text='对话');notebook.add(trace_page,text='模型与工具消息');notebook.add(scope_page,text='计划与工作记忆')
    chat=ScrolledText(chat_page,wrap='word',font=('Microsoft YaHei UI',11),state='disabled',background='#fcfcfd',relief='flat');chat.pack(fill='both',expand=True)
    chat.tag_configure('user',foreground='#2457a7');chat.tag_configure('assistant',foreground='#146d70');chat.tag_configure('tool',foreground='#677787');chat.tag_configure('error',foreground='#a9452a')
    def append_chat(who,text,tag='tool'):
        chat.configure(state='normal');chat.insert('end',who+'\n',tag);chat.insert('end',str(text)+'\n\n');chat.configure(state='disabled');chat.see('end')
    entry=ScrolledText(chat_page,height=4,wrap='word',font=('Microsoft YaHei UI',11));entry.pack(fill='x',pady=(8,4))
    options=ttk.Frame(chat_page);options.pack(fill='x');thinking=tk.BooleanVar(value=False)
    request_settings=RequestSettings();effort=tk.StringVar(value='high')
    request_options=ttk.LabelFrame(trace_page,text='构建下一轮模型请求',padding=6);request_options.pack(fill='x',pady=(0,6))
    def update_thinking(*unused):
        request_settings.update(thinking.get(),effort.get())
    ttk.Checkbutton(request_options,text='启用思考',variable=thinking,command=update_thinking).pack(side='left')
    ttk.Label(request_options,text='强度').pack(side='left',padx=(12,4))
    strength=ttk.Combobox(request_options,textvariable=effort,values=('low','high','max'),state='readonly',width=7);strength.pack(side='left')
    strength.bind('<<ComboboxSelected>>',update_thinking)
    ttk.Label(request_options,text='下一轮生效；不改变已发送的请求').pack(side='left',padx=8)
    ttk.Label(chat_page,text='空闲时发送新任务；执行期间发送补充，会在下一步前交给模型重新准备。',wraplength=690).pack(anchor='w',pady=(5,0))
    trace_rows=ttk.Treeview(trace_page,columns=('seq','kind','description'),show='headings',height=9)
    for key,title,width in [('seq','序号',45),('kind','消息类型',150),('description','内容',400)]:trace_rows.heading(key,text=title);trace_rows.column(key,width=width,stretch=key=='description')
    trace_rows.pack(fill='x');trace_detail=ScrolledText(trace_page,wrap='none',font=('Consolas',10),state='disabled');trace_detail.pack(fill='both',expand=True,pady=(8,0))
    trace_horizontal=ttk.Scrollbar(trace_page,orient='horizontal',command=trace_detail.xview);trace_horizontal.pack(fill='x');trace_detail.configure(xscrollcommand=trace_horizontal.set)
    ttk.Label(trace_page,text='展示实际模型消息体及工具结果；不显示密钥、认证头或模型隐藏推理。',wraplength=680).pack(anchor='w',pady=4)
    from .application_policy import load_policy,save_policy
    app_page=ttk.Frame(notebook,padding=8);notebook.add(app_page,text='应用黑名单')
    ttk.Label(app_page,text='客户机应用默认允许。每行填写一个禁止操作的进程名，例如 QQ.exe。空名单表示不按应用拦截。',wraplength=680).pack(anchor='w')
    blacklist=ScrolledText(app_page,height=12,wrap='word',font=('Consolas',11));blacklist.pack(fill='both',expand=True,pady=8)
    try:blacklist.insert('1.0','\n'.join(load_policy()['blocked_apps']))
    except Exception as error:task_status.set(str(error))
    def apply_blacklist():
        if store.mode()!='paused' or (agent_thread[0] and agent_thread[0].is_alive()):
            messagebox.showinfo('请先结束任务','请结束当前任务并保持控制器暂停，再修改应用黑名单。');return
        with store.db() as db:
            if db.execute("SELECT 1 FROM actions WHERE state IN ('queued','running','unknown') LIMIT 1").fetchone():
                messagebox.showinfo('仍有未决动作','请先核对未决动作，再修改应用黑名单。');return
        try:
            value=save_policy([line.strip() for line in blacklist.get('1.0','end-1c').splitlines() if line.strip()])
            blacklist.delete('1.0','end');blacklist.insert('1.0','\n'.join(value['blocked_apps']));task_status.set('应用黑名单已保存；下一次操作按新名单检查')
        except Exception as error:messagebox.showerror('未保存',str(error))
    ttk.Button(app_page,text='保存黑名单',command=apply_blacklist).pack(anchor='e')
    ttk.Label(app_page,text='仅限制目标程序的启动、激活和输入；窗口清单与桌面截图仍可能包含它。此设置不会修改Windows权限。',wraplength=680).pack(anchor='w',pady=8)
    scope=ScrolledText(scope_page,wrap='word',font=('Microsoft YaHei UI',10),state='disabled');scope.pack(fill='both',expand=True)
    def put(widget,text):widget.configure(state='normal');widget.delete('1.0','end');widget.insert('1.0',text);widget.configure(state='disabled')
    def trace_selected(event=None):
        selected=trace_rows.selection()
        if selected:put(trace_detail,json.dumps(events[selected[0]],ensure_ascii=False,indent=2))
    trace_rows.bind('<<TreeviewSelect>>',trace_selected)
    scope_data={'任务配置':None,'模型工作记忆':None}
    def send():
        text=entry.get('1.0','end-1c').strip()
        if not text:return
        if closing[0]:return
        if agent_thread[0] and agent_thread[0].is_alive():
            if active[0] is None:task_status.set('模型会话正在建立，输入已保留，请稍后发送补充');return
            active[0].send(text);entry.delete('1.0','end');return
        if store.mode()!='paused':
            messagebox.showinfo('请先暂停','开始新任务前，请先暂停控制器；结果未知的动作需先核对。');return
        entry.delete('1.0','end')
        task_session='chat-'+uuid.uuid4().hex;display_session[0]=task_session
        scope_data.update({'任务配置':None,'模型工作记忆':None});put(scope,json.dumps(scope_data,ensure_ascii=False,indent=2))
        chat.configure(state='normal');chat.delete('1.0','end');chat.configure(state='disabled')
        trace_rows.delete(*trace_rows.get_children());events.clear();put(trace_detail,'')
        usage.update(prompt_tokens=0,completion_tokens=0,seconds=0.0,cache_hit_tokens=0,cache_miss_tokens=0);model_status.set('模型：DeepSeek 官方 · 新任务')
        append_chat('ACMA','已建立独立新任务，不带入上一任务的对话、计划或权限。执行期间发送的补充仍属于本任务。')
        active[0]=None
        def model_run():
            try:
                model=DeepSeekChatModel(max_tokens=4096,vision=True)
                session_type=ModelSession if text.startswith('[P2验收:') else PlannedSession
                session=session_type(store,model,ui_events.put,session=task_session,request_settings=request_settings);active[0]=session;session.send(text);session.run()
            except Exception as error:ui_events.put({'kind':'session_setup_error','session':task_session,'error':str(error)})
        task_status.set('正在建立模型会话…')
        agent_thread[0]=threading.Thread(target=model_run,daemon=True,name='acma-model-session');agent_thread[0].start()
    ttk.Button(options,text='发送任务 / 补充',command=send).pack(side='right');entry.bind('<Control-Return>',lambda event:(send(),'break')[1])
    foot=ttk.Frame(root,padding=(12,0,12,8));foot.pack(fill='x');ttk.Label(foot,textvariable=task_status).pack(side='left');ttk.Label(foot,textvariable=model_status).pack(side='right')
    append_chat('ACMA','输入一个任务。模型会先规划步骤，再自主选择软件和工具；你可以随时暂停或补充要求。')
    # Restore the latest local conversation and its inspectable model bodies;
    # this never restarts the task or replays any desktop action.
    from pathlib import Path
    traces=list((Path(__file__).resolve().parents[2]/'runtime/p2').glob('chat-*/events.jsonl'))
    if traces:
        latest=max(traces,key=lambda p:p.stat().st_mtime)
        try:
            for line in latest.read_text(encoding='utf-8').splitlines()[-600:]:ui_events.put(json.loads(line))
        except (ValueError,OSError):pass
    def draw():
        if not image_info:return
        try:
            image=tk.PhotoImage(file=image_info['image_path']);w=max(1,preview.winfo_width());h=max(1,preview.winfo_height())
            factor=max(1,(image.width()+w-1)//w,(image.height()+h-1)//h);root._acma_image=image.subsample(factor)
            preview.delete('all');preview.create_image(max(0,(w-root._acma_image.width())//2),max(0,(h-root._acma_image.height())//2),anchor='nw',image=root._acma_image)
        except tk.TclError as error:metadata.set('画面读取失败：'+str(error))
    preview.bind('<Configure>',lambda e:draw())
    def refresh_view():
        mode=store.mode();labels={'paused':'已暂停','running':'运行中','resume_requested':'正在连接客户机','pause_requested':'正在暂停','unknown':'有未知结果，等待核对','stopped':'已停止','stop_requested':'正在停止'}
        status.set('ACMA / ACMA-GUEST  ·  '+labels.get(mode,mode))
        for _ in range(60):
            try:e=ui_events.get_nowait()
            except queue.Empty:break
            if not _event_belongs_to_session(e,display_session[0]):continue
            serial[0]+=1;key=str(serial[0]);events[key]=clean_display(e);kind=e['kind']
            description=e.get('text') or e.get('tool') or e.get('phase') or e.get('diagnostic',{}).get('code') or e.get('result',{}).get('state','')
            if kind in {'model_request','model_response','model_response_rejected','model_response_failed','agent_feedback','task_contract','working_context','session_finished','completion_check','decision_discarded','session_setup_error','preparation_refused','task_scope_unchanged','tool_documentation','tool_documentation_required','acceptance_case','acceptance_check','task_pause_ready','task_pause_completed','plan_updated','task_summary_started','task_summary','summary_model_request','summary_model_response'}:
                trace_rows.insert('', 'end',iid=key,values=(serial[0],kind,str(description)[:100]));trace_rows.see(key)
            if kind in {'user_message','assistant_message'}:
                role='user' if kind=='user_message' else 'assistant';append_chat('你' if role=='user' else 'Agent',e['text'],role)
            elif kind=='model_request':task_status.set('模型正在只读诊断（禁止输入）…' if e['phase']=='diagnostic' else '模型正在规划步骤…' if e['phase']=='prepare' else '模型正在决定下一步…')
            elif kind=='model_response':
                u=e.get('usage',{});usage['prompt_tokens']+=u.get('prompt_tokens',0);usage['completion_tokens']+=u.get('completion_tokens',0);usage['seconds']+=e.get('seconds',0);usage['cache_hit_tokens']+=u.get('prompt_cache_hit_tokens',0);usage['cache_miss_tokens']+=u.get('prompt_cache_miss_tokens',0)
                model_status.set('模型累计：输入 '+str(usage['prompt_tokens'])+' / 输出 '+str(usage['completion_tokens'])+' tokens · '+str(round(usage['seconds'],1))+' 秒'+cache_usage_caption(usage))
            elif kind=='model_response_failed':
                u=e.get('diagnostic',{}).get('usage',{});usage['prompt_tokens']+=u.get('prompt_tokens',0);usage['completion_tokens']+=u.get('completion_tokens',0);usage['seconds']+=e.get('seconds',0);usage['cache_hit_tokens']+=u.get('prompt_cache_hit_tokens',0);usage['cache_miss_tokens']+=u.get('prompt_cache_miss_tokens',0)
                model_status.set('模型累计：输入 '+str(usage['prompt_tokens'])+' / 输出 '+str(usage['completion_tokens'])+' tokens · '+str(round(usage['seconds'],1))+' 秒'+cache_usage_caption(usage))
            elif kind=='tool_documentation_required':
                u=e.get('diagnostic',{}).get('usage',{});usage['prompt_tokens']+=u.get('prompt_tokens',0);usage['completion_tokens']+=u.get('completion_tokens',0);usage['seconds']+=e.get('seconds',0);usage['cache_hit_tokens']+=u.get('prompt_cache_hit_tokens',0);usage['cache_miss_tokens']+=u.get('prompt_cache_miss_tokens',0)
                model_status.set('模型累计：输入 '+str(usage['prompt_tokens'])+' / 输出 '+str(usage['completion_tokens'])+' tokens · '+str(round(usage['seconds'],1))+' 秒'+cache_usage_caption(usage))
                append_chat('工具说明检查','已补充 '+e['tool']+' 的完整说明；原动作未执行，模型将重新决定。这不计入格式错误。')
            elif kind=='model_response_rejected':
                u=e.get('diagnostic',{}).get('usage',{});usage['prompt_tokens']+=u.get('prompt_tokens',0);usage['completion_tokens']+=u.get('completion_tokens',0);usage['seconds']+=e.get('seconds',0);usage['cache_hit_tokens']+=u.get('prompt_cache_hit_tokens',0);usage['cache_miss_tokens']+=u.get('prompt_cache_miss_tokens',0)
                suffix='。正在请求模型修正（不会重发已有操作）。' if e.get('will_retry',e.get('correction_attempt',0)<3) else '。已停止格式修正。'
                append_chat('协议与参数检查','本轮未派发动作；'+e['error']+suffix+('\n修正要求：'+e['correction_instruction'] if e.get('correction_instruction') else ''),'error')
            elif kind=='tool_documentation':append_chat('工具说明 · '+e['tool'],'完整说明已加载；未执行客户机操作。')
            elif kind=='task_pause_ready':append_chat('任务暂停',e['message'],'assistant')
            elif kind=='task_pause_completed':append_chat('任务恢复','本次暂停已结束，Agent将重新观察并继续。','assistant')
            elif kind=='acceptance_case':append_chat('P2验收','当前用例：'+e['value']['case_id']+'；完成条件由用例固定。')
            elif kind=='plan_updated':
                scope_data['当前计划']=e['value'];put(scope,json.dumps(scope_data,ensure_ascii=False,indent=2))
                append_chat('任务计划','第 '+str(e['value']['revision'])+' 版 · '+str(len(e['value']['steps']))+' 个步骤')
            elif kind=='summary_model_response':
                u=e['value'].get('usage',{});usage['prompt_tokens']+=u.get('prompt_tokens',0);usage['completion_tokens']+=u.get('completion_tokens',0);usage['seconds']+=u.get('http_elapsed_seconds',0);usage['cache_hit_tokens']+=u.get('prompt_cache_hit_tokens',0);usage['cache_miss_tokens']+=u.get('prompt_cache_miss_tokens',0)
                model_status.set('模型累计：输入 '+str(usage['prompt_tokens'])+' / 输出 '+str(usage['completion_tokens'])+' tokens · '+str(round(usage['seconds'],1))+' 秒'+cache_usage_caption(usage))
            elif kind=='task_summary_started':task_status.set('执行已停止，正在生成任务摘要…')
            elif kind=='task_summary':
                value=e['value'];append_chat('任务摘要',value['text']+('\n模型摘要未生成：'+value['model_error'] if value.get('model_error') else ''),'assistant')
            elif kind=='task_scope_unchanged':append_chat('计划/参数检查',e['reason'],'error')
            elif kind=='preparation_refused':append_chat('计划/参数检查',e['reason'],'error')
            elif kind=='agent_feedback':
                r=e.get('result',{});append_chat('工具 · '+e['tool'],r.get('verification',{}).get('status',r.get('state','已返回'))+(' · '+str(r['error'])[:200] if r.get('error') else ''))
            elif kind in {'task_contract','working_context'}:
                scope_data['任务配置' if kind=='task_contract' else '模型工作记忆']=e['value'];put(scope,json.dumps(scope_data,ensure_ascii=False,indent=2))
            elif kind=='decision_discarded':append_chat('控制器',e['reason'])
            elif kind=='session_finished':
                result=e['result'];task_status.set('任务结束：'+result['state']);append_chat('ACMA',result.get('error') or ('完成条件已通过独立核对。' if result.get('verified') else '会话已停下：'+result['state']),'assistant' if result.get('verified') else 'error')
            elif kind=='session_setup_error':task_status.set('模型会话未启动');append_chat('ACMA',e['error'],'error')
        rows.delete(*rows.get_children())
        for r in store.recent(10,task_id=display_session[0]):rows.insert('','end',values=(r['operation'],r['state'],r['id']))
        for identifier in list(pending):
            if store.get(identifier)['state'] not in {'queued','running'}:pending.remove(identifier)
        with store.db() as db:
            row=db.execute("SELECT id,result FROM actions WHERE state='succeeded' AND result LIKE '%\"image_path\"%' ORDER BY rowid DESC LIMIT 1").fetchone()
        if row and row['id']!=last_image[0]:
            data=json.loads(row['result'])
            if data.get('image_path'):
                image_info.clear();image_info.update(data);last_image[0]=row['id'];draw();metadata.set('采集于 '+data.get('observed_at','')+' · 前后快照，非实时视频')
        if worker_errors:status.set('控制器停止：'+worker_errors[0])
        if closing[0] and (mode=='stopped' or not worker_thread.is_alive()):worker.shutdown.set();root.destroy()
    def close():
        closing[0]=True
        if active[0]:active[0].cancel()
        control('stop_requested')
    root.protocol('WM_DELETE_WINDOW',close);root.after(300,lambda:_schedule_poll(root,status,refresh_view));root.mainloop();worker.shutdown.set();worker_thread.join(3)


if __name__=='__main__':main()
