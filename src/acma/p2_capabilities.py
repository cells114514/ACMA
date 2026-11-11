"""Optional desktop capabilities; captures and jobs remain controller-owned."""
import copy
import json
from pathlib import Path
import struct
import time
import uuid

READ_EXTRA={'get_cursor_position','health_report'}
INPUT_EXTRA={'double_click','right_click','drag','desktop_drag','move_cursor','hotkey'}
COMMANDS={'run_command','command_status','command_cancel'}


def extend_tools(tools):
    def obj(fields,required=None):
        return {'type':'object','properties':fields,'required':[k for k in fields if k!='view_id'] if required is None else required,'additionalProperties':False}
    integer={'type':'integer','minimum':0}; text={'type':'string'}
    target={'pid':{'type':'integer','minimum':1},'window_id':{'type':'integer','minimum':1}}
    space={'type':'string','enum':['screenshot_pixels','normalized_1000','view_pixels']}
    pixel={'capture':text,'coordinate_space':space,'view_id':text,'x':integer,'y':integer}
    for tool in tools:
        if tool['name']=='press_key':
            fields={'key':text,'modifiers':{'type':'array','items':{'type':'string','enum':['ctrl','alt','shift','win']}},**target}
            tool['parameters']=obj(fields,['key','modifiers'])
            tool['description']='客户机桌面按键：无需绑定或激活窗口，Windows可将其作为系统全局快捷键处理。先观察再按键并核对结果；不用于批量文字输入。兼容旧pid/window_id参数但通用任务中忽略它们。'
        if tool['name']=='click':
            tool['parameters']={'anyOf':[obj({**target,'element_token':text}),obj({**target,**pixel})]}
        if tool['name']=='scroll':
            p=tool['parameters'];p['properties'].update(pixel,by={'type':'string','enum':['line','page']})
    additions=[
        ('scroll_to_element','将当前引用对应元素滚入所属可视容器。最多6次滚动/约15秒（原子调用间检查），每次独立回读；不点击、不输入，不保证元素内部某个词可见。',obj({**target,'element_token':text})),
        ('find_elements','只读检索元素：扩大采集后本地匹配，仅返回目标与少量上下文，不调用模型、不点击。search_complete=false表示未查完，不能认定不存在。',obj({**target,'query':text,'role':text,'match':{'type':'string','enum':['contains','exact']},'scope':{'type':'string','enum':['window','browser','web']},'fields':{'type':'array','items':{'type':'string','enum':['label','value','automation_id']}},'max_results':{'type':'integer','minimum':1,'maximum':20}},['pid','window_id','query'])),
        ('get_cursor_position','读取真实客户机鼠标位置。',obj({})),
        ('health_report','只读查询客户机Driver健康状态。',obj({})),
        ('double_click','双击已读元素，或以有效capture指定截图坐标。',{'anyOf':[obj({**target,'element_token':text}),obj({**target,**pixel})]}),
        ('right_click','右键已读元素，或有效截图坐标；读取结果后再决定。',{'anyOf':[obj({**target,'element_token':text}),obj({**target,**pixel})]}),
        ('drag','拖拽窗口截图中的目标。coordinate_space=screenshot_pixels为原图像素；normalized_1000为0..1000；模型缩放/局部视图用view_pixels及view_id。必须引用当前capture。',obj({**target,'capture':text,'coordinate_space':space,'view_id':text,'from_x':integer,'from_y':integer,'to_x':integer,'to_y':integer,'duration_ms':{'type':'integer','minimum':1,'maximum':2000}})),
        ('move_cursor','移动真实鼠标；使用桌面capture的屏幕坐标，点必须位于授权窗口内。',obj({**target,**pixel})),
        ('hotkey','客户机桌面组合键，例keys=["win","d"]；无需绑定或激活应用窗口，可能由系统全局处理。普通正文使用type_text/replace_field。兼容旧pid/window_id但通用任务中忽略它们。',obj({**target,'keys':{'type':'array','items':text}},['keys'])),
        ('run_command','执行专用目录配方。读写与列文件等待完成并回读；wait异步返回action_id供查询和取消。write_text写文件，read_text读文件；list_files不带file；prepare_directory仅创建本任务目录，不写文件正文。不可重复启动。',{'anyOf':[
            obj({'operation':{'type':'string','enum':['list_files','prepare_directory']}}),
            obj({'operation':{'type':'string','enum':['read_text']},'file':text}),
            obj({'operation':{'type':'string','enum':['write_text']},'file':text,'text':text}),
            obj({'operation':{'type':'string','enum':['wait']},'seconds':{'type':'integer','minimum':1,'maximum':15}})]}),
        ('command_status','查询本Agent启动的命令，不启动新命令。',obj({'action_id':text})),
        ('command_cancel','停止本Agent的指定命令；不恢复控制器或重发命令。',obj({'action_id':text})),
        ('visual_answer','报告截图中目标区域的填充颜色，选择颜色类别，不抄写标题；没有有效截图不可猜测。',obj({'value':{'type':'string','enum':['红色','橙色','黄色','绿色','蓝色','紫色','黑色','白色','灰色','棕色','不确定']}})),
    ]
    drag=next(item for item in additions if item[0]=='drag')
    additions.append(('desktop_drag','桌面坐标拖拽：先读取目标窗口几何，再取得get_desktop_state的最新capture。坐标相对整个客户机屏幕，pid/window_id仅绑定授权与命中检查，不激活窗口。操作后独立回读目标。',copy.deepcopy(drag[2])))
    from .batching import definitions
    from .desktop_inputs import definitions as desktop_definition
    return tools+[{'name':name,'description':description,'parameters':schema} for name,description,schema in additions]+[desktop_definition()]+definitions()


def validate_extra(policy,tool,args):
    if tool=='desktop_mouse' or tool in {'press_key','hotkey'} and getattr(policy,'global_keys',False):return True
    if tool in {'execute_batch','screenshot_view'}:return True
    if tool=='scroll_to_element':
        element=policy.elements.get((args['pid'],args['window_id']),{}).get(args['element_token'])
        if not element or not element.get('enabled'):raise ValueError('Fresh enabled target element required')
        policy.validate('scroll',{**{k:args[k] for k in ('pid','window_id')},'direction':'down','amount':1})
        return True
    if tool=='find_elements':
        if not args['query'].strip() or len(args['query'])>256:raise ValueError('Search query must be 1..256 nonblank characters')
        if 'fields' in args and not args['fields']:raise ValueError('Search fields cannot be empty')
        policy.validate('get_window_state',{k:args[k] for k in ('pid','window_id')})
        return True
    if tool=='visual_answer':
        if not getattr(policy,'capabilities',False):raise ValueError('Visual reporting is not authorized in this profile')
        return True
    if tool in READ_EXTRA:return True
    if tool in COMMANDS:
        if not getattr(policy,'capabilities',False):raise ValueError('Commands are not authorized by this task profile')
        return True
    if tool=='hotkey':
        keys=args['keys']
        if not 2<=len(keys)<=4 or any(k not in {'ctrl','alt','shift'} for k in keys[:-1]):raise ValueError('Invalid hotkey')
        policy.validate('press_key',{'pid':args['pid'],'window_id':args['window_id'],'key':keys[-1],'modifiers':keys[:-1]})
        return True
    if tool in {'double_click','right_click'} and not args.get('capture'):
        policy.validate('click',args);return True
    if tool in {'drag','desktop_drag','move_cursor'} or (tool in {'click','double_click','right_click','scroll'} and any(k in args for k in ('capture','x','y'))):
        if not getattr(policy,'capabilities',False):raise ValueError('Pixel input requires the fixture capability profile')
        policy.check_window_input(args)
        return True
    return False


def fixture_events(state):
    labels=[e.get('label','') for e in state.get('elements',[]) if e.get('role')=='Text' and e.get('label','').startswith('动作记录：')]
    try:return json.loads(labels[0].split('：',1)[1]) if len(labels)==1 else {}
    except (ValueError,IndexError):return {}


def visual_correct(value):
    value=value.strip().lower()
    return value in {'blue','light blue'} or ('蓝色' in value and not any(c in value for c in '白黑灰红绿黄紫橙棕'))


class CapabilityMixin:
    def pixel_arguments(self,args):
        result=dict(args)
        space=result.pop('coordinate_space',None)
        if space=='normalized_1000':
            record=self.capture_records[args['capture']]
            for key in ('x','from_x','to_x'):
                if key in result:result[key]=min(record['width']-1,round(result[key]*record['width']/1000))
            for key in ('y','from_y','to_y'):
                if key in result:result[key]=min(record['height']-1,round(result[key]*record['height']/1000))
        return result

    def available_tools(self):
        from .p2_desktop_agent import tool_definitions
        definitions=tool_definitions()
        allowed=getattr(self.policy,'allowed_tools',None)
        if allowed is not None:definitions=[t for t in definitions if t['name'] in allowed]
        else:definitions=[t for t in definitions if t['name'] not in (COMMANDS|{'drag','desktop_drag','move_cursor','visual_answer'})]
        if getattr(self.policy,'capabilities',False):
            for definition in definitions:
                if definition['name']=='get_focus_state':definition['description']='只读UIA或本地测试页焦点／选区证据，缺失时unknown；不会创建命令窗口。'
        return definitions

    def check_capability_target(self,tool,args):
        if hasattr(self.policy,'allowed_tools') and tool not in self.policy.allowed_tools:raise ValueError('Tool not authorized for this task')
        if tool=='desktop_mouse':
            record=self.capture_records.get(args.get('capture'))
            if not record or record['kind']!='desktop' or time.monotonic()-record['time']>30:raise ValueError('Fresh desktop screenshot required')
            from .desktop_inputs import validate_native
            native={k:v for k,v in self.pixel_arguments(args).items() if k not in {'capture','coordinate_space','view_id'}}
            validate_native(native)
            if not self.current_capture or self.current_capture['capture']!=args['capture']:raise ValueError('Desktop capture invalidated; observe again')
            if args.get('coordinate_space') not in {'screenshot_pixels','normalized_1000'}:raise ValueError('Explicit desktop screenshot coordinates required')
            pixels=self.pixel_arguments(args)
            pairs=[('from_x','from_y'),('to_x','to_y')] if args['action']=='drag' else [('x','y')]
            if any(not (0<=pixels[x]<record['width'] and 0<=pixels[y]<record['height']) for x,y in pairs):raise ValueError('Desktop point outside screenshot')
        if tool=='get_window_state' and args.get('since'):
            previous=self.observation or {}
            if (previous.get('pid'),previous.get('window_id'))!=(args['pid'],args['window_id']) or args['since'] not in {'latest',previous.get('snapshot_id')}:
                raise ValueError('Delta requires this Agent latest observation of the same window')
        if tool=='visual_answer':
            record=self.capture_records.get((self.current_capture or {}).get('capture'))
            if not record or time.monotonic()-record['time']>30:raise ValueError('Take a fresh screenshot before reporting its visual content')
            if self.model is not None and (not getattr(self.model,'vision',False) or self.model_seen_capture!=self.current_capture['capture']):raise ValueError('The current screenshot has not been sent to a vision-enabled model')
        if tool in {'command_status','command_cancel'}:
            if args['action_id'] not in self.command_jobs:raise ValueError('Command does not belong to this Agent')
        if tool=='run_command':
            operation=args['operation']
            if operation in {'write_text','wait'} and any(j.get('signature')==json.dumps(args,sort_keys=True) for j in self.command_jobs.values()):raise ValueError('This command was already submitted; query its action_id instead of starting it again')
            allowed={'operation'}|({'file','text'} if operation=='write_text' else {'file'} if operation=='read_text' else {'seconds'} if operation=='wait' else set())
            if set(args)-allowed:raise ValueError('Unexpected command recipe parameters')
            if operation in {'read_text','write_text'} and args.get('file') not in getattr(self.policy,'command_files',[]):raise ValueError('File outside authorized command workspace')
            if operation=='write_text' and not (self.policy.text_allowed(args.get('text')) if hasattr(self.policy,'text_allowed') else args.get('text')==getattr(self.policy,'query',None)):raise ValueError('Command text differs from authorized task text')
            if operation=='wait' and 'seconds' not in args:raise ValueError('Wait requires bounded seconds')
        if tool in {'click','double_click','right_click'}:
            token=bool(args.get('element_token'));pixel=bool(args.get('capture'))
            if token==pixel or (token and any(k in args for k in ('x','y'))):raise ValueError('Use one observed element or one screenshot target')
        if tool in {'drag','desktop_drag','move_cursor'} or (tool in {'click','double_click','right_click','scroll'} and any(k in args for k in ('capture','x','y'))):
            record=self.capture_records.get(args.get('capture'))
            if not record or time.monotonic()-record['time']>30:raise ValueError('Unknown or expired capture; request a new screenshot')
            if not self.current_capture or self.current_capture['capture']!=args['capture']:raise ValueError('Capture invalidated by a desktop action')
            if args.get('coordinate_space') not in {'screenshot_pixels','normalized_1000'}:raise ValueError('Declare coordinate_space explicitly; no coordinate guessing')
            pixels=self.pixel_arguments(args)
            if tool in {'move_cursor','desktop_drag'}:
                if record['kind']!='desktop':raise ValueError('Cursor movement requires a desktop capture')
                bounds=getattr(self.policy,'bounds',{}).get((args['pid'],args['window_id']))
                if not bounds or record['bounds'].get((args['pid'],args['window_id']))!=bounds:raise ValueError('Window geometry not captured')
                points=[(pixels['from_x'],pixels['from_y']),(pixels['to_x'],pixels['to_y'])] if tool=='desktop_drag' else [(pixels['x'],pixels['y'])]
                if any(not (bounds['x']<=x<bounds['x']+bounds['width'] and bounds['y']<=y<bounds['y']+bounds['height']) for x,y in points):raise ValueError('Pointer point outside authorized window')
            elif record['kind']!='window' or record['target']!=(args['pid'],args['window_id']):raise ValueError('Capture belongs to a different window')
            pairs=[('from_x','from_y'),('to_x','to_y')] if tool in {'drag','desktop_drag'} else [('x','y')]
            for x,y in pairs:
                if x not in args or y not in args:raise ValueError('Point outside screenshot')
                if args['coordinate_space']=='normalized_1000' and not (0<=args[x]<=1000 and 0<=args[y]<=1000):raise ValueError('Normalized point outside 0..1000')
                if not (0<=pixels[x]<record['width'] and 0<=pixels[y]<record['height']):raise ValueError('Point outside screenshot')

    def record_capture(self,action_id,tool,args,result):
        if not result.get('image_path'):return
        from .control import ROOT
        path=Path(result['image_path']).resolve()
        if not path.is_relative_to((ROOT/'runtime/p1-control').resolve()) or not path.is_file():raise ValueError('Screenshot outside controller-owned storage')
        with path.open('rb') as stream:header=stream.read(24)
        if header[:8]!=b'\x89PNG\r\n\x1a\n':raise ValueError('Expected controller PNG screenshot')
        width,height=struct.unpack('>II',header[16:24])
        record={'image_path':str(path),'width':width,'height':height,'kind':'desktop' if tool=='get_desktop_state' else 'window',
                'target':(args.get('pid'),args.get('window_id')),'time':time.monotonic(),
                'bounds':copy.deepcopy(getattr(self.policy,'bounds',{}))}
        self.capture_records[action_id]=record
        self.current_capture={'capture':action_id,'kind':record['kind'],'width':width,'height':height,
                              'coordinate_space':'original screenshot pixels','valid_for_seconds':30,
                              'pid':args.get('pid'),'window_id':args.get('window_id')}
        result['capture']=action_id

    def perform_capability(self,tool,args,deadline):
        if tool=='desktop_mouse' or tool in {'press_key','hotkey'} and getattr(self.policy,'global_keys',False):
            from .desktop_inputs import key_arguments,validate_native
            from .control import VM_ID
            native=self.pixel_arguments(args) if tool=='desktop_mouse' else key_arguments(tool,args)
            capture=native.pop('capture',None)
            native.pop('coordinate_space',None);native.pop('view_id',None)
            validate_native(native)
            spec={'vm_id':VM_ID,'kind':'desktop','tool':'desktop_input','arguments':native}
            if capture:spec['capture']=capture
            self.invalidate_references()
            identifier=self.dispatcher.submit(spec,self.session)
            self.emit({'kind':'submitted','tool':tool,'action_id':identifier,'input':{'mouse':tool=='desktop_mouse','keyboard':tool!='desktop_mouse'}})
            row=self.dispatcher.wait(identifier,deadline);value=row.get('result') or {}
            if row['state'] not in {'succeeded','unverified'}:
                from .p2_feedback import ActionResultError
                raise ActionResultError(identifier,row['state'],value,tool,args)
            result={'action_id':identifier,**value,'verification':{'status':'unknown','reason':'desktop input dispatched; readback is evidence, not automatic goal confirmation'}}
            post={}
            try:
                state=self._call_once('get_desktop_state',{},deadline)
                post['desktop']={k:v for k,v in state.items() if k not in {'image_path'}}
                if state.get('image_path'):result.update(image_path=state['image_path'],capture=state.get('capture'))
                listed=self._call_once('list_windows',{'app':''},deadline)
                post['windows']=listed.get('windows',[])
            except Exception as error:post['readback_error']=str(error)
            result['post_readback']=post
            result['hint']='桌面输入未激活任何应用窗口；根据回读判断目标是否完成，不能因投递成功盲目重复。普通文字输入仍需绑定并激活具体窗口。'
            return result
        if tool=='screenshot_view':
            from .visuals import prepare
            record=self.capture_records.get(args['capture'])
            if not record:raise ValueError('Read a registered screenshot first')
            from .control import ROOT
            view=prepare(record['image_path'],ROOT/'runtime/p1-control/views',args['capture'],
                         **{k:args[k] for k in ('region','max_width','max_height') if k in args})
            return {'capture':args['capture'],'view_id':view['view_id'],'image_path':view['image_path'],
                    'model_view':view,'verification':{'status':'confirmed','reason':'read-only derived view; original capture guards unchanged'}}
        if tool=='execute_batch':
            from .batching import execute
            def guard():
                if time.time()>=deadline or self.dispatcher.mode()!='running':raise ValueError('Batch deadline reached or controller no longer running')
                if hasattr(self,'batch_guard'):self.batch_guard()
            outer=self.current_operation
            def dispatch(name,arguments):
                try:result=self.call(name,arguments,deadline)
                except Exception as error:
                    if hasattr(error,'feedback'):result=error.feedback
                    else:result={'error':str(error),'state':'refused' if isinstance(error,ValueError) else 'unknown','retry_action':False}
                finally:self.current_operation=outer
                if hasattr(self,'batch_feedback'):result=self.batch_feedback(name,arguments,result)
                return result
            result=execute(args['actions'],dispatch,guard,seconds=max(0,min(30,deadline-time.time())))
            images=[s['result'] for s in result['steps'] if isinstance(s.get('result'),dict) and s['result'].get('image_path')]
            if images:result.update({k:images[-1][k] for k in ('image_path','capture','model_view') if k in images[-1]})
            result['verification']={'status':'confirmed' if result['status']=='completed' else 'unknown','reason':'ordered child results; never replay completed steps'}
            return result
        if tool=='press_key' and getattr(self.policy,'start_menu_task',False):
            raw=self._call_once(tool,args,deadline)
            listed=self._call_once('list_windows',{'app':''},deadline)
            menus=[w for w in listed.get('windows',[]) if w.get('app_name')=='StartMenuExperienceHost.exe']
            return {'execution':{k:raw[k] for k in ('effect','route','delivery') if k in raw},
                    'post_readback':{'windows':menus,'window_transition':'Start is a separate process/window'},
                    'verification':{'status':'confirmed' if menus else 'unknown','reason':'independent enumeration after Start-opening key'}}
        if tool=='scroll_to_element':
            from .p2_element_scroll import scroll_to_element
            return scroll_to_element(self,args,deadline)
        if tool=='find_elements':
            from .p2_element_search import search_snapshot
            target={k:args[k] for k in ('pid','window_id')}
            state=self._call_once('get_window_state',target,deadline,search_collection=True)
            result=search_snapshot(state,args)
            selected=[{k:v for k,v in e.items() if k not in ('context','matched_fields','viewport_intersection')} for e in result['matches']]
            observation={k:state[k] for k in ('app_name','window_title','window_bounds','snapshot_id','pid','window_id') if k in state}
            observation.update(elements=selected,element_count=len(selected),search_filtered=True,
                               search_complete=result['search_complete'],truncated=result['output_truncated'],
                               elements_complete=False,matched_count=result['matched_count'])
            self.remember_read('get_window_state',target,observation)
            self.policy.elements[(args['pid'],args['window_id'])]={e['element_token']:e for e in selected if e.get('element_token')}
            self.window_cache=None  # Search subsets cannot satisfy ordinary window reads.
            self.emit({'kind':'element_search','arguments':args,'result':result})
            return result
        if tool in COMMANDS:
            started=time.monotonic();result=self.command_tool(tool,args,deadline)
            self.emit({'kind':'action_feedback','tool':tool,'arguments':args,'seconds':time.monotonic()-started,
                       'state':result.get('state'),'action_id':result.get('action_id')})
            return result
        if tool=='visual_answer':
            self.policy.visual_result=args['value']
            if visual_correct(args['value']):self.policy.confirmed_tools.add(tool)
            return {'verification':{'status':'confirmed' if visual_correct(args['value']) else 'mismatch','reason':'local visual-test oracle; expected answer not sent to model'}}
        if tool=='get_focus_state' and getattr(self.policy,'capabilities',False):
            state=self._call_once('get_window_state',{k:args[k] for k in ('pid','window_id')},deadline)
            self.remember_read('get_window_state',args,state)
            from .p2_context import focus_unknown
            result=focus_unknown('UIA snapshot does not independently expose this property')
            focused=[e for e in state.get('elements',[]) if e.get('has_keyboard_focus') is True or e.get('is_focused') is True]
            if len(focused)==1:result['control_focus']={'status':'known','label_status':'known','label':focused[0].get('label'),'source':'UIA focus flag'}
            events=fixture_events(state)
            if all(type(events.get(k)) is int for k in ('caret','selection')):
                result['selection']={'status':'known','length':events['selection'],'start':events['caret']-events['selection'],'end':events['caret'],'source':'local fixture telemetry via UIA Text'}
                result['caret']={'status':'known','position':events['caret']}
            if events.get('focus')=='message':
                result['control_focus']={'status':'known','label_status':'known','label':'测试文本','source':'local fixture DOM focus telemetry via UIA Text'}
                if all(type(events.get(k)) is int for k in ('caret','selection')):
                    result['selection']={'status':'known','length':events['selection'],'start':events['caret']-events['selection'],'end':events['caret']}
                    result['caret']={'status':'known','position':events['caret']}
                focused=[True]
            observed=bool(focused) or result['selection'].get('status')=='known'
            result.update(available=observed,observed=observed,source='read-only canonical UIA; no console probe')
            self.focus={**result,'fresh':bool(focused)};return result
        pixel=bool(args.get('capture'))
        if tool not in INPUT_EXTRA and not (tool in {'click','scroll'} and pixel):return NotImplemented
        before=fixture_events(self.observation or {})
        raw=self._call_once(tool,args,deadline)
        target={k:args[k] for k in ('pid','window_id')}
        post={};verification={'status':'unknown','reason':'delivery is not independent effect confirmation'}
        try:
            if tool=='move_cursor':
                cursor=self._call_once('get_cursor_position',{},deadline);post['cursor']=cursor
                pixels=self.pixel_arguments(args)
                verification={'status':'confirmed' if cursor.get('x')==pixels['x'] and cursor.get('y')==pixels['y'] else 'mismatch','reason':'independent real cursor readback'}
            else:
                state=self._call_once('get_window_state',target,deadline);self.remember_read('get_window_state',target,state)
                after=fixture_events(state);post.update(events=after,snapshot_id=state.get('snapshot_id'))
                if tool in {'drag','desktop_drag'} and hasattr(self.policy,'drag_verification'):
                    tile_layout=self.policy.drag_verification(state)
                    post['tile_layout']=tile_layout
                    verification={'status':'confirmed' if tile_layout['confirmed'] else 'mismatch' if 'store' in tile_layout and 'photos' in tile_layout else 'unknown','reason':'independent tile geometry readback','tile_layout':tile_layout}
                counter={'double_click':'double','right_click':'right','drag':'drop','desktop_drag':'drop','click':'click','scroll':'scroll'}.get(tool)
                if counter and counter in before and counter in after:
                    changed=after[counter]>before[counter] if tool!='scroll' or args.get('direction')=='down' else after[counter]<before[counter]
                    verification={'status':'confirmed' if changed else 'mismatch','reason':'independent fixture event counter','counter':counter,'before':before[counter],'after':after[counter]}
                elif tool=='hotkey':
                    from .p2_feedback import verify_action
                    verification=verify_action('press_key',{**target,'key':args['keys'][-1],'modifiers':args['keys'][:-1]},self.policy,state)
        except Exception as error:
            post['readback_error']=str(error)
            if hasattr(error,'feedback'):post['action_failure']=error.feedback
        if verification['status']=='confirmed' and hasattr(self.policy,'confirmed_tools'):self.policy.confirmed_tools.add(tool)
        execution={k:raw[k] for k in ('effect','delivery','route') if k in raw}
        if args.get('capture'):execution['coordinate_mapping']={'input_space':args.get('coordinate_space'),'pixels':{k:v for k,v in self.pixel_arguments(args).items() if k in ('x','y','from_x','from_y','to_x','to_y')}}
        return {'execution':execution,'post_readback':post,'verification':verification}

    def command_tool(self,tool,args,deadline=None):
        from .control import VM_ID,WORKSPACE
        if tool=='run_command':
            from .p2 import file_script
            from .p2 import agent_namespace,agent_workspace
            operation=args['operation'];namespace=agent_namespace(self.session)
            if operation in {'read_text','write_text'}:
                script=file_script(namespace,args['file'],args.get('text') if operation=='write_text' else None)
            elif operation=='wait':script='Start-Sleep -Seconds '+str(args['seconds'])+'; Write-Output ACMA_WAIT_DONE'
            else:
                root=agent_workspace(self.session)
                script="$p='"+root+"'; $probe=$p; while($probe){if(Test-Path -LiteralPath $probe){if((Get-Item -LiteralPath $probe -Force).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Reparse point refused'}};$probe=Split-Path -Parent $probe}; if(Test-Path -LiteralPath $p){ConvertTo-Json -InputObject @(Get-ChildItem -LiteralPath $p -File | Select-Object Name,Length) -Compress}else{'[]'}"
            if operation=='prepare_directory':
                root=agent_workspace(self.session)
                script="$p='"+root+"'; $probe=$p; while($probe){if(Test-Path -LiteralPath $probe){if((Get-Item -LiteralPath $probe -Force).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Reparse point refused'}};$probe=Split-Path -Parent $probe}; [IO.Directory]::CreateDirectory($p)|Out-Null; @{path=$p;exists=(Test-Path -LiteralPath $p -PathType Container)}|ConvertTo-Json -Compress"
            action_id=self.dispatcher.submit({'vm_id':VM_ID,'kind':'command','script':script,'timeout_ms':20000,'output_limit':8192},self.session)
            self.command_jobs[action_id]={'operation':operation,'file':args.get('file'),'signature':json.dumps(args,sort_keys=True)}
            self.emit({'kind':'submitted','tool':tool,'action_id':action_id,'time':time.time()})
            if operation!='wait':
                started=time.monotonic()
                row=self.dispatcher.wait(action_id,deadline or time.time()+45)
                self.emit({'kind':'tool_result','tool':tool,'action_id':action_id,'state':row['state'],'seconds':time.monotonic()-started,'result':row.get('result') or {}})
                return self.command_tool('command_status',{'action_id':action_id})
            return {'action_id':action_id,'state':'queued','verification':{'status':'unknown','reason':'command queued; query this action_id, do not launch again'}}
        action_id=args['action_id']
        if tool=='command_cancel':return self.dispatcher.store.cancel_command(action_id,self.session)
        row=self.dispatcher.store.get(action_id)
        result=row.get('result') or {}
        response={'action_id':action_id,'state':row['state'],'exit_code':result.get('exit_code'),
                  'stdout':result.get('stdout','')[:8192],'stderr':result.get('stderr','')[:1024],
                  'stdout_truncated':bool(result.get('stdout_truncated') or result.get('output_truncated')),'tree_terminated':result.get('tree_terminated',False)}
        if row['state']=='succeeded' and result.get('exit_code')==0 and not response['stdout_truncated']:
            try:response['readback']=json.loads(response['stdout'])
            except ValueError:pass
        if hasattr(self.policy,'command_results'):self.policy.command_results[action_id]={**self.command_jobs[action_id],**response}
        return response
