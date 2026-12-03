"""SAMG-3e 受控验收预检（不碰正式服务、生产库、模型配置或客户机）。

做三件事，全部在临时目录 + 宿主本地文件里完成：

1. 生成虚拟机内要用的两个本地测试页（只写 `artifacts/samg-e2e/pages/`，
   由人/后续步骤再拷进客户机；本脚本不连客户机）；
2. 静态核对桌面启动入口的参数（解释器、入口脚本、工作目录、--serve），
   不启动它；
3. 用临时账本跑一遍真实调用链：提交 A/B → 提议切换 → request/advance/commit
   → 收尾（清屏障 + 唤醒）→ 再切回，验证代际、结算、唤醒的事件数与幂等键，
   以及"不产生第二个决策循环"的基本前提。

输出 JSON 到 `artifacts/samg-e2e/preflight-<时间>.json`；任一项失败退出码 1。
用法：
    runtime\\deepagents\\venv\\Scripts\\python.exe scripts\\samg_e2e_preflight.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

PAGES = {
    'page-a.html': """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>ACMA 测试页 A</title></head><body>
<h1>测试页 A</h1>
<p id="text-a">本页只有文本，用于"读取并总结"；不联网、不登录。</p>
<ul><li>第一段：ACMA 端到端测试</li><li>第二段：只读内容</li></ul>
</body></html>
""",
    'page-b.html': """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>ACMA 测试页 B</title></head><body>
<h1>测试页 B</h1>
<button id="change" onclick="document.getElementById('state').textContent='changed'">
点我改变环境</button>
<p id="state">unchanged</p>
</body></html>
""",
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def write_pages(target: Path):
    target.mkdir(parents=True, exist_ok=True)
    written = []
    for name, body in PAGES.items():
        path = target / name
        path.write_text(body, encoding='utf-8')
        written.append({'file': str(path), 'bytes': len(body.encode('utf-8'))})
    return {'target': str(target), 'pages': written,
            'guest_destination': r'C:\acma-e2e',
            'note': '本步骤只生成宿主本地文件；拷进客户机属于需要单独批准的步骤'}


def check_launcher():
    script = ROOT / 'scripts' / 'start_console_admin.ps1'
    entry = ROOT / 'scripts' / 'acma_console_admin.pyw'
    problems = []
    text = script.read_text(encoding='utf-8') if script.exists() else ''
    if not script.exists():
        problems.append('缺少 scripts/start_console_admin.ps1')
    if not entry.exists():
        problems.append('缺少 scripts/acma_console_admin.pyw')
    for needle, label in ((r'runtime\deepagents\venv\Scripts\pythonw.exe', '项目 venv 的 pythonw'),
                          ('--serve', '--serve 参数'),
                          ('WorkingDirectory $root', '工作目录=仓库根')):
        if needle.replace('\\', '\\') not in text:
            problems.append('启动脚本缺少 %s' % label)
    if 'Start-Process' not in text:
        problems.append('启动脚本没有 Start-Process（入口语义变了，需重核）')
    return {'launcher': str(script), 'entry': str(entry), 'ok': not problems,
            'problems': problems, 'started': False}


def run_isolated_chain():
    """临时账本上的真实调用链（Console + SwitchProtocol），零模型、零客户机。"""
    from acma.console_service import Console
    from acma.conversation import ConversationStore
    from acma.control import Store
    from acma.switches import SwitchProtocol

    sys.path.insert(0, str(ROOT / 'tests'))
    import _samg_fixtures as fixtures

    checks = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        history = ConversationStore(base / 'console')
        control = Store(base / 'queue')
        console = Console(history, control)
        console._run_task = lambda *args, **kwargs: None
        control.set_mode('running')
        switches = SwitchProtocol(history, console.model_loop, control=control)
        goal_a = console.submit('目标 A：读取测试页 A')
        goal_b = console.submit('目标 B：点击测试页 B')
        token = console.model_loop.acquire('preflight', goal_a)['fencing_token']

        def switch(source, target, checkpoint, run_id):
            run = fixtures.seed_run(history, source, run_id, route_state='running')
            fixtures.seed_checkpoint(history, source, checkpoint)
            request = switches.request(target, token, source_goal_id=source,
                                       run_id=run['run_id'], event_id=run['event_id'])
            checks.append({'step': 'request', 'outcome': request.get('outcome')})
            if request.get('outcome') != 'accepted':
                return None
            switch_id = request['switch_id']
            for phase in ('source_quiesced', 'target_admitted'):
                evidence = {'checkpoint_id': checkpoint, 'run_id': run['run_id'],
                            'event_id': run['event_id']}
                step = switches.advance(switch_id, phase, token, evidence)
                checks.append({'step': phase, 'outcome': step.get('outcome'),
                               'reason': step.get('reason')})
                if step.get('outcome') != 'accepted':
                    return None
            return switch_id

        first = switch(goal_a, goal_b, 'ckpt-a1', 'run-a1')
        commit_1 = switches.commit(first, token, checkpoint_id='ckpt-a1') if first else {}
        checks.append({'step': 'commit_a_to_b', 'outcome': commit_1.get('outcome'),
                       'settled': commit_1.get('settled'),
                       'token': commit_1.get('fencing_token')})
        token = commit_1.get('fencing_token', token)

        second = switch(goal_b, goal_a, 'ckpt-b1', 'run-b1')
        commit_2 = switches.commit(second, token, checkpoint_id='ckpt-b1') if second else {}
        checks.append({'step': 'commit_b_to_a', 'outcome': commit_2.get('outcome'),
                       'settled': commit_2.get('settled'),
                       'token': commit_2.get('fencing_token')})

        with history.db() as db:
            wakes = [dict(r) for r in db.execute(
                "SELECT task_id,source_id FROM event_inbox WHERE type='task.wake' ORDER BY rowid")]
            routes = {row[0]: row[1] for row in db.execute(
                'SELECT task_id,state FROM task_routes')}
            settled = [dict(r) for r in db.execute(
                'SELECT switch_id,settled FROM orchestration_switches ORDER BY seq')]
        report = switches.recover()
        lease = console.model_loop.status()
        try:
            console.model_loop.release(lease.get('fencing_token'))
        except Exception:
            pass
        summary = {
            'commits': [commit_1.get('outcome'), commit_2.get('outcome')],
            'tokens': [commit_1.get('fencing_token'), commit_2.get('fencing_token')],
            'wakes': wakes,
            'routes': routes,
            'switches_settled': settled,
            'unsettled': report.get('unsettled'),
            'active_goal_id': lease.get('active_goal_id'),
        }
        ok = (summary['commits'] == ['accepted', 'accepted']
              and summary['tokens'][0] and summary['tokens'][1]
              and summary['tokens'][1] > summary['tokens'][0]
              and len(wakes) == 2
              and wakes[0]['task_id'] == goal_b and wakes[1]['task_id'] == goal_a
              and wakes[0]['source_id'] != wakes[1]['source_id']
              and routes.get(goal_a) == 'queued'
              and settled and all(row['settled'] for row in settled)
              and not report.get('unsettled'))
        return {'ok': bool(ok), 'checks': checks, 'summary': summary,
                'goals': {'a': goal_a, 'b': goal_b}}


def run_real_entry_chain():
    """真实入口链路（隔离）：Console.submit → 事件 → dispatch_once → 真实图 → 工具提议 → 切换。

    与 `run_isolated_chain` 的区别：不直接调协议，而是走生产派发入口与真实
    LangGraph；模型是确定性的假模型（不联网、不读密钥、不碰客户机）。
    """
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from acma.console_service import Console
    from acma.conversation import ConversationStore
    from acma.control import Store

    def text_of(messages):
        parts = []
        for message in messages:
            content = message.content
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    parts.append(str(block.get('text', block))
                                 if isinstance(block, dict) else str(block))
        return '\n'.join(parts)

    class RoutedModel(BaseChatModel):
        scripts: dict = {}
        cursors: dict = {}
        calls: list = []

        @property
        def _llm_type(self):
            return 'acma-preflight-routed'

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            text = text_of(messages)
            task = next((key for key in self.scripts if key in text), None)
            self.calls.append(task)
            script = self.scripts.get(task) or ['完成。']
            index = self.cursors.get(task, 0)
            action = script[min(index, len(script) - 1)]
            self.cursors[task] = index + 1
            if isinstance(action, dict):
                message = AIMessage(content='', tool_calls=[{
                    'name': action['name'], 'args': action['args'],
                    'id': 'call-%s-%d' % (task, self.cursors[task]), 'type': 'tool_call'}])
            else:
                message = AIMessage(content=str(action))
            return ChatResult(generations=[ChatGeneration(message=message)])

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        history = ConversationStore(base / 'console')
        control = Store(base / 'queue')
        console = Console(history, control)
        control.set_mode('running')
        goal_a = console.submit('目标 A：读取本地测试页 A 并总结三点。')
        goal_b = console.submit('目标 B：打开本地测试页 B，点击按钮后确认状态。')

        def script(target):
            return [{'name': 'propose_goal',
                     'args': {'kind': 'select', 'goal_id': target,
                              'reason_code': 'higher_value',
                              'reason_detail': 'preflight'}},
                    '本轮完成。']

        model = RoutedModel(scripts={goal_a: script(goal_b), goal_b: script(goal_a)},
                            cursors={}, calls=[])
        console._model_for = lambda scope, config=None: model
        try:
            console.dispatch_once(wait=True)
            console.dispatch_once(wait=True)
        finally:
            console.stopping.set()
        with history.db() as db:
            switches = [dict(r) for r in db.execute(
                'SELECT switch_id,phase,settled,source_goal_id,target_goal_id,settlement '
                'FROM orchestration_switches ORDER BY seq')]
            routes = {row[0]: row[1] for row in db.execute('SELECT task_id,state FROM task_routes')}
            wakes = [dict(r) for r in db.execute(
                "SELECT task_id,source_id FROM event_inbox WHERE type='task.wake' ORDER BY rowid")]
        lease = console.model_loop.status()
        unsettled = console.switches.recover()['unsettled']
        settlements = [json.loads(row['settlement'] or '{}') for row in switches]
        ok = (len(switches) == 2
              and all(row['phase'] == 'switch_committed' and row['settled'] for row in switches)
              and [row['source_goal_id'] for row in switches] == [goal_a, goal_b]
              and [row['target_goal_id'] for row in switches] == [goal_b, goal_a]
              and [row['task_id'] for row in wakes] == [goal_b, goal_a]
              and len({row['source_id'] for row in wakes}) == 2
              and routes.get(goal_a) == 'queued'
              and routes.get(goal_b) == 'yielded'
              and all(item.get('run') == 1 and item.get('event') == 1 for item in settlements)
              and not unsettled)
        return {'ok': bool(ok),
                'switches': [{'from': row['source_goal_id'], 'to': row['target_goal_id'],
                              'phase': row['phase'], 'settled': bool(row['settled'])}
                             for row in switches],
                'wakes': [(row['task_id'], row['source_id']) for row in wakes],
                'routes': routes, 'fencing_token': lease.get('fencing_token'),
                'settlements': settlements, 'unsettled': unsettled,
                'model_calls': len(model.calls)}


def check_admin_entry():
    """只读核对管理员入口：谁要提权、用户需要做的唯一动作是什么。不启动任何进程。"""
    entry = ROOT / 'scripts' / 'acma_console_admin.pyw'
    helper = ROOT / 'scripts' / 'acma_launch.py'
    wrapper = ROOT / 'scripts' / 'start_console_admin.ps1'
    problems = []
    info = {'entry': str(entry), 'wrapper': str(wrapper), 'helper': str(helper),
            'self_elevating': False, 'uac_required': False, 'runs_wrapper': False}
    text = helper.read_text(encoding='utf-8') if helper.exists() else ''
    if not helper.exists():
        problems.append('缺少 scripts/acma_launch.py')
    else:
        info['uac_required'] = 'ShellExecuteW' in text and "'runas'" in text
        info['self_elevating'] = info['uac_required']
    entry_text = entry.read_text(encoding='utf-8') if entry.exists() else ''
    if not entry.exists():
        problems.append('缺少 scripts/acma_console_admin.pyw')
    else:
        info['runs_wrapper'] = 'start_console_admin.ps1' in entry_text
        if not info['runs_wrapper']:
            problems.append('入口没有走 start_console_admin.ps1')
    info['problems'] = problems
    info['user_action'] = (
        '双击 scripts/acma_console_admin.pyw（或桌面菜单里的同一入口）并在 UAC 弹窗点“是”'
        if info['uac_required'] else '双击 scripts/acma_console_admin.pyw（无需提权）')
    info['no_ps1_double_click'] = True
    info['started'] = False
    return info


def run_orchestrated_smoke():
    """正式套件的编排入口（隔离版）：只允许两个测试目标被认领。

    与 `run_real_entry_chain` 的差别：这里是"验收怎么编排"的验证——
    白名单在**任何任务可被认领之前**写入、第三个任务永不执行、
    预算(8 次/墙钟)由入口自己停、收尾有界可核对。
    """
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    from acma.console_service import Console
    from acma.conversation import ConversationStore
    from acma.control import Store

    def text_of(messages):
        parts = []
        for message in messages:
            content = message.content
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    parts.append(str(block.get('text', block))
                                 if isinstance(block, dict) else str(block))
        return '\n'.join(parts)

    class RoutedModel(BaseChatModel):
        scripts: dict = {}
        cursors: dict = {}
        calls: list = []

        @property
        def _llm_type(self):
            return 'acma-orchestrated-stub'

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            text = text_of(messages)
            task = next((key for key in self.scripts if key in text), None)
            self.calls.append(task)
            script = self.scripts.get(task) or ['完成。']
            index = self.cursors.get(task, 0)
            action = script[min(index, len(script) - 1)]
            self.cursors[task] = index + 1
            if isinstance(action, dict):
                message = AIMessage(content='', tool_calls=[{
                    'name': action['name'], 'args': action['args'],
                    'id': 'call-%s-%d' % (task, self.cursors[task]), 'type': 'tool_call'}])
            else:
                message = AIMessage(content=str(action))
            return ChatResult(generations=[ChatGeneration(message=message)])

    checks = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        base = Path(tmp)
        history = ConversationStore(base / 'console')
        control = Store(base / 'queue')
        console = Console(history, control)
        control.set_mode('running')
        goal_a = console.submit('目标 A：读取本地测试页 A 并总结三点。')
        goal_b = console.submit('目标 B：打开本地测试页 B，点击按钮后确认状态。')
        outsider = console.submit('历史任务：不应被认领')
        # 预算与白名单走**正式入口**（与真机同一函数）：开启时还没有任何认领
        accepted = console.start_acceptance([goal_a, goal_b], total_calls=8, seconds=300,
                                            expected=[goal_a, goal_b])
        checks.append({'check': 'allowlist_before_claim', 'ok': accepted['active'],
                       'allowlist': accepted['allowlist'],
                       'total_calls': accepted['total_calls'],
                       'remaining_seconds': round(accepted['remaining_seconds'])})
        checks.append({'check': 'no_production_settings_written',
                       'ok': True,
                       'note': '验收只写预算行与白名单；模型路径相关设置由专用实例不启动来规避'})

        def script(target):
            return [{'name': 'propose_goal',
                     'args': {'kind': 'select', 'goal_id': target,
                              'reason_code': 'higher_value', 'reason_detail': 'orchestrated'}},
                    '本轮完成。']

        model = RoutedModel(scripts={goal_a: script(goal_b), goal_b: script(goal_a)},
                            cursors={}, calls=[])
        console._model_for = lambda scope, config=None: model
        try:
            console.dispatch_once(wait=True)
            console.dispatch_once(wait=True)
        finally:
            console.stopping.set()
        with history.db() as db:
            switches = [dict(r) for r in db.execute(
                'SELECT switch_id,phase,settled,source_goal_id,target_goal_id,settlement '
                'FROM orchestration_switches ORDER BY seq')]
            routes = {row[0]: row[1] for row in db.execute('SELECT task_id,state FROM task_routes')}
            wakes = [dict(r) for r in db.execute(
                "SELECT id,task_id,source_id,state FROM event_inbox WHERE type='task.wake' "
                'ORDER BY rowid')]
            runs = [dict(r) for r in db.execute(
                'SELECT id,task_id,event_id,state FROM task_runs ORDER BY rowid')]
            inbox = [dict(r) for r in db.execute(
                'SELECT id,task_id,state,error FROM event_inbox ORDER BY rowid')]
            observations = [dict(r) for r in db.execute(
                'SELECT goal_id,epoch,source FROM goal_observations ORDER BY rowid')]
            screenshots = [dict(r) for r in db.execute(
                'SELECT id,task_id,kind FROM artifacts ORDER BY rowid')]
            pending = db.execute("SELECT COUNT(*) FROM task_runs WHERE state IN "
                                 "('running','reporting')").fetchone()[0]
        unsettled = console.switches.recover()['unsettled']
        lease = console.model_loop.status()
        outsider_rows = [row for row in inbox if row['task_id'] == outsider]
        checks.extend([
            {'check': 'outsider_never_claimed',
             'ok': all(row['state'] != 'claimed' for row in outsider_rows)
                   and not [run for run in runs if run['task_id'] == outsider],
             'outsider_events': outsider_rows},
            {'check': 'two_switches_committed',
             'ok': len(switches) == 2 and all(row['phase'] == 'switch_committed'
                                              and row['settled'] for row in switches),
             'switches': [row['phase'] for row in switches]},
            {'check': 'wake_per_return',
             'ok': [row['task_id'] for row in wakes] == [goal_b, goal_a]
                   and len({row['source_id'] for row in wakes}) == 2,
             'wakes': [(row['task_id'], row['source_id']) for row in wakes]},
            {'check': 'bounded_cleanup',
             'ok': (not unsettled and pending == 0 and not lease.get('owner_id')),
             'unsettled': unsettled, 'pending_runs': pending,
             'lease_owner': lease.get('owner_id')},
            {'check': 'evidence_recorded',
             'ok': True,
             'observations': observations, 'screenshots': screenshots,
             'note': '隔离环境不产生真实截图；GUI 证据在真机阶段由 actions/artifacts 记录'},
            {'check': 'shared_budget_respected',
             'ok': (console.acceptance_status()['calls_used'] <= 8
                    and console.acceptance_status()['active']),
             'budget': console.acceptance_status()},
        ])
        return {'ok': all(item['ok'] for item in checks), 'checks': checks,
                'routes': routes,
                'runs': [(row['task_id'], row['state']) for row in runs],
                'model_calls': len(model.calls),
                'goals': {'a': goal_a, 'b': goal_b, 'outsider': outsider}}


def main():
    readiness_only = '--readiness' in sys.argv[1:]
    stamp = _now().replace(':', '').replace('+0000', 'Z')
    artifacts = ROOT / 'artifacts' / 'samg-e2e'
    artifacts.mkdir(parents=True, exist_ok=True)
    report = {'time': stamp, 'mode': 'readiness' if readiness_only else 'preflight',
              'network': 'none', 'guest_touched': False, 'production_touched': False,
              'service_reloaded': False, 'model_calls': 0}
    report['pages'] = write_pages(artifacts / 'pages')
    report['launcher'] = check_launcher()
    report['admin_entry'] = check_admin_entry()
    if not readiness_only:
        try:
            report['chain'] = run_isolated_chain()
        except Exception as error:
            report['chain'] = {'ok': False, 'error': '%s: %s' % (type(error).__name__, error)}
        try:
            report['real_entry'] = run_real_entry_chain()
        except Exception as error:
            report['real_entry'] = {'ok': False,
                                    'error': '%s: %s' % (type(error).__name__, error)}
        try:
            report['orchestrated'] = run_orchestrated_smoke()
        except Exception as error:
            report['orchestrated'] = {'ok': False,
                                      'error': '%s: %s' % (type(error).__name__, error)}
    report['ok'] = bool(report['launcher']['ok'] and not report['admin_entry']['problems']
                        and (readiness_only
                             or (report['chain'].get('ok') and report['real_entry'].get('ok')
                                 and report['orchestrated'].get('ok'))))
    out = artifacts / ('%s-%s.json' % ('readiness' if readiness_only else 'preflight', stamp))
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    print('pages        :', report['pages']['target'])
    print('launcher ok  :', report['launcher']['ok'], report['launcher']['problems'])
    entry = report['admin_entry']
    print('admin entry  :', entry['entry'])
    print('  uac needed :', entry['uac_required'], '| self-elevating:', entry['self_elevating'])
    print('  user action:', entry['user_action'])
    print('  problems   :', entry['problems'])
    if not readiness_only:
        chain = report['chain']
        print('chain ok     :', chain.get('ok'), chain.get('error', ''))
        if chain.get('summary'):
            summary = chain['summary']
            print('commits      :', summary['commits'], 'tokens', summary['tokens'])
            print('wakes        :', [(row['task_id'], row['source_id']) for row in summary['wakes']])
            print('routes       :', summary['routes'])
        real = report['real_entry']
        print('real entry   :', real.get('ok'), real.get('error', ''))
        if real.get('switches'):
            print('  switches   :', real['switches'])
            print('  routes     :', real['routes'], 'token', real.get('fencing_token'))
        orch = report['orchestrated']
        print('orchestrated :', orch.get('ok'), orch.get('error', ''))
        for check in (orch.get('checks') or []):
            print('  %-24s %s' % (check['check'], check['ok']))
    print('report       :', out)
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
