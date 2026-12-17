"""Run after npm run build. Requires Playwright Chromium and the console venv.
No model worker or Hyper-V session is started.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import os

ROOT = Path(__file__).resolve().parents[2]


def serve():
    import socket
    import uvicorn
    sys.path.insert(0, str(ROOT / 'src'))
    from acma.console_service import Console, create_app
    from acma.conversation import ConversationStore
    from acma.control import Store
    from acma.knowledge import Knowledge

    base = Path(sys.argv[2])
    ledger = ConversationStore(base / 'conversation')
    ledger._knowledge = Knowledge(ledger, {'enabled': False, 'database': str(base / 'test.sqlite3')})
    console = Console(ledger, Store(base / 'control'))
    ledger.create_task('整理会议纪要')
    task = ledger.create_task('销售记录核对')
    ledger.event(task, {'kind': 'plan_updated', 'value': {'revision': 1, 'steps': [
        {'id':'s1', 'title':'读取明细', 'status':'in_progress'},
        {'id':'s2', 'title':'核对数据', 'status':'pending', 'depends_on':['s1']},
        {'id':'s3', 'title':'汇总结果', 'status':'pending', 'depends_on':['s2']}]}})
    for index, (step, tool) in enumerate([('s1','list_windows'),('s2','click'),('s1','get_window_state')]):
        ledger.event(task, {'kind':'native_tool_result','tool':tool,'step_id':step,
                            'result':{'effect':'confirmed','action_id':f'fixture-{index}'},'seconds':.2})
    ledger.message(task, 'assistant', '已创建核对计划，等待执行。')
    app = create_app(console, start_worker=False)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        print(sock.getsockname()[1], flush=True)
        uvicorn.Server(uvicorn.Config(app, log_level='warning')).run(sockets=[sock])


def smoke(url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={'width':1440, 'height':900})
        def capture(name):
            directory = os.environ.get('ACMA_STUDIO_OUTPUT')
            if directory:
                page.screenshot(path=Path(directory) / name)
        page.set_default_timeout(5500)
        errors = []
        page.on('pageerror', lambda err: errors.append(str(err)))
        page.on('response', lambda r: errors.append((r.status,r.url)) if r.status >= 400 else None)
        page.goto(url)
        def button(name):
            return page.get_by_role('button', name=name, exact=True)
        def click(name):
            button(name).first.click()
        page.locator('.task-row').filter(has_text='销售记录核对').click()
        card = page.locator('.react-flow__node[data-id="goal"]')
        card.wait_for()
        page.wait_for_timeout(600)
        capture('studio.png')
        print('page', errors, flush=True)
        rect = card.bounding_box()
        x, y = rect['x']+70,rect['y']+35
        page.mouse.move(x,y)
        page.mouse.down()
        page.mouse.move(x+62,y+18,steps=12)
        page.mouse.up()
        assert abs(card.bounding_box()['x']-rect['x']) > 30
        moved = card.evaluate('e=>e.style.transform')
        page.reload()
        card.wait_for()
        page.wait_for_timeout(500)
        assert card.evaluate('e=>e.style.transform') == moved
        click('恢复排版')
        page.wait_for_timeout(300)
        assert card.evaluate('e=>e.style.transform') != moved
        card.click()
        page.get_by_role('tab', name='过程').click()
        click('节点染色')
        click('紫色')
        click('节点染色')
        assert card.locator('.compact-node').evaluate('e=>e.style.background')=='rgb(115, 76, 153)'
        card.click(button='right')
        click('恢复状态颜色')
        click('节点染色')
        for scope in ('full','view'):
            page.select_option('[aria-label="SVG导出范围"]',scope)
            with page.expect_download() as download:
                click('导出 SVG')
            import xml.etree.ElementTree as ET
            assert ET.parse(download.value.path()).getroot().tag.endswith('svg')
        with page.expect_response('**/graph?full=true') as graph:
            click('完整流程')
        assert graph.value.ok
        page.locator('.column-index strong',has_text='共 3 个动作').wait_for()
        page.wait_for_timeout(350)
        capture('columns.png')
        positions=page.locator('.react-flow__node').evaluate_all(
            'els=>Object.fromEntries(els.map(e=>[e.dataset.id,e.getBoundingClientRect().x]))')
        for n in graph.value.json()['nodes']:
            assert n['id'] in positions
            if n['step_id']:
                assert abs(positions[n['id']]-positions['step:'+n['step_id']])<1
        assert positions['step:s1']<positions['step:s2']<positions['step:s3']
        click('步骤总览')
        page.locator('.compact-node').first.wait_for()
        click('展开步骤 读取明细')
        page.locator('.trace-expand').first.wait_for()
        click('折叠全部步骤')
        click('步骤列表')
        page.locator('.plan-steps button').first.click()
        click('时间线')
        page.locator('.run-timeline button').first.wait_for()
        click('执行路线图')
        click('对话')
        click('运行日志')
        page.locator('.dock-detail details').first.wait_for()
        click('对话')
        click('浮动对话')
        click('停靠对话')
        click('角色与技能')
        page.get_by_role('tab',name='角色与技能').wait_for()
        for label in ['任务与思考','模型与 API','虚拟机连接','QQ 回复','角色与技能','外观与流程图','图形导出','历史与数据','记忆管理']:
            page.get_by_role('tab',name=label,exact=True).click()
        page.keyboard.press('Escape')
        page.locator('.supplement input').check()
        page.locator('#task-composer').fill('保留任务草稿')
        page.locator('.task-row').filter(has_text='整理会议纪要').click()
        assert not page.locator('#task-composer').input_value()
        page.locator('.task-row').filter(has_text='销售记录核对').click()
        assert page.locator('#task-composer').input_value()=='保留任务草稿'
        page.get_by_label('搜索任务').fill('销售记录')
        click('查找')
        page.locator('.task-row').filter(has_text='销售记录核对').click()
        click('全屏画布')
        click('还原画布')
        click('折叠任务')
        click('展开任务')
        click('切换主题')
        page.wait_for_timeout(350)
        capture('light.png')
        click('切换主题')
        page.locator('.new-task-button').click()
        page.locator('#task-composer').fill('临时账本新增任务')
        with page.expect_response('**/api/messages') as res:
            page.locator('#task-composer').press('Control+Enter')
        assert res.value.ok, res.value.text()
        page.locator('.viewed-task h2').get_by_text('临时账本新增任务').wait_for()
        page.locator('.supplement input').check()
        page.locator('#task-composer').fill('核对新增任务的补充')
        with page.expect_response('**/api/messages') as supplement:
            page.locator('#task-composer').press('Control+Enter')
        assert supplement.value.ok, supplement.value.text()
        assert supplement.value.request.post_data_json['target_task_id']==res.value.json()['task_id']
        click('关闭对话')
        for width,height in [(1280,720),(1024,768),(390,844)]:
            page.set_viewport_size({'width':width,'height':height})
            page.wait_for_timeout(250)
            capture('studio-'+str(width)+'.png')
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            bounds=card.bounding_box()
            assert bounds and bounds['x']>=0 and bounds['x']+bounds['width']<=width
            click('打开对话')
            click('关闭对话')
        assert not errors, errors
        print('PASS')


if __name__ == '__main__':
    if '--serve' in sys.argv:
        serve()
    else:
        python = ROOT / 'runtime/deepagents/venv/Scripts/python.exe'
        with tempfile.TemporaryDirectory() as temp:
            server = subprocess.Popen([python, '-X', 'utf8', __file__, '--serve', temp],
                                      stdout=subprocess.PIPE, text=True)
            try:
                import time
                port = int(server.stdout.readline())
                import socket
                deadline = time.monotonic() + 10
                while True:
                    try:
                        with socket.create_connection(('127.0.0.1',port),timeout=.5):
                            break
                    except OSError:
                        if server.poll() is not None or time.monotonic() >= deadline:
                            raise
                        time.sleep(.05)
                smoke('http://127.0.0.1:'+str(port))
            finally:
                server.terminate()
                server.wait(timeout=10)
