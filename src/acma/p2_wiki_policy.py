"""Read-only article browsing after an authorized model-selected search."""
import time
from urllib.parse import urlsplit, unquote
from .p2_desktop_agent import BrowserSearchPolicy, check_shape, tool_definitions


class WikiBrowsePolicy(BrowserSearchPolicy):
    allowed_tools = {'list_apps','list_windows','get_window_state','get_screen_size',
                     'launch_app','bring_to_front','click','type_text','replace_field',
                     'press_key','scroll','finish','ask_human','find_elements','scroll_to_element'}

    def __init__(self, query, activation_seconds=300):
        super().__init__(query, activation_seconds)
        self.first_result_label = None
        self.article_clicked = False
        self.find_requested = False

    def describe(self):
        result = super().describe()
        result.update(scope='本轮专用Edge窗口：搜索后允许点击第一个宝可梦百科结果，在该文章只读滚动到获得方式。',
                      window_selection='必须从authorized_windows选择本轮测试窗口开始搜索。现有已打开的百科窗口仅可读检查，不可激活或用作本轮完成证据；不要因该旧窗口拒绝激活而停止，选择已授权测试窗口。',
                      input_scope='搜索前仅授权查询；搜索后可点击首个百科结果，在文章内滚动、使用Ctrl+F查找获得方式、Ctrl+Home/End或目录锚点定位；不填写网页表单。',
                      first_encyclopedia_result=self.first_result_label,
                      completion='文章URL为wiki.52poke.com的奇麒麟条目，已点击首个百科搜索结果，并且获得方式标题在窗口可见区域。')
        return result

    def validate(self, tool, args):
        if self.article_clicked and tool=='type_text' and self.find_requested:
            self._active(args)
            if args['text'] not in {'获得方式','獲得方式'}:raise ValueError('Only the requested article section can be entered into browser Find')
            fields=[e for e in self.elements.get((args['pid'],args['window_id']),{}).values()
                    if e.get('role')=='Edit' and not e.get('in_web_content') and any(s in e.get('label','') for s in ('查找','寻找','尋找','Find'))]
            if not fields:raise ValueError('Read the browser Find field before entering section text')
            return
        if not self.navigation_submitted or tool not in {'click','scroll','press_key'}:
            return super().validate(tool,args)
        check_shape(args,next(t['parameters'] for t in tool_definitions() if t['name']==tool))
        identity=(args['pid'],args['window_id'])
        self._active(args)
        if tool=='click':
            element=self.elements.get(identity,{}).get(args.get('element_token'),{})
            if self.article_clicked:
                href=urlsplit(element.get('value',''))
                if element.get('enabled') and (element.get('label')=='开关目录' or (element.get('role')=='Hyperlink' and href.hostname=='wiki.52poke.com' and self.query in unquote(href.path) and href.fragment)):
                    return
                raise ValueError('Article clicks must target its table of contents or same-article anchor')
            if not element.get('enabled') or element.get('role')!='Hyperlink' or element.get('label')!=self.first_result_label:
                raise ValueError('Only the first observed encyclopedia search result can be opened')
        elif tool=='press_key':
            if self.article_clicked and args['modifiers']==['ctrl'] and args['key'].lower() in {'f','home','end','a'}:return
            if self.find_requested and not args['modifiers'] and args['key'].lower() in {'enter','escape'}:return
            if args['modifiers'] or args['key'].lower() not in {'pagedown','pageup','down','up','home','end','escape'}:
                raise ValueError('After searching only read-only scrolling keys are authorized')

    def _active(self,args):
        identity=(args['pid'],args['window_id'])
        if identity not in self.windows or identity!=self.activated or time.monotonic()-self.activation_time>self.activation_seconds:
            raise ValueError('Explicit activation of this task window is required')

    def accept(self, tool, args, result):
        if tool=='press_key' and args['modifiers']==['ctrl'] and args['key'].lower()=='f':self.find_requested=True
        if tool=='press_key' and not args['modifiers'] and args['key'].lower()=='escape':self.find_requested=False
        if tool=='click' and self.navigation_submitted:
            self.article_clicked=True
        if tool=='get_window_state' and not self.article_clicked:
            links=[e.get('label','') for e in result.get('elements',[]) if e.get('role')=='Hyperlink'
                   and self.query in e.get('label','') and any(s in e.get('label','') for s in ('神奇宝贝百科','寶可夢百科','宝可梦百科'))]
            if links and self.first_result_label is None:self.first_result_label=links[0]
        super().accept(tool,args,result)

    def verified(self,state):
        if not self.article_clicked:return False
        urls=[e.get('value','') for e in state.get('elements',[]) if e.get('role') in {'Document','Edit'}]
        article=False
        for value in urls:
            if not isinstance(value,str):continue
            parsed=urlsplit(value if '://' in value else 'https://'+value)
            if parsed.hostname=='wiki.52poke.com' and self.query in unquote(parsed.path):article=True
        bounds=state.get('window_bounds',{})
        def visible(e):
            f=e.get('frame',{});x=f.get('x',0);y=f.get('y',0)
            return f.get('w',0)>0 and f.get('h',0)>0 and bounds.get('x',0)<=x<bounds.get('x',0)+bounds.get('width',0) and bounds.get('y',0)<=y<bounds.get('y',0)+bounds.get('height',0)
        return article and any(e.get('label','').strip() in {'获得方式','獲得方式'} and e.get('role')!='Hyperlink' and visible(e) for e in state.get('elements',[]))
