"""Controller-owned outcome and timing, separate from model progress prose."""
import json
import re


def summary_messages(snapshot,goal,report,steps,observation,recent_evidence):
    """The task's pinned persona, not today's edited library or old history."""
    from langchain_core.messages import SystemMessage,HumanMessage
    from .agent_library import soul_prompt
    rules='用中文简述这次任务的实际进展和已确认成果。你是任务助手的同一个对话角色，使用下方本任务Soul的称呼和自然表达，直接回答用户原问题；不要只描述用了哪些工具。只输出JSON：{"progress_summary":"面向用户的简短进展或结果，字符串内可有角色语气"}。JSON键名、结构保持有效；progress_summary字符串是给用户看的对话正文，适用Soul语气，不是代码、邮件正文或待保存文件，不能因使用JSON传输而去掉角色表达。不调用工具、不讨论预算/倒计时/耗时/停止原因/是否继续，这些由控制器附加。仅据证据，不将未完成说成成功。Hyper-V回执是宿主证据，桌面observation不可用不代表没有宿主证据；不要声称做过截图或未发生的独立验证。角色描写只属于表达，不是操作成果，不添造事实。'
    return [SystemMessage(content=rules+soul_prompt(snapshot)),HumanMessage(content=json.dumps({
        'goal':goal,'authoritative_outcome':report,'steps':steps,'observation':observation,'recent_evidence':recent_evidence},ensure_ascii=False))]


def progress_from_model(text):
    value=json.loads(text)
    if not isinstance(value,dict) or set(value)!={'progress_summary'} or not isinstance(value['progress_summary'],str):
        raise ValueError('Summary must contain only progress_summary')
    progress=value['progress_summary'].strip()
    if not progress or len(progress)>2500:raise ValueError('Invalid summary length')
    # These facts belong exclusively to the authoritative controller footer.
    if re.search(r'倒计时|预算|超时|时间已到|时限|继续\s*\d+\s*秒|再.*\d+\s*秒|countdown|budget|time.?out|time.?limit|expired',progress,re.I):
        raise ValueError('Model summary contains controller-owned timing claims')
    return progress


def facts(result, steps, elapsed, expired, pending_vm, ledger,budget_seconds=300):
    verified=result.get('state')=='verified' and result.get('verified') is True
    stop='completed' if verified else 'cancelled' if result.get('state')=='cancelled' else 'budget_exhausted' if result.get('state')=='budget_exhausted' else result.get('state','error')
    operations={}
    for row in ledger:
        receipt=row.get('result',{})
        if row.get('call',{}).get('tool','').startswith('vm_') and receipt.get('operation_id'):
            operations[receipt['operation_id']]=receipt
    return {'state':result.get('state'),'verified':verified,'stop_reason':stop,
            'error':result.get('error') or result.get('reason'),
            'elapsed_seconds':round(elapsed,2),'budget_seconds':budget_seconds,
            'budget_expired':bool(expired),'stopped_by_budget':stop=='budget_exhausted',
            'completion_source':result.get('source') or ('same_conversation_visual_review' if verified else None),
            'completed_steps':[s['title'] for s in steps if s['status']=='completed'],
            'pending_vm_operations':pending_vm,
            'persistent_shells':result.get('persistent_shells',[]),
            'vm_operation_evidence':list(operations.values())}


def render(report, progress=None):
    progress=progress or '已确认里程碑：'+('、'.join(report['completed_steps']) or '暂无')+'。'
    stop=report['stop_reason']
    if stop=='completed':
        ending='任务已完成。停止原因：目标完成并通过核验。'
        if report['completion_source']=='fixed_hyperv_host_evidence':
            attribution='完成依据：宿主 Hyper-V 回执和只读状态证据；模型判断目标完成，控制器检查核验协议与执行状态。未以客户机桌面截图验收。'
        elif report['completion_source']=='guest_command_evidence':
            attribution='完成依据：客户机命令输出及核对证据；模型判断目标完成，控制器检查核验协议与执行状态。未强制采集桌面截图。'
        else:
            attribution='完成依据：同一对话中的截图与实际工具证据；模型判断目标完成，控制器检查核验协议与执行状态。'
    elif stop=='budget_exhausted':
        ending=f"任务尚未完成。停止原因：本轮{report['budget_seconds']}秒倒计时结束，已停止新派发；由用户决定是否继续。"
        attribution='完成情况以已确认的步骤和操作证据为准，未将未决操作计为成功。'
    elif stop=='cancelled':
        ending='任务已停止。停止原因：用户结束任务。'
        attribution='未自动重发或恢复任务。'
    elif stop=='waiting_event':
        ending='任务正在等待：'+str(report.get('error') or '指定事件')+'。'
        attribution='仅匹配本任务等待条件的事件才会唤醒；预算不会自动延长。'
    else:
        ending='任务未通过完成核验。停止原因：'+str(report.get('error') or stop)+'。'
        attribution='已完成部分与整项任务完成分别记录。'
    timing=f"本轮耗时约{report['elapsed_seconds']:.1f}秒。"
    if stop!='budget_exhausted':timing+='本轮并非因倒计时结束而停止。'
    pending='\n仍有虚拟机操作未决；已派发操作可能继续执行，不能重发。' if report['pending_vm_operations'] else ''
    if report.get('persistent_shells'):pending+='\n已登记的后台Shell可能仍在运行，不随本任务停止：'+', '.join(s['shell_id'] for s in report['persistent_shells'])+'。可用shell_status查询、shell_stop请求结束。'
    return progress+'\n\n'+ending+'\n'+attribution+'\n'+timing+pending
