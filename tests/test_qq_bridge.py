"""QQ 收信桥离线闭环（临时账本 + 假队列运输，不启动服务/客户机）。

只 mock 真实签名的底层运输：`Store.submit(spec, task_id)` / `Store.wait(action_id, deadline)`
与 `mode()/control()`；读会话、解析、分类、去重、回复全部走生产实现。
"""
import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from acma.control import Store, now  # noqa: E402
from acma.conversation import ConversationStore  # noqa: E402
from acma.event_runtime import EventRuntime  # noqa: E402
from acma.qq_bridge import (  # noqa: E402
    BridgeConfig, ChatMessage, QqBridge, QueueChatReader, QueueDesktop, load_config, parse_chat_state)
from acma.p2 import QueueDispatcher  # noqa: E402

ACCOUNT = '10001'
OTHER_ACCOUNT = '20002'
NICK = '张三'
PREVIEW = '请帮我看下磁盘'
BODY = '你好，' + PREVIEW + '还剩多少空间'
AT = now()
_DEFAULT_TIME = object()
VM = '00000000-0000-0000-0000-000000000001'


class FakeStore:
    """实现 Store 的生产签名，只回放预置的运输结果。"""

    def __init__(self, *, mode='running'):
        self.mode_value = mode
        self.controls = []
        self.specs = []
        self.tree = {'elements': [], 'elements_complete': True}
        self.windows = [{'pid': 11, 'window_id': 22, 'app_name': 'QQ.exe', 'visible': True}]
        self.sent_texts = []

    def mode(self):
        return self.mode_value

    def control(self, command):
        self.controls.append(command)
        if command == 'resume_requested':
            self.mode_value = 'running'

    def submit(self, spec, task_id=None):
        if spec['kind'] == 'desktop' and self.mode_value != 'running':
            raise ValueError('Input/command admission closed: ' + self.mode_value)
        action_id = 'action-%d' % (len(self.specs) + 1)
        self.specs.append({'id': action_id, 'spec': spec, 'task_id': task_id})
        return action_id

    def get(self, action_id):
        row = next(item for item in self.specs if item['id'] == action_id)
        return {'id': action_id, 'state': 'succeeded', 'result': self._result(row['spec']),
                'spec': row['spec']}

    def wait(self, action_id, deadline):
        return self.get(action_id)

    def _result(self, spec):
        row = {'spec': spec}
        tool = spec.get('tool')
        if tool == 'list_windows':
            result = {'windows': list(self.windows), 'state': 'ok'}
        elif tool == 'list_apps':
            result = {'apps': [{'launch_path': r'C:\Program Files\Tencent\QQNT\QQ.exe'}]}
        elif tool == 'bring_to_front':
            result = {'landed_on_target': True}
        elif tool == 'get_window_state':
            result = dict(self.tree)
        elif tool == 'type_text':
            self.sent_texts.append(row['spec']['arguments']['text'])
            for element in self.tree['elements']:
                if str(element.get('role') or '').lower() == 'edit':
                    element['value'] = row['spec']['arguments']['text']
            result = {'effect': 'confirmed'}
        elif tool == 'press_key':
            if self.sent_texts:
                self.tree['elements'].append({'role': 'ListItem', 'name': self.sent_texts[-1],
                                              'depth': 6, 'outgoing': True,
                                              'msg_id': 'msg-sent-%d' % len(self.sent_texts),
                                              'at': AT})
            result = {'effect': 'confirmed'}
        else:
            result = {}
        return result


class FakeConsole:
    def __init__(self, history, store):
        self.history = history
        self.control = store
        self.active = None
        self.submitted = []
        self.finish = 'succeeded'

    def submit(self, text, client_id=None, **kwargs):
        task_id = 'task-' + (client_id or 'none')[-8:]
        with self.history.db() as db:
            db.execute('INSERT OR REPLACE INTO tasks(id,goal,state,created,result) VALUES(?,?,?,?,?)',
                       (task_id, text, self.finish, now(),
                        json.dumps({'model_reply_text': '已完成：' + text,
                                    'summary': '完成依据：控制器已核验。'}, ensure_ascii=False)))
        self.submitted.append({'task_id': task_id, 'text': text, 'client_id': client_id})
        return task_id


def element_tree(*, account=ACCOUNT, nick=NICK, msg_id='msg-1', at=_DEFAULT_TIME, body=BODY,
                 outgoing=False, input_present=True, cached=False, complete=True,
                 name_b64=False):
    if at is _DEFAULT_TIME:
        at = AT
    header = {'role': 'Text', 'depth': 1, 'account': account}
    if name_b64:
        header['name_b64'] = base64.b64encode(nick.encode('utf-8')).decode('ascii')
    else:
        header['name'] = nick
    tree = {'elements': [header, {'role': 'ListItem', 'name': body, 'depth': 6,
                                  'outgoing': outgoing, 'msg_id': msg_id, 'at': at}],
            'elements_complete': complete, 'cached': cached}
    if input_present:
        tree['elements'].append({'role': 'Edit', 'name': '', 'depth': 7,
                                 'element_token': 'edit-1', 'focused': True, 'value': ''})
    return tree


class Harness(unittest.TestCase):
    def setUp(self):
        global AT
        AT = now()  # Discovery can precede execution by more than the notification TTL.
        self.tmp = tempfile.TemporaryDirectory()
        self.history = ConversationStore(Path(self.tmp.name))
        self.runtime = EventRuntime(self.history)
        self.store = FakeStore()
        self.console = FakeConsole(self.history, self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, **overrides):
        base = dict(enabled=True, auto_wake=False, auto_execute=True, auto_reply=True,
                    authorized_accounts=(ACCOUNT,), reply_prefix='[ACMA] ',
                    app='QQ.exe')
        base.update(overrides)
        return BridgeConfig(**base)

    def bridge(self, **overrides):
        return QqBridge(self.runtime, self.console, config=self.config(**overrides),
                        sleeper=lambda: None)

    def ingest(self, source_id='s-1', channel='toast', preview=PREVIEW, at=_DEFAULT_TIME):
        if at is _DEFAULT_TIME:
            at = AT
        return self.runtime.qq.ingest([{'channel': channel, 'source_id': source_id,
                                        'payload': {'text': preview}, 'observed_at': at}])


class InspectOnlyTests(Harness):
    def test_new_generation_during_read_does_not_record_same_source_twice(self):
        self.store.tree = {'elements_complete': True, 'elements': [
            {'element_index': 0, 'role': 'Document'},
            {'element_index': 1, 'parent_index': 0, 'role': 'Group', 'actions': ['scroll']},
            {'element_index': 2, 'parent_index': 1, 'role': 'Text', 'label': BODY},
            {'element_index': 3, 'parent_index': 1, 'role': 'Text', 'label': BODY}]}
        self.ingest(preview=BODY)
        bridge = self.bridge(inspect_only=True, auto_execute=False, auto_reply=False)
        read = bridge.reader.read

        def concurrent_signal(**kwargs):
            result = read(**kwargs)
            self.ingest('later-uia', channel='uia', preview=BODY)
            return result

        bridge.reader.read = concurrent_signal
        result = bridge.tick()
        self.assertEqual(result['ack']['state'], 'kept')
        self.assertEqual(result['readback']['matching_body_count'], 2)
        action_count = len(self.store.specs)
        restarted = self.bridge(inspect_only=True, auto_execute=False, auto_reply=False)
        self.assertEqual(restarted.tick()['ack']['state'], 'cleared')
        self.assertEqual(len(self.store.specs), action_count)
        with self.history.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events WHERE kind='qq_window_inspected'").fetchone()[0], 1)

    def test_ended_observation_retries_once_without_second_tray_activation(self):
        self.ingest(preview=BODY)
        self.store.windows = []
        self.store.tree = element_tree()
        original = self.store.get
        sessions = []

        def get(action_id):
            row = original(action_id)
            spec = row['spec']
            if spec.get('tool') == 'get_window_state':
                sessions.append(spec['arguments']['session'])
                row.update(state='failed', result={'error':
                    "session has ended; tool call 'get_window_state' was rejected. Call start_session"})
            return row

        self.store.get = get
        self.bridge(inspect_tray_target=(11, 22), authorized_names=((ACCOUNT, 'human'),)).tick()
        self.assertEqual(len(set(sessions)), 2)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sum(x['spec']['kind']=='command' for x in self.store.specs), 1)
        self.assertFalse(self.console.submitted)

    def test_pinned_tray_routes_through_msaa_command(self):
        target = (11, 22)
        self.store.windows = []
        self.store.tree = {'elements_complete': True, 'elements': [
            {'element_index': 0, 'role': 'Document'},
            {'element_index': 1, 'parent_index': 0, 'role': 'Group', 'actions': ['scroll']},
            {'element_index': 2, 'parent_index': 1, 'role': 'Text', 'label': BODY,
             'element_token': 'preview-label'}]}
        self.ingest(preview=BODY)
        result = self.bridge(inspect_only=True, auto_execute=False, auto_reply=False,
                             inspect_tray_target=target).tick()
        self.assertEqual(result['visible_text'], [BODY])
        spec = self.store.specs[1]['spec']
        self.assertEqual(spec['kind'], 'command')
        self.assertIn('qq_activate_tray_guest.ps1', spec['script'])
        self.assertIn('Get-FileHash', spec['script'])
        self.assertIn('accDoDefaultAction',
                      (ROOT / 'scripts' / 'qq_activate_tray_guest.ps1').read_text(encoding='utf-8'))
        self.assertNotIn('ShowWindowAsync', spec['script'])
        self.assertIn('-QqProcessId 11 -QqWindowId 22', spec['script'])

    def test_tray_signal_opens_one_row_and_confirms_body_in_new_snapshot(self):
        self.store.mode_value = 'paused'
        windows, self.store.windows = self.store.windows, []
        self.store.tree = {'elements_complete': True, 'elements': [
            {'element_index': 0, 'role': 'Document', 'actions': ['scroll']},
            {'element_index': 1, 'parent_index': 0, 'role': 'Group',
             'actions': ['invoke'], 'element_token': 'chat-row'},
            {'element_index': 2, 'parent_index': 1, 'role': 'Text', 'label': BODY,
             'element_token': 'preview-label'}]}
        original = self.store._result

        def transport(spec):
            tool = spec['tool']
            if tool == 'launch_app':
                self.store.windows = windows
            if tool == 'click':
                self.assertEqual(spec['arguments']['element_token'], 'preview-label')
                self.store.tree['elements'] += [
                    {'element_index': 3, 'parent_index': 0, 'role': 'Group', 'actions': ['scroll']},
                    {'element_index': 4, 'parent_index': 3, 'role': 'Text', 'label': BODY}]
            return original(spec)

        self.store._result = transport
        raw_get = self.store.get

        def get_with_unverified_click(action_id):
            result = raw_get(action_id)
            if result['spec'].get('tool') == 'click':
                result['state'] = 'unverified'
            return result

        self.store.get = get_with_unverified_click
        self.ingest(preview=BODY)
        result = self.bridge(inspect_only=True, auto_wake=True, auto_execute=False,
                             auto_reply=False, authorized_accounts=()).tick()
        self.assertEqual(result['visible_text'], [BODY])
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertEqual(tools, ['list_windows', 'list_apps', 'launch_app', 'list_windows', 'bring_to_front',
                                 'get_window_state', 'click', 'get_window_state'])
        self.assertFalse(self.console.submitted)
        self.assertFalse(self.store.sent_texts)

    def test_signal_opens_and_reads_without_authorizing_tasks_or_replies(self):
        self.store.mode_value = 'paused'
        self.store.tree = {'elements_complete': True, 'elements': [
            {'element_index': 0, 'role': 'Document'},
            {'element_index': 1, 'parent_index': 0, 'role': 'Group', 'actions': ['scroll']},
            {'element_index': 2, 'parent_index': 1, 'role': 'Text', 'label': BODY}]}
        self.ingest(preview=BODY)
        bridge = self.bridge(inspect_only=True, auto_wake=True, auto_execute=False,
                             auto_reply=False, authorized_accounts=())
        result = bridge.tick()
        self.assertEqual(result['state'], 'inspected')
        self.assertEqual(self.store.controls, ['resume_requested'])
        self.assertIn(BODY, result['visible_text'])
        self.assertFalse(self.console.submitted)
        self.assertFalse(self.store.sent_texts)
        self.assertFalse(self.runtime.qq.state()['pending'])
        self.assertEqual(bridge.tick()['state'], 'idle')


class AllowTests(Harness):
    def test_allowed_account_creates_task_and_sends_one_reply(self):
        self.ingest()
        self.store.tree = element_tree()
        result = self.bridge().tick()
        self.assertEqual(result['state'], 'handled')
        self.assertTrue(result['acked'])
        self.assertEqual(len(self.console.submitted), 1)
        self.assertEqual(self.console.submitted[0]['text'], BODY)
        self.assertEqual(self.store.sent_texts, ['[ACMA] 已完成：' + BODY])
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertEqual(tools[:3], ['list_windows', 'bring_to_front', 'get_window_state'])
        self.assertIn('type_text', tools)
        self.assertIn('press_key', tools)

    def test_qq_receipts_in_snapshot_and_task_graph(self):
        self.ingest()
        self.store.tree = element_tree()
        self.bridge().tick()
        task = self.history.snapshot()['tasks'][0]
        self.assertEqual(task['qq']['state'], 'replied')
        self.assertEqual(task['qq'], self.history.task(task['id'])['qq'])
        rows = [a for stage in task['qq']['stages'] for a in stage.get('actions', [])]
        self.assertEqual([a['tool'] for a in rows], [r['spec']['tool'] for r in self.store.specs])
        graph = self.history.workflow_graph(task['id'])
        self.assertIn('发送后独立回读', [n['title'] for n in graph['nodes']])
        self.assertIn('已发送并回读', graph['nodes'][-1]['title'])
        with self.history.db() as db:
            db.execute("UPDATE qq_bridge_messages SET state='reply_unknown', updated=?", (now(),))
        changed = self.history.workflow_graph(task['id'])
        self.assertEqual(changed['nodes'][-1]['status'], 'unknown')

    def test_queue_specs_are_production_shaped(self):
        self.ingest()
        self.store.tree = element_tree()
        self.bridge().tick()
        for item in self.store.specs:
            spec = item['spec']
            self.assertEqual(spec['vm_id'].lower(), VM)
            self.assertEqual(item['task_id'], 'qq-bridge')
            self.assertTrue(spec['input'])
            self.assertIn('arguments', spec)

    def test_wake_happens_before_any_read(self):
        self.store.mode_value = 'paused'
        self.ingest()
        self.store.tree = element_tree()
        result = self.bridge(auto_wake=True).tick()
        self.assertEqual(self.store.controls, ['resume_requested'])
        self.assertEqual(result['state'], 'handled')
        self.assertEqual(self.store.specs[0]['spec']['tool'], 'list_windows')

    def test_name_b64_is_decoded(self):
        self.ingest()
        self.store.tree = element_tree(name_b64=True)
        result = self.bridge().tick()
        self.assertEqual(result['state'], 'handled')
        self.assertEqual(len(self.console.submitted), 1)

    def test_reply_pending_is_resumed_when_task_finishes_later(self):
        self.console.finish = 'running'
        self.ingest()
        self.store.tree = element_tree()
        bridge = self.bridge()
        first = bridge.tick()
        self.assertEqual(first['results'][0]['state'], 'reply_pending')
        self.assertEqual(self.store.sent_texts, [])
        with self.history.db() as db:
            db.execute("UPDATE tasks SET state='succeeded',result=?",
                       (json.dumps({'model_reply_text': '迟到完成'}, ensure_ascii=False),))
        bridge.tick()
        self.assertEqual(self.store.sent_texts, ['[ACMA] 迟到完成'])


class RejectTests(Harness):
    def assert_rejected(self, reason, tree=None, preview=PREVIEW, at=_DEFAULT_TIME, **kwargs):
        self.ingest(preview=preview, at=at)
        self.store.tree = tree if tree is not None else element_tree(**kwargs)
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'rejected')
        self.assertEqual(result['results'][0]['reason'], reason)
        self.assertEqual(self.console.submitted, [])
        self.assertEqual(self.store.sent_texts, [])

    def test_unlisted_account_is_rejected(self):
        self.assert_rejected('account_not_authorized', account=OTHER_ACCOUNT, nick=NICK)

    def test_missing_account_is_rejected_even_when_nick_matches(self):
        self.assert_rejected('sender_account_evidence_missing', account=None, nick=NICK)

    def test_group_chat_is_rejected(self):
        self.assert_rejected('group_chat', account=ACCOUNT, nick='项目群(8)')

    def test_empty_preview_is_rejected(self):
        self.ingest(preview='')
        self.store.tree = element_tree()
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['reason'], 'preview_missing')
        self.assertEqual(self.console.submitted, [])

    def test_history_notification_is_rejected(self):
        self.assert_rejected('history_notification', at=AT,
                             tree=element_tree(at='2026-12-10T10:00:00+00:00'))

    def test_cached_window_is_rejected(self):
        self.assert_rejected('window_state_cached', cached=True)

    def test_incomplete_tree_is_rejected(self):
        self.assert_rejected('window_state_incomplete', complete=False)

    def test_missing_id_requires_paired_whitelist(self):
        self.assert_rejected('notification_evidence_missing', msg_id=None)

    def test_own_message_is_rejected(self):
        self.assert_rejected('own_message', outgoing=True)

    def test_tray_window_is_transient_and_keeps_pending(self):
        # 主窗不可枚举：先试一次 launch，仍不可见 → 可恢复阻塞，不消费、不提交。
        self.ingest()
        self.store.windows = []
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'blocked')
        self.assertEqual(result['results'][0]['reason'], 'qq_window_not_visible')
        self.assertFalse(result['acked'])
        self.assertTrue(self.runtime.qq.state()['pending'])
        self.assertEqual(self.console.submitted, [])
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertIn('launch_app', tools)

    def test_two_windows_is_ambiguous(self):
        self.ingest()
        self.store.windows = [
            {'pid': 11, 'window_id': 22, 'app_name': 'QQ.exe', 'visible': True},
            {'pid': 12, 'window_id': 23, 'app_name': 'QQ.exe', 'visible': True}]
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['reason'], 'qq_window_ambiguous')
        self.assertEqual(self.console.submitted, [])

    def test_paused_without_wake_blocks_and_keeps_pending(self):
        self.store.mode_value = 'paused'
        self.ingest()
        self.store.tree = element_tree()
        result = self.bridge(auto_wake=False).tick()
        self.assertEqual(result['results'][0]['state'], 'blocked')
        self.assertFalse(result['acked'])
        self.assertTrue(self.runtime.qq.state()['pending'])
        self.assertEqual(self.console.submitted, [])


class DedupeTests(Harness):
    def test_dual_channel_yields_one_task_and_one_reply(self):
        self.ingest('toast-1', 'toast')
        self.ingest('uia-1', 'uia')
        self.store.tree = element_tree()
        result = self.bridge().tick()
        self.assertEqual(len(self.console.submitted), 1)
        self.assertEqual(len(self.store.sent_texts), 1)
        states = sorted(item['state'] for item in result['results'])
        self.assertEqual(states, ['duplicate', 'replied'])

    def test_restart_before_ack_does_not_duplicate(self):
        self.ingest()
        self.store.tree = element_tree()
        first = self.bridge()
        signal = first._signals()[0]
        first.handle(signal)
        self.assertEqual(len(self.console.submitted), 1)
        second = self.bridge()
        again = second.handle(signal)
        self.assertEqual(again['state'], 'duplicate')
        self.assertEqual(len(self.console.submitted), 1)
        self.assertEqual(len(self.store.sent_texts), 1)

    def test_readback_missing_marks_unknown_and_never_resends(self):
        self.ingest()
        self.store.tree = element_tree()
        bridge = self.bridge()
        original_get = self.store.get

        def wait_without_echo(action_id):
            row = original_get(action_id)
            if row['spec']['tool'] == 'press_key':
                self.store.tree['elements'] = [e for e in self.store.tree['elements']
                                               if e.get('role') != 'ListItem']
            return row
        self.store.get = wait_without_echo
        result = bridge.tick()
        self.assertEqual(result['results'][0]['state'], 'reply_unknown')
        self.assertEqual(len(self.store.sent_texts), 1)
        bridge.tick()
        self.assertEqual(len(self.store.sent_texts), 1)

    def test_ack_only_after_the_whole_generation_is_terminal(self):
        for index in range(6):
            self.ingest('gen-%d' % index, 'toast' if index % 2 == 0 else 'uia')
        self.store.tree = element_tree()
        bridge = self.bridge()
        first = bridge.tick()
        self.assertEqual(len(first['results']), 5)
        self.assertFalse(first['acked'])
        self.assertEqual(first['remaining_signals'], 1)
        self.assertTrue(self.runtime.qq.state()['pending'])
        second = bridge.tick()
        self.assertTrue(second['acked'])
        self.assertFalse(self.runtime.qq.state()['pending'])


class ReplyGuardTests(Harness):
    def test_profile_verification_adds_account_and_direction_without_fabricating_id(self):
        self.store.tree = {'elements_complete': True, 'elements': [
            {'role': 'Button', 'label': 'human', 'element_token': 'contact-title'},
            {'role': 'Text', 'label': BODY, 'depth': 10},
        ]}
        original = self.store._result

        def transport(spec):
            if spec.get('tool') == 'click':
                self.assertEqual(spec['arguments']['element_token'], 'contact-title')
                self.store.windows.append({'pid': 11, 'window_id': 33, 'app_name': 'QQ.exe'})
            if spec['kind'] == 'command':
                self.store.windows.pop()
                return {'stdout': json.dumps({'matched': True, 'profile_closed': True,
                                               'directions': [{'text': BODY, 'outgoing': False}]})}
            return original(spec)

        self.store._result = transport
        self.ingest(preview=BODY)
        bridge = self.bridge(authorized_names=((ACCOUNT, 'human'),))
        result = bridge.tick()
        self.assertTrue(result['results'][0]['task_id'])
        self.assertEqual(len(self.console.submitted), 1)
        self.assertFalse(self.store.sent_texts)
        self.runtime.qq.ingest([{'channel': 'uia', 'source_id': 'second-notification',
                                 'payload': {'event': 'snapshot-change', 'text': BODY}}])
        result = bridge.tick()
        self.assertEqual(result['results'][0]['state'], 'duplicate')
        self.assertEqual(len(self.console.submitted), 1)
        self.assertFalse(self.store.sent_texts)

    def _burst(self, second_window=22, direction=False, age=5, extra=None):
        from datetime import datetime, timedelta, timezone
        directions = [{'text': BODY, 'outgoing': direction}, {'text': 'second', 'outgoing': False}]
        self.store.tree = {'elements_complete': True, 'elements': [
            {'role': 'Button', 'label': 'human', 'element_token': 'contact-title'},
            {'role': 'Text', 'label': BODY, 'depth': 10},
        ]}
        original = self.store._result

        editor = {'focused': True, 'value': '', 'token': 'edit-1'}

        def transport(spec):
            if spec.get('tool') == 'type_text':
                editor['value'] = spec['arguments']['text']
            if spec.get('tool') == 'press_key':
                directions.append({'text': editor['value'], 'outgoing': True})
                editor['value'] = ''
            if spec.get('tool') == 'click':
                self.assertEqual(spec['arguments']['element_token'], 'contact-title')
                self.store.windows.append({'pid': 11, 'window_id': 33, 'app_name': 'QQ.exe'})
            if spec['kind'] == 'command':
                self.store.windows.pop()
                return {'stdout': json.dumps({'matched': True, 'profile_closed': True,
                                               'directions': directions, 'editor': editor})}
            return original(spec)

        self.store._result = transport
        end = datetime.now(timezone.utc)
        for text, hwnd, delta, detail in [(BODY, 22, age, b'fresh-sidebar-inbound'),
                                          ('second', second_window, 0, b'bounded-visible-QQ-text')]:
            if extra and not delta:
                for n, label in enumerate(extra):
                    self.runtime.qq.ingest([{'channel': 'uia', 'source_id': f'uia:{hwnd}:meta:{n}',
                                             'observed_at': end.isoformat(),
                                             'payload': {'event': 'snapshot-change', 'text': label}}])
                detail = b'fresh-sidebar-inbound'
            self.runtime.qq.ingest([{'channel': 'uia', 'source_id': f'uia:{hwnd}:{delta}:{text}',
                                     'observed_at': (end - timedelta(seconds=delta)).isoformat(),
                                     'payload': {'event': 'snapshot-change', 'text': text,
                                                 'detail_b64': base64.b64encode(detail).decode()}}])
        bridge = self.bridge(authorized_names=((ACCOUNT, 'human'),))
        result = bridge.tick()
        return bridge, result

    def test_ordered_pair(self):
        self._assert_ordered(None)

    def test_pair_across_minute(self):
        self._assert_ordered(['16:31'])

    def test_pair_clock_and_unread(self):
        self._assert_ordered(['16:31', '2'])

    def test_pair_unrelated_label_not_skipped(self):
        self._burst(extra=['another message'])
        self.assertNotIn(BODY, [item['text'] for item in self.console.submitted])

    def _assert_ordered(self, extra):
        bridge, result = self._burst(extra=extra)
        self.assertEqual([item['text'] for item in self.console.submitted], [BODY, 'second'], result)
        self.assertFalse(self.store.sent_texts)
        bridge.tick()
        bridge.tick()
        self.assertEqual(len(self.console.submitted), 2)
        self.assertEqual(self.store.sent_texts, ['[ACMA] 已完成：' + item for item in (BODY, 'second')])
        with self.history.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM qq_bridge_messages WHERE state='replied'").fetchone()[0], 2)

    def test_pair_wrong_window(self):
        self._burst(second_window=33)
        self.assertNotIn(BODY, [item['text'] for item in self.console.submitted])

    def test_pair_unknown_direction(self):
        self._burst(direction=None)
        self.assertNotIn(BODY, [item['text'] for item in self.console.submitted])

    def test_pair_old_sample(self):
        self._burst(age=350)
        self.assertNotIn(BODY, [item['text'] for item in self.console.submitted])

    def test_real_notification_preview_formats(self):
        payload = {'channel': 'uia', 'body': {'event': 'snapshot-change',
                   'name_b64': base64.b64encode('测试正文'.encode()).decode()}}
        bridge = self.bridge()
        self.assertEqual(bridge._preview(payload), '测试正文')
        payload['body']['event'] = 'text-node'
        self.assertEqual(bridge._preview(payload), '')
        self.assertEqual(bridge._preview({'channel': 'toast', 'body': {'text': 'human / 测试正文'}}),
                         '测试正文')

    def test_correct_account_with_different_chat_name_does_not_execute_or_reply(self):
        self.ingest()
        self.store.tree = element_tree(nick='Human')
        result = self.bridge(authorized_names=((ACCOUNT, 'human'),)).tick()
        self.assertEqual(result['results'][0]['reason'], 'chat_name_unverified')
        self.assertFalse(self.console.submitted)
        self.assertFalse(self.store.sent_texts)

    def test_message_key_uses_sender_and_stable_message_id(self):
        bridge = self.bridge()
        before = ChatMessage('原文', at=AT, outgoing=False, msg_id='qq-123')
        after = ChatMessage('改了排版', at='different', outgoing=False, msg_id='qq-123')
        self.assertEqual(bridge._message_key(ACCOUNT, before), bridge._message_key(ACCOUNT, after))
        self.assertNotEqual(bridge._message_key(ACCOUNT, before), bridge._message_key(OTHER_ACCOUNT, after))

    def test_model_caption_only_excludes_media_and_controller_footer(self):
        original_submit = self.console.submit

        def submit(text, client_id=None):
            task_id = original_submit(text, client_id=client_id)
            with self.history.db() as db:
                db.execute('UPDATE tasks SET result=? WHERE id=?', (
                    json.dumps({'model_reply_text': '正文\n![附件](image.png)',
                                'summary': '完成依据：内部证据。'}), task_id))
            return task_id

        self.console.submit = submit
        self.ingest()
        self.store.tree = element_tree()
        self.bridge(reply_prefix='').tick()
        self.assertEqual(self.store.sent_texts, ['正文'])

    def test_controller_summary_alone_does_not_send(self):
        original_submit = self.console.submit

        def submit(text, client_id=None):
            task_id = original_submit(text, client_id=client_id)
            with self.history.db() as db:
                db.execute('UPDATE tasks SET result=? WHERE id=?',
                           (json.dumps({'summary': '完成依据：仅控制器回执。'}), task_id))
            return task_id

        self.console.submit = submit
        self.ingest()
        self.store.tree = element_tree()
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'reply_skipped')
        self.assertFalse(self.store.sent_texts)

    def test_input_box_missing_blocks_reply(self):
        self.ingest()
        self.store.tree = element_tree(input_present=False)
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'reply_blocked')
        self.assertEqual(self.store.sent_texts, [])

    def test_target_account_changes_before_reply_blocks(self):
        self.ingest()
        self.store.tree = element_tree()
        bridge = self.bridge()
        original_read = bridge.reader.read
        calls = {'n': 0}

        def read_then_switch(authorized=()):
            calls['n'] += 1
            if calls['n'] == 1:
                return original_read(authorized)
            self.store.tree = element_tree(account=OTHER_ACCOUNT)
            return original_read(authorized)
        bridge.reader.read = read_then_switch
        result = bridge.tick()
        self.assertEqual(result['results'][0]['state'], 'reply_blocked')
        self.assertEqual(self.store.sent_texts, [])


class ConfigTests(unittest.TestCase):
    def test_reply_settings_api_validates_whitelist_and_preserves_inspection(self):
        from fastapi.testclient import TestClient
        from acma.console_service import Console, create_app

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'qq.json'
            path.write_text(json.dumps({'enabled': True, 'inspect_only': True,
                                        'inspect_tray_target': [11, 22], 'authorized_accounts': [ACCOUNT]}),
                            encoding='utf-8')
            console = Console(ConversationStore(Path(directory) / 'history'),
                              Store(Path(directory) / 'control'))
            client = TestClient(create_app(console, start_worker=False, token='local-test'))
            client.cookies.set('acma_console', 'local-test')
            endpoint = '/api/qq/reply-settings'
            with patch('acma.qq_bridge.CONFIG_PATH', path):
                initial = client.get(endpoint).json()
                self.assertFalse(initial['enabled'])
                self.assertEqual(initial['contacts'], [{'account': ACCOUNT, 'chat_name': ''}])
                self.assertEqual(client.post(endpoint, json={'enabled': True, 'contacts': []}).status_code, 422)
                self.assertEqual(client.post(endpoint, json={'enabled': True, 'contacts': initial['contacts']}).status_code, 422)
                contacts = [{'account': ACCOUNT, 'chat_name': 'human'}]
                self.assertEqual(client.post(endpoint, json={'enabled': True, 'contacts': contacts * 2}).status_code, 422)
                data = client.post(endpoint, json={'enabled': True, 'contacts': contacts}).json()
                self.assertEqual(data, {'enabled': True, 'accounts': [ACCOUNT], 'contacts': contacts,
                                        'service': {'state': 'starting'}})
                self.assertTrue(load_config().auto_execute)
                self.assertFalse(load_config().inspect_only)
                stopped = client.post(endpoint, json={'enabled': False}).json()
                self.assertFalse(stopped['enabled'])
                self.assertEqual(stopped['contacts'], contacts)
                self.assertTrue(load_config().inspect_only)
                self.assertEqual(load_config().inspect_tray_target, (11, 22))

    def write(self, payload):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / 'config.json'
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                        encoding='utf-8')
        return path

    def test_missing_config_disables_bridge(self):
        config = load_config(Path(tempfile.mkdtemp()) / 'absent.json')
        self.assertFalse(config.enabled)
        self.assertEqual(config.error, 'config_missing')

    def test_enabled_without_accounts_is_refused(self):
        config = load_config(self.write({'enabled': True, 'authorized_accounts': []}))
        self.assertFalse(config.enabled)
        self.assertEqual(config.error, 'enabled_without_authorized_accounts')

    def test_non_numeric_account_is_refused(self):
        config = load_config(self.write({'enabled': True, 'authorized_accounts': ['张三']}))
        self.assertFalse(config.enabled)
        self.assertEqual(config.error, 'authorized_accounts_must_be_numeric')

    def test_defaults_are_off(self):
        config = load_config(self.write({'enabled': True, 'authorized_accounts': [ACCOUNT]}))
        self.assertTrue(config.enabled)
        self.assertFalse(config.auto_wake)
        self.assertFalse(config.auto_execute)
        self.assertFalse(config.auto_reply)


class ParseTests(unittest.TestCase):
    def test_incomplete_tree_is_refused(self):
        snapshot, reason = parse_chat_state(
            {'elements': [{'role': 'Text', 'name': NICK}], 'elements_complete': False},
            pid=1, window_id=2)
        self.assertIsNone(snapshot)
        self.assertEqual(reason, 'window_state_incomplete')

    def test_direction_unknown_stays_unknown(self):
        snapshot, reason = parse_chat_state(
            {'elements': [{'role': 'Text', 'name': NICK, 'depth': 1, 'account': ACCOUNT},
                          {'role': 'ListItem', 'name': BODY, 'depth': 6}],
             'elements_complete': True}, pid=1, window_id=2)
        self.assertEqual(reason, 'ok')
        self.assertIsNone(snapshot.messages[-1].outgoing)


class QueueWiringTests(Harness):
    def test_real_store_is_accepted_and_has_no_cua(self):
        # 审查缺陷回归：生产里 Console.control 是 Store，没有 cua。
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / 'p1-control')
        self.assertFalse(hasattr(store, 'cua'))
        bridge = QqBridge(self.runtime, FakeConsole(self.history, store),
                          config=self.config(), sleeper=lambda: None)
        self.assertIsInstance(bridge.reader, QueueChatReader)
        self.assertIsInstance(bridge.reader.desktop, QueueDesktop)
        self.assertIsInstance(bridge.reader.desktop.dispatcher, QueueDispatcher)
        self.assertIs(bridge.reader.desktop.dispatcher.store, store)


class ReconcileTests(Harness):
    def test_crash_after_consume_before_ack_reconciles(self):
        self.ingest()
        self.store.tree = element_tree()
        bridge = self.bridge()
        signal = bridge._signals()[0]
        bridge.handle(signal)                     # 消费掉信号行，但模拟 ACK 前崩溃
        self.assertTrue(self.runtime.qq.state()['pending'])
        self.assertEqual(bridge._signals(), [])
        result = bridge.tick()
        self.assertEqual(result['state'], 'reconciled')
        self.assertTrue(result['acked'])
        self.assertFalse(self.runtime.qq.state()['pending'])

    def test_reconcile_does_not_clear_a_newer_generation(self):
        self.ingest('old-1')
        self.store.tree = element_tree()
        bridge = self.bridge()
        bridge.handle(bridge._signals()[0])        # 老代次行已消费、未 ACK
        self.ingest('new-1', channel='uia')       # 新代次到来
        before = self.runtime.qq.state()
        self.assertTrue(before['pending'])
        result = bridge.tick()
        # 新代次必须照常处理，不能被"对账"顺手清掉
        self.assertEqual(result['state'], 'handled')
        self.assertEqual(len(result['results']), 1)
        self.assertTrue(self.runtime.qq.state()['pending'] is False
                        or result['results'][0]['state'] in {'duplicate', 'replied'})


class WakeWaitTests(Harness):
    def test_resume_not_running_keeps_pending(self):
        self.ingest()
        self.store.tree = element_tree()
        self.store.mode_value = 'paused'
        # 控制器接受了 resume_requested 但始终没推进到 running
        self.store.control = lambda command: self.store.controls.append(command)
        result = self.bridge(auto_wake=True).tick()
        self.assertEqual(result['results'][0]['state'], 'blocked')
        self.assertEqual(result['results'][0]['reason'], 'resume_timeout')
        self.assertFalse(result['acked'])
        self.assertTrue(self.runtime.qq.state()['pending'])
        self.assertEqual(self.console.submitted, [])
        self.assertEqual([item['spec']['tool'] for item in self.store.specs], [])

    def test_transient_queue_unknown_keeps_pending(self):
        self.ingest()
        self.store.tree = element_tree()

        def failing_get(action_id):
            row = next(item for item in self.store.specs if item['id'] == action_id)
            if row['spec']['tool'] == 'get_window_state':
                return {'id': action_id, 'state': 'unknown', 'result': {}, 'spec': row['spec']}
            return {'id': action_id, 'state': 'succeeded', 'result': self.store._result(row['spec']),
                    'spec': row['spec']}
        self.store.get = failing_get
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'blocked')
        self.assertFalse(result['acked'])
        self.assertTrue(self.runtime.qq.state()['pending'])
        self.assertEqual(self.console.submitted, [])


class ReadbackBaselineTests(Harness):
    def test_historical_identical_text_is_not_a_readback(self):
        self.ingest()
        reply = '[ACMA] 已完成：' + BODY
        tree = element_tree()
        tree['elements'].append({'role': 'ListItem', 'name': reply, 'depth': 6,
                                 'outgoing': True, 'msg_id': 'msg-old', 'at': AT})
        self.store.tree = tree
        original_get = self.store.get

        def get_without_echo(action_id):
            row = original_get(action_id)
            if row['spec']['tool'] == 'press_key':
                # 只保留发送前就存在的历史出向消息；本次发送的"回声"被抹掉
                self.store.tree['elements'] = [
                    e for e in self.store.tree['elements']
                    if not str(e.get('msg_id') or '').startswith('msg-sent')]
            return row
        self.store.get = get_without_echo
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'reply_unknown')

    def test_switch_between_input_and_enter_aborts(self):
        self.ingest()
        self.store.tree = element_tree()
        original_get = self.store.get

        def switch_on_type(action_id):
            row = original_get(action_id)
            if row['spec']['tool'] == 'type_text':
                self.store.tree = element_tree(account=OTHER_ACCOUNT)
            return row
        self.store.get = switch_on_type
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'reply_unknown')
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertIn('type_text', tools)
        self.assertNotIn('press_key', tools)


class ParseContractTests(unittest.TestCase):
    def test_account_is_not_borrowed_from_another_header(self):
        snapshot, reason = parse_chat_state(
            {'elements': [{'role': 'Text', 'name': '无账号', 'depth': 1},
                          {'role': 'Text', 'name': '有账号', 'depth': 1, 'account': ACCOUNT},
                          {'role': 'ListItem', 'name': BODY, 'depth': 6, 'outgoing': False,
                           'msg_id': 'm1', 'at': AT}],
             'elements_complete': True}, pid=1, window_id=2)
        self.assertEqual(reason, 'ok')
        self.assertIsNone(snapshot.account)

    def test_search_box_is_not_chat_input(self):
        tree = {'elements': [{'role': 'Text', 'name': NICK, 'depth': 1, 'account': ACCOUNT},
                             {'role': 'Edit', 'name': '', 'depth': 1, 'search': True},
                             {'role': 'ListItem', 'name': BODY, 'depth': 6, 'outgoing': False,
                              'msg_id': 'm1', 'at': AT}],
                'elements_complete': True}
        snapshot, _ = parse_chat_state(tree, pid=1, window_id=2)
        self.assertFalse(snapshot.input_present)


REAL_ROLES = {'document': 1, 'group': 71, 'button': 44, 'text': 28, 'edit': 1}


def real_shape_tree(*, nick=NICK, body=BODY):
    """按固定客户机实测结构构造：只有 Document/Group/Button/Text/Edit + depth/element_token。

    没有任何 account/msg_id/at/outgoing/unread/chat_input 字段，也没有 ListItem/title/header。
    """
    elements = [{'role': 'Document', 'name': nick, 'depth': 0, 'element_token': 'e0'}]
    index = 1
    for role, count in (('Group', 71), ('Button', 44), ('Text', 26)):
        for _ in range(count):
            elements.append({'role': role, 'name': '', 'depth': 3, 'element_token': 'e%d' % index})
            index += 1
    elements.append({'role': 'Text', 'name': body, 'depth': 6, 'element_token': 'e-body'})
    elements.append({'role': 'Text', 'name': '历史消息', 'depth': 6, 'element_token': 'e-old'})
    elements.append({'role': 'Edit', 'name': '', 'depth': 7, 'element_token': 'e-edit'})
    return {'elements': elements, 'elements_complete': True}


class RealStructureTests(Harness):
    def test_every_read_requests_explicit_elements_format(self):
        self.ingest()
        self.store.tree = element_tree()
        self.bridge().tick()
        reads = [item['spec'] for item in self.store.specs
                 if item['spec']['tool'] == 'get_window_state']
        self.assertTrue(reads)
        for spec in reads:
            self.assertEqual(spec['arguments'].get('tree_format'), 'elements')
            self.assertEqual(spec['arguments'].get('include_accessibility_tree'), True)

    def test_real_tree_is_refused_for_missing_account_evidence(self):
        self.ingest()
        self.store.tree = real_shape_tree()
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'rejected')
        self.assertEqual(result['results'][0]['reason'], 'sender_account_evidence_missing')
        self.assertEqual(self.console.submitted, [])
        self.assertEqual(self.store.sent_texts, [])

    def test_describe_tree_reports_the_real_gaps(self):
        from acma.qq_bridge import describe_tree
        report = describe_tree(real_shape_tree())
        self.assertEqual(report['elements'], 145)
        self.assertEqual(report['roles']['edit'], 1)
        self.assertEqual(report['field_counts']['account'], 0)
        self.assertEqual(report['field_counts']['msg_id'], 0)
        self.assertEqual(report['field_counts']['outgoing'], 0)
        self.assertEqual(report['field_counts']['element_token'], 145)
        self.assertEqual(report['field_counts']['depth'], 145)

    def test_numeric_text_is_never_treated_as_account(self):
        from acma.qq_bridge import parse_chat_state
        tree = real_shape_tree(body='10001 你好')
        snapshot, reason = parse_chat_state(tree, pid=1, window_id=2)
        self.assertEqual(reason, 'ok')
        self.assertIsNone(snapshot.account)


class SendGuardTests(Harness):
    def test_confirmed_draft_and_clock_do_not_wake_or_click(self):
        from datetime import datetime, timedelta
        self.ingest()
        self.store.tree = element_tree()
        bridge = self.bridge()
        bridge.tick()
        before = len(self.store.specs)
        with self.history.db() as db:
            row = db.execute('SELECT detail,reply_text FROM qq_bridge_messages').fetchone()
            proof = json.loads(row[0])
            self.assertEqual(proof['window_id'], 22)
            self.assertTrue(proof['readback'].startswith('confirmed:'))
            proof['readback'] = 'confirmed:new_matching_outgoing'
            db.execute('UPDATE qq_bridge_messages SET detail=?', (json.dumps(proof),))
            times = dict(db.execute("SELECT tool,started FROM qq_action_trace WHERE phase='send'"))
        enter = datetime.fromisoformat(times['press_key'])
        clock = enter.astimezone().strftime('%H:%M')
        self.runtime.qq.ingest([{'channel':'uia','source_id':'uia:22:12:' + str(i),
            'observed_at':at,'payload':{'event':'snapshot-change','text':text}}
            for i,(at,text) in enumerate([(times['type_text'],row[1]),(times['press_key'],clock)])])
        signals = bridge._signals()
        for signal in signals:
            payload = json.loads(signal['payload'])
            self.assertTrue(bridge._own_change(signal, payload, 22))
            self.assertFalse(bridge._own_change(signal, payload, 24))
            payload['observed_at'] = (enter + timedelta(seconds=60)).isoformat()
            self.assertFalse(bridge._own_change(signal, payload, 22))
        self.assertTrue(bridge.tick()['acked'])
        self.assertEqual(len(self.store.specs), before)
        self.assertEqual(len(self.console.submitted), 1)

    def test_confirmed_draft_clock_and_divider(self):
        from datetime import datetime
        self.ingest()
        self.store.tree = element_tree()
        bridge = self.bridge()
        bridge.tick()
        before = len(self.store.specs)
        with self.history.db() as db:
            db.execute("""UPDATE qq_bridge_messages SET detail=json_set(
                detail,'$.readback','confirmed:new_matching_outgoing')""")
            at = db.execute("SELECT finished FROM qq_action_trace WHERE tool='press_key'").fetchone()[0]
        clock = datetime.fromisoformat(at).astimezone().strftime('%H:%M')
        def label(i, text):
            return {'channel':'uia','source_id':'uia:22:35:' + str(i), 'observed_at':at,
                    'payload':{'event':'snapshot-change',
                               'name_b64':base64.b64encode(text.encode()).decode()}}
        self.runtime.qq.ingest([label(0, '新消息')])
        signal = bridge._signals()[0]
        payload = json.loads(signal['payload'])
        self.assertFalse(bridge._own_change(signal, payload, 22))
        self.runtime.qq.ingest([label(1, clock),label(2, '\n')])
        self.assertTrue(bridge._own_change(signal, payload, 22))
        self.assertTrue(bridge.tick()['acked'])
        self.assertEqual(len(self.store.specs), before)
        self.runtime.qq.ingest([label(3, 'another message')])
        self.assertFalse(bridge._own_change(signal, payload, 22))

    def test_bulk_hint_still_requires_profile(self):
        self.runtime.qq.ingest([{'channel':'uia','source_id':'uia:22:456:' + str(i),
            'observed_at':AT, 'payload':{'event':'snapshot-change', 'text':BODY + str(i),
            'detail_b64':base64.b64encode(b'fresh-sidebar-inbound').decode() if i==0 else ''}}
            for i in range(5)])
        self.store.tree = element_tree()
        result = self.bridge(authorized_names=((ACCOUNT, 'human'),)).tick()
        self.assertEqual(result['results'][0]['state'], 'rejected')
        self.assertTrue(self.store.specs)
        self.assertFalse(self.console.submitted)
        self.assertFalse(self.store.sent_texts)

    def test_foreground_clock_without_count(self):
        self.runtime.qq.ingest([
            {'channel': 'uia', 'source_id': 'uia:131862:123:' + str(i),
             'observed_at': AT, 'payload': {'event': 'snapshot-change',
                 'name_b64': base64.b64encode(value.encode()).decode()}}
            for i, value in enumerate(('22:06', BODY))])
        self.store.tree = element_tree()
        result = self.bridge().tick()
        self.assertEqual([r['state'] for r in result['results']], ['ignored', 'replied'])
        self.assertEqual(len(self.console.submitted), 1)

    def test_sidebar_count_and_clock_do_not_trigger_extra_clicks(self):
        self.runtime.qq.ingest([
            {'channel': 'uia', 'source_id': 'uia:131862:123:' + str(i),
             'observed_at': '2026-12-15T13:51:43.1%dZ' % i,
             'payload': {'event': 'snapshot-change', 'text': value}}
            for i, value in enumerate(('1', '21:37', BODY))])
        self.store.tree = element_tree()
        result = self.bridge().tick()
        self.assertEqual([r['state'] for r in result['results']], ['ignored', 'ignored', 'replied'])
        self.assertEqual(len(self.console.submitted), 1)

    def test_uia_chat_open_does_not_queue_history(self):
        self.runtime.qq.ingest([
            {'channel': 'uia', 'source_id': 'redraw-' + str(i), 'observed_at': AT,
             'payload': {'event': 'snapshot-change', 'text': BODY + str(i)}} for i in range(7)])
        bridge = self.bridge()
        for _ in range(2):
            self.assertTrue(all(r['state'] == 'ignored' for r in bridge.tick()['results']))
        self.assertFalse(self.store.specs)
        self.assertFalse(self.console.submitted)

    def test_expired_session_recovers_on_fresh_read_and_uses_new_tokens(self):
        original = self.store.get
        sessions = []
        def get(action_id):
            row = original(action_id)
            spec = row['spec']
            if spec.get('tool') == 'get_window_state':
                sessions.append(spec['arguments']['session'])
                if len(sessions) == 1:
                    row.update(state='failed', result={'error':
                        "session has ended; tool call 'get_window_state' was rejected. Call start_session"})
            if spec.get('tool') == 'click':
                self.assertEqual(spec['arguments']['session'], sessions[-1])
                self.assertNotEqual(sessions[0], sessions[-1])
            return row
        self.store.get = get
        self._paired_round_trip()
        self.assertEqual(len(set(sessions)), 2)
        self.assertEqual(len(self.console.submitted), 1)
        self.assertEqual(sum(x['spec'].get('tool')=='press_key' for x in self.store.specs), 1)

    def test_paired_contact_rechecked_through_profile_before_input_and_enter(self):
        self._paired_round_trip()

    def _paired_round_trip(self):
        self.ingest(preview=BODY)
        self.store.tree = {'elements_complete': True, 'elements': [
            {'role': 'Button', 'label': 'human', 'element_token': 'contact-title'},
            {'role': 'Text', 'label': BODY, 'depth': 10},
            {'role': 'Edit', 'chat_input': True, 'element_token': 'chat-edit',
             'focused': True, 'value': ''},
        ]}
        original = self.store._result
        checks = []
        pending = False

        def transport(spec):
            nonlocal pending
            if spec.get('tool') == 'click':
                self.assertFalse(pending)
                pending = True
            elif spec.get('tool') == 'list_windows' and pending:
                pending = False
                first = original(spec)
                self.store.windows.append({'pid': 11, 'window_id': 33, 'app_name': 'QQ.exe'})
                return first
            if spec['kind'] == 'command':
                checks.append(len(self.store.sent_texts))
                self.store.windows.pop()
                return {'stdout': json.dumps({'matched': True, 'profile_closed': True,
                                               'directions': [{'text': BODY, 'outgoing': False}]})}
            return original(spec)

        self.store._result = transport
        result = self.bridge(authorized_names=((ACCOUNT, 'human'),)).tick()
        self.assertEqual(result['results'][0]['state'], 'replied')
        self.assertEqual(checks, [0, 0, 1, 1])
        self.assertEqual(len(self.store.sent_texts), 1)

    def test_focus_evidence_missing_aborts_before_input(self):
        self.ingest()
        tree = element_tree()
        for element in tree['elements']:
            if element.get('role') == 'Edit':
                element['focused'] = None
        self.store.tree = tree
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'reply_blocked')
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertNotIn('type_text', tools)

    def test_unverified_input_requires_draft_and_outgoing_readback(self):
        self.ingest()
        self.store.tree = element_tree()
        original = self.store.get

        def unverified(action_id):
            row = original(action_id)
            if row['spec']['tool'] in ('type_text', 'press_key'):
                row['state'] = 'unverified'
            return row

        self.store.get = unverified
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'replied')
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertEqual(tools.count('type_text'), 1)
        self.assertEqual(tools.count('press_key'), 1)

    def test_draft_not_visible_blocks_enter(self):
        self.ingest()
        self.store.tree = element_tree()
        original_get = self.store.get

        def drop_draft(action_id):
            row = original_get(action_id)
            if row['spec']['tool'] == 'type_text':
                for element in self.store.tree['elements']:
                    if str(element.get('role') or '').lower() == 'edit':
                        element['value'] = ''
            return row
        self.store.get = drop_draft
        result = self.bridge().tick()
        self.assertEqual(result['results'][0]['state'], 'reply_unknown')
        tools = [item['spec']['tool'] for item in self.store.specs]
        self.assertNotIn('press_key', tools)


if __name__ == '__main__':
    unittest.main()
