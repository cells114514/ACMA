"""User-authorized Start-menu tile rearrangement, no app launches or text."""
import time
from .p2_desktop_agent import BrowserSearchPolicy,tool_definitions,check_shape


def tiles(state):
    def pick(names):
        matches=[e for e in state.get('elements',[]) if e.get('enabled') and e.get('label','').casefold() in names
                 and e.get('frame',{}).get('w',0)>=35 and e.get('frame',{}).get('h',0)>=35]
        return max(matches,key=lambda e:e['frame']['w']*e['frame']['h']) if matches else None
    return pick({'microsoft store'}),pick({'照片','photos','microsoft 照片'})


def layout(state):
    store,photo=tiles(state)
    if not store or not photo:return {'confirmed':False,'reason':'both_tile_bounds_not_observable'}
    s,p=store['frame'],photo['frame']
    same_row=abs(s['y']+s['h']/2-p['y']-p['h']/2)<=min(s['h'],p['h'])/3
    gap=s['x']-(p['x']+p['w'])
    return {'confirmed':same_row and -8<=gap<=max(24,min(s['w'],p['w'])/3),
            'store':s,'photos':p,'same_row':same_row,'horizontal_gap':gap,
            'reason':'same-row immediate right based on fresh tile geometry; occlusion unknown'}


class StartMenuPolicy(BrowserSearchPolicy):
    capabilities=True
    start_menu_task=True
    allowed_tools={'list_apps','list_windows','get_window_state','get_desktop_state','get_screen_size',
                   'find_elements','bring_to_front','press_key','drag','desktop_drag','finish','ask_human'}
    def __init__(self,activation_seconds=300):
        super().__init__('Microsoft Store → 照片右边',activation_seconds)
        self.shell_windows=set();self.menu_windows=set();self.bounds={};self.states={};self.drag_count=0
    def describe(self):
        return {'scope':'仅客户机开始菜单磁贴重排：Microsoft Store放到照片紧邻右侧，不启动或卸载应用。',
                'authorized_windows':[{'pid':p,'window_id':w,'kind':'start_menu' if (p,w) in self.menu_windows else 'explorer'} for p,w in self.windows],
                'input_scope':'Explorer的Ctrl+Escape是键盘动作，须先激活；开始菜单drag是仅鼠标动作，凭最新截图、磁贴几何和执行端命中验证，不要求先激活菜单。不可点击应用或输入文字。',
                'window_transition':'Ctrl+Escape打开的是独立StartMenuExperienceHost窗口，不是Explorer子元素。若已枚举到开始菜单，直接读取该窗口的新截图并使用鼠标工具；不要向Explorer重复发送打开按键。',
                'activation':self.activation_info(),'max_drag_attempts':2,'drag_attempts':self.drag_count,
                'completion':'Microsoft Store磁贴与照片处于同一行并紧邻其右侧；独立回读几何验证。',
                'coordinates':'frame为屏幕坐标，window_bounds为窗口屏幕矩形；screenshot_frame为截图相对坐标。drag需最新窗口截图capture与显式coordinate_space；激活会使旧截图失效。',
                'desktop_drag':'优先用desktop_drag：先get_window_state读取磁贴frame，再get_desktop_state取得新桌面capture；传frame对应的屏幕像素坐标和授权pid/window_id。此路径不请求激活窗口，操作后仍须核对磁贴位置；失败不可当成功。'}
    def check_window_input(self,args):
        identity=(args['pid'],args['window_id'])
        if identity not in self.menu_windows:
            raise ValueError('Observe the exact Start menu before dragging; pointer hit-test replaces keyboard focus')
    def validate(self,tool,args):
        definitions={t['name']:t for t in tool_definitions()}
        if tool not in self.allowed_tools:raise ValueError('Tool outside Start-menu rearrangement task')
        check_shape(args,definitions[tool]['parameters'])
        if tool in {'drag','desktop_drag'}:
            self.check_window_input(args)
            if self.drag_count>=2:raise ValueError('Drag budget exhausted; inspect result instead of repeating')
            state=self.states.get((args['pid'],args['window_id']),{})
            if layout(state)['confirmed']:raise ValueError('Tile is already at the requested position')
            store,photo=tiles(state)
            if not store or not photo:raise ValueError('Read both tile rectangles before dragging')
            b=state.get('window_bounds',{});width=state.get('screenshot_width',b.get('width',0));height=state.get('screenshot_height',b.get('height',0))
            factor_x=width/1000 if args['coordinate_space']=='normalized_1000' else 1
            factor_y=height/1000 if args['coordinate_space']=='normalized_1000' else 1
            sx=args['from_x']*factor_x+b.get('x',0);sy=args['from_y']*factor_y+b.get('y',0)
            dx=args['to_x']*factor_x+b.get('x',0);dy=args['to_y']*factor_y+b.get('y',0)
            if tool=='desktop_drag':
                if args['coordinate_space']=='normalized_1000':raise ValueError('Start desktop drag requires screen pixels')
                sx,sy,dx,dy=(args[k] for k in ('from_x','from_y','to_x','to_y'))
            s,p=store['frame'],photo['frame']
            if not (s['x']-8<=sx<=s['x']+s['w']+8 and s['y']-8<=sy<=s['y']+s['h']+8):raise ValueError('Drag must start inside observed Microsoft Store tile')
            if not (p['x']+p['w']-12<=dx<=p['x']+p['w']+max(200,s['w']) and p['y']-8<=dy<=p['y']+p['h']+8):raise ValueError('Drop must be beside the right edge of Photos')
            return
        if tool=='press_key':
            identity=(args['pid'],args['window_id'])
            if identity not in self.shell_windows or identity!=self.activated or time.monotonic()-self.activation_time>self.activation_seconds:raise ValueError('Activate observed Explorer window first')
            if args['key'].lower()!='escape' or args['modifiers']!=['ctrl']:raise ValueError('Only Ctrl+Escape to open Start is allowed')
            return
        if tool=='bring_to_front':
            identity=(args['pid'],args['window_id'])
            if identity not in self.windows:raise ValueError('Only Explorer or Start menu can be activated')
            if identity in self.menu_windows:raise ValueError('This menu task is mouse-only: use a fresh menu capture and drag with pointer hit validation; keyboard foreground activation is not required')
            if identity in self.shell_windows and self.menu_windows:raise ValueError('Start menu already enumerated; read its fresh capture and use the mouse-only route instead of refocusing Explorer')
        return super().validate(tool,args)
    def accept(self,tool,args,result):
        super().accept(tool,args,result)
        if tool=='list_windows':
            for w in result.get('windows',[]):
                identity=(w['pid'],w['window_id'])
                if w.get('app_name')=='explorer.exe':self.shell_windows.add(identity)
                if w.get('app_name')=='StartMenuExperienceHost.exe':self.menu_windows.add(identity)
                if identity in self.shell_windows|self.menu_windows:
                    self.windows[identity]=w.get('title','')
                    if w.get('bounds'):self.bounds[identity]=w['bounds']
        if tool=='get_window_state':
            self.states[(args['pid'],args['window_id'])]=result
            if result.get('window_bounds'):self.bounds[(args['pid'],args['window_id'])]=result['window_bounds']
        if tool in {'drag','desktop_drag'}:self.drag_count+=1
    def verified(self,state):
        return (state.get('pid'),state.get('window_id')) in self.menu_windows and layout(state)['confirmed']
    def drag_verification(self,state):
        return layout(state)
