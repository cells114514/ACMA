"""Named provider profiles, isolated secrets and explicit active selection."""
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from . import __version__
from .p2_deepseek_model import MODEL,load_api_key,key_path

DEFAULT_ID='deepseek-default'
OPENCODE_GO_PRESET='opencode-go'
OPENCODE_GO_BASE_URL='https://opencode.ai/inference/go/openai/v1'
OPENCODE_GO_MODELS_URL='https://opencode.ai/inference/go/v1/models'
OPENCODE_GO_USER_AGENT='ACMA/'+__version__
OPENCODE_GO_SESSION_SCOPES=frozenset({'main','skills','memory','planner','grounding','test'})
# Capability metadata copied from the public Go catalogue on 2026-11-19.
# Reasoning stays opt-in ("none") because the Go gateway's translation of a
# model-specific thinking parameter is not verified without a paid request.
OPENCODE_GO_MODELS=[
 {'id':'deepseek-v4.1-flash','name':'DeepSeek V4.1 Flash','vision':True,'context_tokens':1000000},
 {'id':'deepseek-v4-pro','name':'DeepSeek V4 Pro','vision':False,'context_tokens':1000000},
 {'id':'glm-5.3','name':'GLM-5.3','vision':False,'context_tokens':1000000},
 {'id':'glm-5.3-flash','name':'GLM-5.3-Flash','vision':True,'context_tokens':1000000},
 {'id':'hy3','name':'Hy3','vision':False,'context_tokens':256000},
 {'id':'hy4','name':'Hy4','vision':True,'context_tokens':1048576},
 {'id':'hy4-preview','name':'Hy4 preview','vision':False,'context_tokens':1024000},
 {'id':'kimi-k2.7-code','name':'Kimi K2.7 Code','vision':True,'context_tokens':262144},
 {'id':'kimi-k3','name':'Kimi K3','vision':True,'context_tokens':1048576},
 {'id':'kimi-k3.1-pro','name':'Kimi K3.1 Pro','vision':True,'context_tokens':1048576},
 {'id':'mimo-v2.6-flash','name':'MiMo-V2.6-Flash','vision':True,'context_tokens':1048576},
 {'id':'mimo-v2.6-pro','name':'MiMo-V2.6-Pro','vision':True,'context_tokens':1048576},
 {'id':'minimax-m3.1-flash','name':'MiniMax M3.1 Flash','vision':True,'context_tokens':1000000},
 {'id':'longcat-2.0','name':'LongCat-2.0','vision':False,'context_tokens':1000000},
 {'id':'step-5-preview','name':'Step 5 Preview','vision':True,'context_tokens':1000000},
]
PRESETS=[
 {'id':'deepseek','name':'DeepSeek 官方','base_url':'https://api.deepseek.com','model':MODEL,'reasoning':'deepseek','vision':True,'local':False},
 {'id':OPENCODE_GO_PRESET,'name':'OpenCode Go','base_url':OPENCODE_GO_BASE_URL,'model':'deepseek-v4.1-flash','reasoning':'none','vision':True,'local':False,'models':OPENCODE_GO_MODELS},
 {'id':'openai-compatible','name':'自定义 OpenAI 兼容接口','base_url':'https://api.openai.com/v1','model':'','reasoning':'none','vision':False,'local':False},
 {'id':'dashscope','name':'阿里云百炼 / 通义千问','base_url':'https://dashscope.aliyuncs.com/compatible-mode/v1','model':'','reasoning':'qwen','vision':False,'local':False},
 {'id':'openrouter','name':'OpenRouter','base_url':'https://openrouter.ai/api/v1','model':'','reasoning':'none','vision':False,'local':False},
 {'id':'siliconflow','name':'硅基流动','base_url':'https://api.siliconflow.cn/v1','model':'','reasoning':'none','vision':False,'local':False},
 {'id':'ollama','name':'Ollama（本地）','base_url':'http://127.0.0.1:11434/v1','model':'','reasoning':'none','vision':False,'local':True},
 {'id':'lmstudio','name':'LM Studio（本地）','base_url':'http://127.0.0.1:1234/v1','model':'','reasoning':'none','vision':False,'local':True},
 {'id':'llamacpp','name':'llama.cpp（本地 Qwen / Llama 等）','base_url':'http://127.0.0.1:8080/v1','model':'','reasoning':'none','vision':False,'local':True},
 {'id':'vllm','name':'vLLM（本地）','base_url':'http://127.0.0.1:8000/v1','model':'','reasoning':'none','vision':False,'local':True},
]


def local_url(base):
    host=urlsplit(base).hostname
    try:return host=='localhost' or ipaddress.ip_address(host or '').is_loopback
    except ValueError:return False


def session_id(history,scope='main'):
    """Stable per-conversation Go session; never a fresh request identifier."""
    if scope not in OPENCODE_GO_SESSION_SCOPES:raise ValueError('未知的模型会话用途')
    conversation=history.conversation_id
    if not isinstance(conversation,str) or not conversation:raise ValueError('缺少对话标识，无法生成稳定模型会话')
    digest=hashlib.sha256(('acma|'+conversation+'|'+scope).encode()).hexdigest()[:32]
    return 'acma-ses-'+scope+'-'+digest


def request_headers(profile,session=None):
    """Only the Go profile gets ACMA headers; other providers stay untouched."""
    if profile.get('preset')!=OPENCODE_GO_PRESET:return {}
    # Do not impersonate OpenCode/Codex/DSH. This is ACMA's own identity and a
    # stable routing key derived from the ACMA conversation, not a request id.
    if not isinstance(session,str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}',session):
        raise ValueError('OpenCode Go 需要稳定的会话标识；当前调用缺少有效会话，未发送请求')
    return {'User-Agent':OPENCODE_GO_USER_AGENT,'x-opencode-session':session}


def validate(value):
    fields={'id','name','preset','base_url','model','auth','vision','reasoning','context_tokens','max_tokens','timeout_seconds'}
    if not isinstance(value,dict) or set(value)!=fields:raise ValueError('供应商配置字段不完整或包含未知字段')
    out=dict(value)
    if not isinstance(out['id'],str) or not re.fullmatch('[a-z0-9][a-z0-9-]{0,63}',out['id']):raise ValueError('配置ID无效')
    for field,limit in [('name',80),('model',160),('base_url',1024)]:
        if not isinstance(out[field],str) or not 1<=len(out[field].strip())<=limit or any(c in out[field] for c in '\r\n\0'):raise ValueError('请输入有效的配置名称、模型ID和API地址')
        out[field]=out[field].strip()
    out['base_url']=out['base_url'].rstrip('/')
    p=urlsplit(out['base_url'])
    try:p.port
    except ValueError:raise ValueError('API端口无效') from None
    if not p.hostname or p.username or p.password or p.query or p.fragment or (p.scheme!='https' and not (p.scheme=='http' and local_url(out['base_url']))):raise ValueError('API地址须为HTTPS或本机HTTP，不能含账户或查询参数')
    if p.path.endswith(('/chat/completions','/responses')):raise ValueError('请填写API根地址（通常以/v1结尾），不要填写单次请求路径')
    if any(not isinstance(out[field],str) for field in ('preset','auth','reasoning')):raise ValueError('协议或能力配置无效')
    if out['preset'] not in {x['id'] for x in PRESETS} or out['auth'] not in {'key','none'} or out['reasoning'] not in {'none','deepseek','openai','llamacpp','qwen'} or type(out['vision']) is not bool:raise ValueError('协议或能力配置无效')
    if out['auth']=='none' and not local_url(out['base_url']):raise ValueError('仅本机推理服务允许免密钥模式')
    for field,low,high in [('context_tokens',2048,2000000),('max_tokens',32,131072),('timeout_seconds',1,300)]:
        if type(out[field]) is not int or not low<=out[field]<=high:raise ValueError('模型上下文/输出/超时数值超出范围')
    if out['max_tokens']>=out['context_tokens']:raise ValueError('输出预算须小于上下文窗口')
    return out


def default_profile(history):
    legacy=history.setting('api',{})
    return validate({'id':DEFAULT_ID,'name':'DeepSeek 默认','preset':'deepseek','base_url':legacy.get('base_url','https://api.deepseek.com'),
        'model':legacy.get('model',MODEL),'auth':'key','vision':True,'reasoning':'deepseek','context_tokens':128000,'max_tokens':8192,'timeout_seconds':90})


def state(history):
    stored=history.setting('model_providers',None)
    if stored is None:return {'active':DEFAULT_ID,'profiles':[default_profile(history)]}
    profiles=[validate(p) for p in stored['profiles']]
    if stored['active'] not in {p['id'] for p in profiles}:raise ValueError('当前模型配置不存在')
    return {'active':stored['active'],'profiles':profiles}


def secret_path(profile):
    base=os.environ.get('LOCALAPPDATA')
    if not base:raise ValueError('缺少Windows本地用户数据目录')
    fingerprint=hashlib.sha256(profile['base_url'].encode()).hexdigest()[:20]
    return Path(base)/'ACMA/secrets/providers'/(profile['id']+'-'+fingerprint+'.dpapi')


def legacy_key_allowed(profile):
    return profile['id']==DEFAULT_ID and profile['preset']=='deepseek' and profile['base_url'] in {'https://api.deepseek.com','https://api.deepseek.com/v1'}


def key_status(profile):
    if profile['auth']=='none':return {'key_configured':False,'key_source':'not_required'}
    if secret_path(profile).is_file():return {'key_configured':True,'key_source':'windows_dpapi'}
    if legacy_key_allowed(profile):
        return {'key_configured':bool(os.environ.get('DEEPSEEK_API_KEY') or key_path().is_file()),'key_source':'environment' if os.environ.get('DEEPSEEK_API_KEY') else 'legacy_windows_dpapi'}
    return {'key_configured':False,'key_source':'windows_dpapi'}


def resolve_key(profile):
    if profile['auth']=='none':return 'acma-local'
    path=secret_path(profile)
    if path.is_file():return load_api_key(path=path)
    if legacy_key_allowed(profile):return load_api_key()
    raise ValueError('该供应商尚未配置独立API Key')


def public(history):
    current=state(history)
    return {'active':current['active'],'presets':PRESETS,'profiles':[{**p,**key_status(p)} for p in current['profiles']]}


def active_config(history):
    current=state(history)
    return next(p for p in current['profiles'] if p['id']==current['active'])


def update(history,body,active=False):
    if active:raise ValueError('请在当前任务结束后编辑或切换供应商，不在执行中途换模型')
    current=state(history);operation=body.get('action')
    if operation=='save' and set(body)<= {'action','profile','key'}:
        profile=validate(body.get('profile'));key=body.get('key','')
        if len(current['profiles'])>=100 and profile['id'] not in {p['id'] for p in current['profiles']}:raise ValueError('供应商配置过多，请先删除不用的配置')
        if key:
            if profile['auth']!='key':raise ValueError('免密钥本地配置不保存API Key')
            from .console_settings import protect_key
            protect_key(key,path=secret_path(profile))
        elif profile['auth']=='key' and not key_status(profile)['key_configured']:raise ValueError('请先为该地址配置独立Key；不会复用其他供应商密钥')
        current['profiles']=[p for p in current['profiles'] if p['id']!=profile['id']]+[profile]
    elif operation in {'activate','delete'} and set(body)=={'action','profile_id'}:
        identifier=body['profile_id'];profile=next((p for p in current['profiles'] if p['id']==identifier),None)
        if profile is None:raise ValueError('模型配置不存在')
        if operation=='activate':
            if profile['auth']=='key' and not key_status(profile)['key_configured']:raise ValueError('请先配置该供应商的Key')
            current['active']=identifier
        else:
            if identifier in {DEFAULT_ID,current['active']}:raise ValueError('不能删除DeepSeek默认配置或当前使用的配置')
            current['profiles']=[p for p in current['profiles'] if p['id']!=identifier]
    else:raise ValueError('未知供应商操作或请求字段')
    history.setting('model_providers',value=current)
    return public(history)


def selected(history,identifier):
    profile=next((p for p in state(history)['profiles'] if p['id']==identifier),None)
    if profile is None:raise ValueError('模型配置不存在')
    return profile


def test_connection(profile,session=None):
    from .provider_native import create_model,configure_model
    from langchain_core.messages import HumanMessage
    started=time.perf_counter();model=configure_model(create_model(profile,session=session),{'thinking':'disabled','reasoning_effort':'none'},timeout=min(30,profile['timeout_seconds']),max_tokens=64)
    try:
        reply=model.invoke([HumanMessage(content='Reply with ACMA_MODEL_OK only. This is a connection test. Do not use tools.')])
        if not reply.text.strip():raise ValueError('模型连接成功但没有返回文字')
        return {'ok':True,'profile_id':profile['id'],'model':profile['model'],'seconds':round(time.perf_counter()-started,3),'reply':reply.text[:240],
                'usage':getattr(reply,'usage_metadata',None),'tools_tested':False,'vision_tested':False}
    except Exception as error:
        status=getattr(error,'status_code',None)
        raise ValueError('模型连通测试失败'+('（HTTP '+str(status)+'）' if status else '（连接、超时或协议错误）')+'；未切换默认配置，未运行客户机任务') from None
    finally:
        client=getattr(model,'root_client',None)
        if client:
            try:client.close()
            except Exception:pass
