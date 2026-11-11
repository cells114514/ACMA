"""Local test-page permission profile, not an arbitrary application permission grant."""
import time
from .p2_desktop_agent import BrowserSearchPolicy,tool_definitions,check_shape
from .p2_capabilities import fixture_events,COMMANDS,visual_correct


class FixturePolicy(BrowserSearchPolicy):
    capabilities=True
    def __init__(self,text='ACMA Agent Test',requirements=None,allowed_tools=None):
        super().__init__(text)
        self.requirements=requirements or {}
        self.bounds={};self.command_files=['result.txt'];self.command_results={}
        self.visual_expected='浅蓝色';self.visual_result=None
        self.confirmed_tools=set();self.observed_tools=set()
        self.allowed_tools=set(allowed_tools or [t['name'] for t in tool_definitions()])

    def describe(self):
        description=super().describe()
        description.update(scope='仅固定ACMA本地测试页中的控件及本轮专用命令目录；禁止导航到其他页面或操作个人软件。',
            input_scope='仅本地测试文本框的授权文本；禁止导航或向外部页面提交。',
            completion=self.requirements,expected_text=self.query,command_files=self.command_files,
            confirmed_tools=sorted(self.confirmed_tools),
            task_postconditions_met=self.verified(getattr(self,'last_state',{})),
            commands='仅list_files/read_text/write_text/wait配方；action_id属于本Agent，禁止任意PowerShell或其他路径。',
            screenshot='get_window_state include_screenshot=true返回窗口截图，get_desktop_state返回桌面截图。用current_capture.capture及原图坐标。')
        description['recovery']='固定本地页空白或没有Document时，可用hotkey keys=["ctrl","r"]刷新再读取；不要关闭窗口或系统弹窗。'
        description['capture_contract']='bring_to_front也会使旧截图失效。拖拽只接受已激活窗口的新capture。必须声明coordinate_space：元素screenshot_frame是screenshot_pixels；视觉0..1000坐标须标normalized_1000，控制器转换，不能混用或自动猜测。'
        if 'launch_app' not in self.allowed_tools:description.pop('launch',None)
        return description

    def check_window_input(self,args):
        identity=(args['pid'],args['window_id'])
        if identity not in self.windows or not self.windows[identity].startswith('ACMA Browser Control Test - '):raise ValueError('Not the dedicated fixture window')
        if identity!=self.activated or time.monotonic()-self.activation_time>self.activation_seconds:raise ValueError('Model must explicitly activate this window; activation invalidates captures, so obtain a fresh screenshot afterwards')

    def validate(self,tool,args):
        definitions={t['name']:t for t in tool_definitions()}
        if tool not in self.allowed_tools or tool not in definitions:raise ValueError('Tool not authorized by fixture task')
        check_shape(args,definitions[tool]['parameters'])
        if tool in COMMANDS or tool in {'finish','ask_human','list_apps','get_screen_size','get_cursor_position','health_report','get_desktop_state','visual_answer'}:return
        if tool in {'launch_app','list_windows','get_window_state','get_focus_state','bring_to_front','find_elements','scroll_to_element'}:
            return super().validate(tool,args)
        if tool=='move_cursor':
            if (args['pid'],args['window_id']) not in self.windows:raise ValueError('Cursor target is not an authorized fixture window')
            return
        self.check_window_input(args)
        if tool in {'click','double_click','right_click','replace_field'} and args.get('element_token'):
            element=self.elements.get((args['pid'],args['window_id']),{}).get(args['element_token'])
            if not element or not element.get('enabled') or not element.get('in_web_content'):raise ValueError('Only fresh local-page elements are writable')
            if tool=='replace_field' and element.get('label')!='测试文本':raise ValueError('Replacement requires fixture editor target')
        if tool in {'type_text','replace_field'} and args['text']!=self.query:raise ValueError('Text outside fixture task')
        if tool in {'hotkey','press_key'}:
            if tool=='hotkey' and not 2<=len(args['keys'])<=4:raise ValueError('Hotkey requires modifiers and one key')
            key=args['keys'][-1].lower() if tool=='hotkey' else args['key'].lower()
            mods=args['keys'][:-1] if tool=='hotkey' else args['modifiers']
            if key not in {'a','tab','home','end','escape','enter','space','l','r'} or any(m not in {'ctrl','alt','shift'} for m in mods):raise ValueError('Key outside local test scope')
            if key=='r' and mods!=['ctrl']:raise ValueError('Only Ctrl+R reloads the fixed fixture')
            if key=='enter':raise ValueError('Fixture task does not authorize navigation or submission')

    def accept(self,tool,args,result):
        self.observed_tools.add(tool)
        if tool=='get_window_state':self.last_state=result
        super().accept(tool,args,result)
        for window in result.get('windows',[]):
            if (window.get('pid'),window.get('window_id')) in self.windows and window.get('bounds'):
                self.bounds[(window['pid'],window['window_id'])]=window['bounds']
        if tool=='get_window_state' and result.get('window_bounds'):
            self.bounds[(args['pid'],args['window_id'])]=result['window_bounds']

    def verified(self,state):
        events=fixture_events(state)
        for key,value in self.requirements.items():
            if key=='visual_read':
                if not self.visual_result or not visual_correct(self.visual_result):return False
                if not any(e.get('label')=='动作测试区' and e.get('in_web_content') for e in state.get('elements',[])):return False
            elif key=='file_equals':
                reads=[r for r in self.command_results.values() if r.get('operation')=='read_text' and r.get('state')=='succeeded']
                if not any(r.get('readback',{}).get('content')==value for r in reads):return False
            elif key=='command_cancelled':
                if not any(r.get('state')=='stopped' and r.get('tree_terminated') for r in self.command_results.values()):return False
            elif key=='pointer_verified':
                if 'move_cursor' not in self.confirmed_tools:return False
            elif key=='observations':
                if not set(value)<=self.observed_tools:return False
            elif key=='text_equals':
                fields=[e.get('value') for e in state.get('elements',[]) if e.get('role')=='Edit' and e.get('label')=='测试文本']
                if fields!=[value]:return False
            elif events.get(key,0)<value:return False
            if key=='drop' and not {'drag','desktop_drag'} & self.confirmed_tools:return False
            if key in {'double','right'} and {'double':'double_click','right':'right_click'}[key] not in self.confirmed_tools:return False
        command_only=set(self.requirements)<={'file_equals','command_cancelled','observations','pointer_verified'}
        return bool(self.requirements) and (command_only or state.get('window_title','').startswith('ACMA Browser Control Test - '))
