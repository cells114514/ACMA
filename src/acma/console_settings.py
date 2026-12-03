"""Public appearance/API metadata; API secrets stay in Windows-user DPAPI."""
import ctypes
import os
from pathlib import Path
from urllib.parse import urlsplit

from .p2_deepseek_model import key_path,load_api_key,MODEL

DEFAULT_API={'base_url':'https://api.deepseek.com','model':MODEL}
DEFAULT_APPEARANCE={'dark':True,'accent':'#8bc9c0','map_ratio':0.6667,
    'route_width':2.3,'route_color':'auto','route_style':'solid',
    'route_background':'auto','route_pattern':'none','route_pattern_color':'auto',
    'route_pattern_size':24,'route_pattern_opacity':.18}

def task_budget(history):
    seconds=history.setting('task_budget_seconds',300)
    if type(seconds) is not int or not 1<=seconds<=86400:raise ValueError('任务时限须为1–86400之间的整数秒')
    return seconds


def task_budget_calls(history):
    """每轮模型调用次数上限（与墙钟分开）。

    None = 只受墙钟约束（默认，保持既有行为）；验收场景显式设成 8，
    让"总预算 8 次"由执行入口自己停止，而不是靠操作者计数。
    """
    calls=history.setting('task_budget_calls',None)
    if calls is None:
        return None
    if type(calls) is not int or not 1<=calls<=10000:
        raise ValueError('模型调用次数上限须为1–10000之间的整数或留空')
    return calls


def summary_model_enabled(history):
    """收尾摘要是否再调用一次模型（默认开启）。

    这次调用不计入本轮模型调用预算（它在图执行之后、用另一个模型对象），
    所以验收场景若要求"总模型请求恰好 8 次"，必须显式关掉它。
    """
    return bool(history.setting('summary_model_enabled', True))


def public_settings(history):
    try:configured=bool(load_api_key())
    except (ValueError,OSError):configured=False
    return {'api':{**DEFAULT_API,**history.setting('api',{}),'key_configured':configured,
                   'key_source':'environment' if os.environ.get('DEEPSEEK_API_KEY') else 'windows_dpapi'},
            'appearance':{**DEFAULT_APPEARANCE,**history.setting('appearance',{})},'task_budget_seconds':task_budget(history)}


def protect_key(value,path=None):
    if os.name!='nt':raise ValueError('API密钥保存需要Windows DPAPI')
    if not isinstance(value,str) or not (8 if path is None else 1)<=len(value)<=512 or not value.isascii() or any(c.isspace() for c in value):raise ValueError('API密钥长度或格式无效')
    if path is None and os.environ.get('DEEPSEEK_API_KEY'):raise ValueError('当前使用环境变量中的Key；请先在启动环境修改，避免保存后仍使用旧Key')
    class Blob(ctypes.Structure):
        _fields_=[('size',ctypes.c_uint32),('data',ctypes.c_void_p)]
    raw=value.encode('utf-16-le')
    buffer=ctypes.create_string_buffer(raw)
    source=Blob(len(raw),ctypes.cast(buffer,ctypes.c_void_p));target=Blob()
    crypt=ctypes.WinDLL('crypt32',use_last_error=True)
    crypt.CryptProtectData.argtypes=[ctypes.POINTER(Blob),ctypes.c_wchar_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_uint32,ctypes.POINTER(Blob)]
    crypt.CryptProtectData.restype=ctypes.c_bool
    if not crypt.CryptProtectData(ctypes.byref(source),None,None,None,None,1,ctypes.byref(target)):
        raise OSError('Windows未能保护API密钥；未保存')
    try:
        encoded=ctypes.string_at(target.data,target.size).hex()
        path=Path(path) if path is not None else key_path();path.parent.mkdir(parents=True,exist_ok=True)
        temporary=path.with_suffix('.new');temporary.write_text(encoded,encoding='utf-8')
        os.replace(temporary,path)
    finally:
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.LocalFree.argtypes=[ctypes.c_void_p];kernel.LocalFree(target.data)
        ctypes.memset(buffer,0,len(raw))


def update_preferences(history,body,active=False):
    if 'task_budget_seconds' in body:
        seconds=body['task_budget_seconds']
        if type(seconds) is not int or not 1<=seconds<=86400:raise ValueError('任务时限须为1–86400之间的整数秒')
        history.setting('task_budget_seconds',value=seconds)
    if 'api' in body:
        if active:raise ValueError('请在任务结束后修改API配置；不会中途切换服务商或密钥')
        value=body['api'];old={**DEFAULT_API,**history.setting('api',{})}
        base=str(value.get('base_url',old['base_url'])).rstrip('/')
        parts=urlsplit(base)
        if (not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or
                (parts.scheme!='https' and not(parts.scheme=='http' and parts.hostname in {'localhost','127.0.0.1','::1'}))):
            raise ValueError('API地址须为HTTPS，或本机HTTP地址；不能包含账号、查询参数或片段')
        model=value.get('model',old['model'])
        if not isinstance(model,str) or not 1<=len(model.strip())<=160:raise ValueError('请输入有效模型名称')
        key=value.get('key','')
        if parts.netloc!=urlsplit(old['base_url']).netloc and not key:
            raise ValueError('切换API平台时请填写该平台的Key，不会把原Key发送到新平台')
        if key:protect_key(key)
        history.setting('api',value={'base_url':base,'model':model.strip()})
    if 'appearance' in body:
        import re
        value={**DEFAULT_APPEARANCE,**history.setting('appearance',{}),**body['appearance']}
        def color(v,auto=False):return isinstance(v,str) and ((auto and v=='auto') or re.fullmatch(r'#[0-9a-fA-F]{6}',v))
        if type(value['dark']) is not bool or not color(value['accent']):raise ValueError('主题设置无效')
        ratio=value['map_ratio']
        if type(ratio) not in {int,float} or not .4<=ratio<=.82:raise ValueError('布局比例应在40%–82%之间')
        for key,low,high in [('route_width',.5,10),('route_pattern_size',8,80),('route_pattern_opacity',.02,.8)]:
            if type(value[key]) not in {int,float} or not low<=value[key]<=high:raise ValueError('路线样式数值超出范围：'+key)
        if any(not color(value[k],True) for k in ('route_color','route_background','route_pattern_color')):raise ValueError('路线颜色应为十六进制颜色或auto')
        if value['route_style'] not in {'solid','dashed','dotted'} or value['route_pattern'] not in {'none','dots','grid','diagonal'}:raise ValueError('路线样式或背景花纹无效')
        history.setting('appearance',value={k:value[k] for k in DEFAULT_APPEARANCE})
    return public_settings(history)
