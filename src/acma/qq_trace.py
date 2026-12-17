"""Read-only QQ delivery projection. Never expose command scripts or contact data."""
from datetime import datetime
import json

LABELS = {
    'task_submitted': '等待任务结果', 'reply_pending': '等待回复',
    'reply_dispatching': '发送中', 'replied': '已发送并回读',
    'reply_unknown': '发送未确认', 'reply_blocked': '发送受阻',
    'reply_skipped': '未发送',
}
PHASES = {'receive': '收件与身份核验', 'prepare': '核对会话与输入框',
          'send': '输入、复核与发送', 'readback': '发送后独立回读'}
TOOLS = {'click': '点击', 'get_window_state': '读取窗口', 'list_windows': '枚举窗口',
         'bring_to_front': '窗口前置', 'verify_profile': '资料卡核验',
         'restore_tray': '恢复托盘', 'type_text': '输入正文', 'press_key': '回车发送'}


def elapsed(start, end):
    if start and end:
        delta = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
        if delta >= 0:
            return round(delta, 2)


def attach(db, tasks):
    by_id = {task['id']: task for task in tasks}
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tasks or not {'qq_bridge_messages', 'event_inbox'} <= tables:
        return
    marks = ','.join('?' for _ in tasks)
    rows = db.execute(f"""SELECT m.task_id,m.signal_id,m.state,m.updated,m.reply_action,m.detail,
                         e.received FROM qq_bridge_messages m LEFT JOIN event_inbox e ON e.id=m.signal_id
                         WHERE m.task_id IN ({marks})""", tuple(by_id))
    for row in rows:
        task = by_id[row['task_id']]
        detail = json.loads(row['detail'] or '{}')
        state = row['state']
        label = LABELS.get(state, state)
        if state == 'reply_dispatching' and row['reply_action']:
            label = '已派发，等待回读'
        elif state == 'reply_pending' and detail.get('reason') == 'auto_reply_disabled':
            label = '自动回复已关闭'
        elif state == 'reply_pending' and task.get('finished'):
            label = '任务已结束，等待发送'
        stages = []
        received = row['received']
        if received:
            stages.append(dict(title='QQ 收件至任务提交', at=task['created'],
                               seconds=elapsed(received, task['created']), detail=row['signal_id']))
        if task.get('finished'):
            stages.append(dict(title='模型任务', at=task['finished'],
                               seconds=elapsed(task['created'], task['finished']), detail=task['state']))
        actions = []
        if 'qq_action_trace' in tables:
            actions = [dict(r) for r in db.execute(
                'SELECT phase,tool,started,finished,state,action_id FROM qq_action_trace '
                'WHERE signal_id=? ORDER BY rowid', (row['signal_id'],))]
        for phase, title in PHASES.items():
            group = [a for a in actions if a['phase'] == phase]
            if not group:
                continue
            for a in group:
                a['label'] = TOOLS.get(a['tool'], a['tool'])
                a['seconds'] = elapsed(a['started'], a['finished'])
            stage = dict(title=title, at=group[-1]['finished'], actions=group,
                         seconds=elapsed(group[0]['started'], group[-1]['finished']))
            if phase == 'receive' and received:
                stages[0]['actions'] = group
            else:
                stages.append(stage)
        evidence = [detail.get('reason'), detail.get('readback'),
                    (detail.get('send') or {}).get('input_action_id'), row['reply_action']]
        stages.append(dict(title='QQ · ' + label, at=row['updated'],
                           detail=' · '.join(str(v) for v in evidence if v)))
        task['qq'] = dict(state=state, label=label, stages=stages,
                          version=row['updated'] + ':' + str(len(actions)),
                          seconds=elapsed(received, row['updated']) if state in
                          ('replied','reply_unknown','reply_blocked','reply_skipped') else None)
