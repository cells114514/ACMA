"""Official DeepSeek JSON decision adapter; no retries or desktop access."""
import ctypes
import json
import os
import re
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener


ENDPOINT = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-flash'


class DeepSeekHTTPError(RuntimeError):
    def __init__(self,status,raw):
        super().__init__('DeepSeek HTTP '+str(status)+'; no retry; response body omitted')
        self.diagnostic={'http_status':status,'action_dispatched':False,'automatic_retry':False}
        try:
            error=json.loads(raw).get('error',{})
            for key in ('type','code','param'):
                value=error.get(key)
                if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',value):self.diagnostic['api_error_'+key]=value
            message=str(error.get('message','')).casefold()
            if 'json' in message and any(s in message for s in ('response_format','messages','prompt')):self.diagnostic['failure_category']='json_output_requirement'
        except (ValueError,TypeError,AttributeError):pass


def safe_usage(value):
    if not isinstance(value,dict):return {}
    result={k:v for k,v in value.items() if k in {'prompt_tokens','completion_tokens','total_tokens','prompt_cache_hit_tokens','prompt_cache_miss_tokens'} and type(v) is int and v>=0}
    details=value.get('completion_tokens_details')
    if isinstance(details,dict) and type(details.get('reasoning_tokens')) is int and details['reasoning_tokens']>=0:
        result['completion_tokens_details']={'reasoning_tokens':details['reasoning_tokens']}
    return result


class DeepSeekResponseError(ValueError):
    """Terminal response failure; metadata only, no decision/body/hidden reasoning."""
    def __init__(self,code,message,diagnostic):
        eligible=code=='invalid_decision_json'
        super().__init__(message+('；本轮未派发动作，可请求模型修正格式' if eligible else '；本轮未派发动作，已暂停，不自动重试'))
        self.diagnostic={**diagnostic,'code':code,'action_dispatched':False,'automatic_retry':False,'correction_eligible':eligible}


def decode_decision(raw,schema,metadata):
    diagnostic={**metadata,'finish_reason':'unavailable','usage':{}}
    def fail(code,message):raise DeepSeekResponseError(code,message,diagnostic) from None
    if len(raw)>1048576:fail('response_too_large','模型响应超过1 MiB，已停止解析')
    try:data=json.loads(raw.decode('utf-8'))
    except (UnicodeError,json.JSONDecodeError):fail('invalid_response_json','接口响应不是有效UTF-8 JSON')
    if not isinstance(data,dict):fail('invalid_response_envelope','接口响应顶层不是对象')
    diagnostic['usage']=safe_usage(data.get('usage'))
    choices=data.get('choices')
    if not isinstance(choices,list) or not choices:fail('missing_choices','接口响应没有可用的choices候选回复')
    choice=choices[0]
    if not isinstance(choice,dict):fail('invalid_choice','接口首个候选回复不是对象')
    reason=choice.get('finish_reason')
    known={'stop','length','content_filter','tool_calls','function_call','insufficient_system_resource'}
    diagnostic['finish_reason']=reason if isinstance(reason,str) and reason in known else 'missing' if reason is None else 'other'
    message=choice.get('message')
    if not isinstance(message,dict):fail('invalid_message','接口回复缺少有效的message对象')
    content=message.get('content')
    diagnostic.update(content_type=type(content).__name__,content_chars=len(content) if isinstance(content,str) else None,
                      content_blank=isinstance(content,str) and not content.strip(),
                      tool_call_count=len(message['tool_calls']) if isinstance(message.get('tool_calls'),list) else None,
                      has_reasoning_content=isinstance(message.get('reasoning_content'),str) and bool(message['reasoning_content']))
    if reason=='length':fail('output_limit_reached','模型输出达到长度上限（finish_reason=length）')
    if reason=='content_filter':fail('content_filtered','接口返回内容过滤结束状态（finish_reason=content_filter）')
    if message.get('tool_calls') or message.get('function_call') or diagnostic['finish_reason'] in {'tool_calls','function_call'}:
        fail('unexpected_tool_calls','模型返回了原生工具调用，本会话要求JSON决策正文')
    if reason!='stop':fail('response_not_completed','接口回复未正常结束（finish_reason='+diagnostic['finish_reason']+'）')
    if content is None:fail('null_content','模型回复正文为null，没有可执行决策')
    if not isinstance(content,str):fail('invalid_content_type','模型回复正文不是字符串')
    if not content.strip():fail('empty_content','模型回复正文为空或仅包含空白')
    try:result=json.loads(content)
    except json.JSONDecodeError as error:
        diagnostic.update(json_error_line=error.lineno,json_error_column=error.colno)
        fail('invalid_decision_json','模型决策正文不是有效JSON')
    try:validate_json(result,schema)
    except ValueError as error:raise DeepSeekProtocolError(str(error),result,data.get('usage')) from None
    return result,diagnostic['usage']


class DeepSeekProtocolError(ValueError):
    def __init__(self, message, result, usage):
        super().__init__(message)
        def fields(value):
            return {str(k)[:64]: type(v).__name__ for k, v in list(value.items())[:16]} if isinstance(value, dict) else {'value_type': type(value).__name__}
        self.diagnostic = {'top_fields': fields(result)}
        if isinstance(result, dict) and 'decision' in result:
            self.diagnostic['decision_fields'] = fields(result['decision'])
            if isinstance(result['decision'],dict):
                self.diagnostic['argument_fields']=fields(result['decision'].get('arguments'))
                self.diagnostic['working_context_fields']=fields(result['decision'].get('working_context'))
        if isinstance(result,dict) and isinstance(result.get('decision'),dict):
            from .p2_desktop_agent import tool_definitions
            requested=result['decision'].get('tool')
            if isinstance(requested,str) and requested in {t['name'] for t in tool_definitions()}|{'prepare_task','describe_tool'}:self.diagnostic['requested_tool']=requested
        if isinstance(result,dict) and isinstance(result.get('decision'),dict) and result['decision'].get('tool')=='prepare_task':
            from .task_contract import TOOLS
            arguments=result['decision'].get('arguments')
            if isinstance(arguments,dict):
                issues=[]
                for field,allowed in (('tools',set(TOOLS)),):
                    values=arguments.get(field)
                    if isinstance(values,list):
                        for index,value in enumerate(values):
                            if not isinstance(value,str) or value not in allowed:
                                issue={'path':'$.decision.arguments.'+field+'['+str(index)+']','type':type(value).__name__}
                                issues.append(issue)
                if issues:self.diagnostic['contract_enum_issues']=issues
        self.diagnostic['validation_error']=message
        self.diagnostic['usage'] = safe_usage(usage)


def key_path():
    local = os.environ.get('LOCALAPPDATA')
    if not local:
        raise ValueError('LOCALAPPDATA is unavailable; set DEEPSEEK_API_KEY in this process')
    return Path(local) / 'ACMA' / 'secrets' / 'deepseek-api-key.dpapi'


def load_api_key(path=None):
    """Environment override, otherwise same-Windows-user DPAPI protected storage."""
    minimum=8 if path is None else 1
    key = os.environ.get('DEEPSEEK_API_KEY') if path is None else None
    if key is None:
        path = Path(path) if path is not None else key_path()
        if not path.is_file():
            raise ValueError('DeepSeek key not configured; run scripts/set_deepseek_key.ps1 on the host')
        if os.name != 'nt':
            raise ValueError('DPAPI key storage requires Windows')
        try:
            # ConvertFrom-SecureString without -Key stores a hex DPAPI blob.
            encrypted = bytes.fromhex(path.read_text(encoding='utf-8-sig').strip())
            class Blob(ctypes.Structure):
                _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]
            buffer = ctypes.create_string_buffer(encrypted)
            source = Blob(len(encrypted), ctypes.cast(buffer, ctypes.c_void_p))
            target = Blob()
            crypt = ctypes.WinDLL('crypt32', use_last_error=True)
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            crypt.CryptUnprotectData.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(Blob)]
            crypt.CryptUnprotectData.restype = ctypes.c_int
            kernel.LocalFree.argtypes = [ctypes.c_void_p]
            kernel.LocalFree.restype = ctypes.c_void_p
            if not crypt.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
                raise ValueError('DPAPI decrypt failed')
            try:
                key = ctypes.string_at(target.data, target.size).decode('utf-16-le')
            finally:
                ctypes.memset(target.data, 0, target.size)
                kernel.LocalFree(target.data)
        except Exception:
            raise ValueError('Cannot decrypt DeepSeek key for this Windows user; configure it again') from None
    key = key.strip()
    if not minimum <= len(key) <= 512 or any(c.isspace() for c in key) or not key.isascii():
        raise ValueError('DeepSeek key is empty or has invalid format')
    return key


def validate_json(value, schema, path='$'):
    """Validate our schema subset and report field paths without field values."""
    if 'anyOf' in schema:
        branches=schema['anyOf']
        if isinstance(value,dict):
            for discriminator in ('tool','kind'):
                if not isinstance(value.get(discriminator),str):continue
                matching=[b for b in branches if value[discriminator] in b.get('properties',{}).get(discriminator,{}).get('enum',[])]
                if len(matching)==1:
                    validate_json(value,matching[0],path)
                    return
        errors=[]
        for branch in branches:
            try:
                validate_json(value,branch,path)
                return
            except ValueError as error:errors.append(str(error))
        raise ValueError(path+': no allowed schema matched; '+ '; '.join(dict.fromkeys(errors))[:1200])
    kind=schema.get('type')
    import math
    valid={'object':isinstance(value,dict),'array':isinstance(value,list),'string':isinstance(value,str),'integer':type(value) is int,'number':type(value) in (int,float) and math.isfinite(value),'null':value is None,'boolean':type(value) is bool}
    if not valid.get(kind,False):raise ValueError(path+': expected '+str(kind))
    if 'enum' in schema and value not in schema['enum']:raise ValueError(path+': value outside allowed enum')
    if kind=='object':
        properties=schema.get('properties',{})
        missing=set(schema.get('required',[]))-set(value)
        extra=set(value)-set(properties) if schema.get('additionalProperties') is False else set()
        if missing or extra:
            raise ValueError(path+': '+('; '.join(part for part in [
                ('missing fields '+', '.join(sorted(missing))) if missing else '',
                ('unexpected fields '+', '.join(str(k)[:64] for k in sorted(extra))) if extra else ''] if part)))
        for key,item in value.items():
            if key in properties:validate_json(item,properties[key],path+'.'+key)
            elif isinstance(schema.get('additionalProperties'),dict):validate_json(item,schema['additionalProperties'],path+'.'+str(key))
    elif kind=='array':
        if len(value)>schema.get('maxItems',160):raise ValueError(path+': array exceeds maximum length')
        for i,item in enumerate(value):validate_json(item,schema['items'],path+'['+str(i)+']')
    elif kind=='string' and len(value)<schema.get('minLength',0):raise ValueError(path+': string shorter than minimum length')
    elif kind=='string':
        if len(value)>schema.get('maxLength',4096):raise ValueError(path+': string exceeds maximum length')
        if 'pattern' in schema and not re.fullmatch(schema['pattern'],value):raise ValueError(path+': string does not match required pattern')
    elif kind in {'integer','number'} and not schema.get('minimum',value)<=value<=schema.get('maximum',value):raise ValueError(path+': number outside bounds')


class DeepSeekChatModel:
    # No local tokenizer endpoint: use the existing byte bound, report actual API usage afterwards.
    input_token_limit = None

    def __init__(self, thinking='disabled', timeout=60, max_tokens=1024, vision=False, reasoning_effort='high'):
        if thinking not in {'disabled', 'enabled'} or not 1 <= timeout <= 120 or not 256 <= max_tokens <= 8192:
            raise ValueError('Invalid DeepSeek model settings')
        self.thinking, self.timeout, self.max_tokens = thinking, timeout, max_tokens
        self.configure_request_options(thinking,reasoning_effort if thinking=='enabled' else 'none')
        self.model = MODEL
        self._api_key = load_api_key()
        self.vision=vision

    def configure_request_options(self,thinking,reasoning_effort):
        if thinking not in {'enabled','disabled'} or reasoning_effort not in {'none','low','high','max'}:
            raise ValueError('Invalid DeepSeek thinking settings')
        if (thinking=='disabled') != (reasoning_effort=='none'):raise ValueError('Thinking toggle and strength disagree')
        self.thinking=thinking;self.reasoning_effort=reasoning_effort

    def complete_with_images(self,system,context,schema,images):
        if not self.vision:raise ValueError('Remote vision is not enabled for this run')
        return self.complete(system,context,schema,_images=images)

    def complete(self, system, context, schema, _images=None):
        from .p2_vision import messages
        thinking,effort=self.thinking,self.reasoning_effort
        from .response_protocol import prompt_schema
        from .prompt_layout import cache_ordered_context
        if 'json' not in system.casefold():system+='\nReturn a JSON object matching response_schema. Example JSON: {"decision":{}}. Do not output Markdown.'
        request_context=cache_ordered_context({**context,'response_schema':prompt_schema(schema)})
        from .image_history import ImageHistory
        if not hasattr(self,'_image_history'):self._image_history=ImageHistory()
        payload = {'model': self.model, 'messages': messages(system,request_context,_images,self._image_history),
            'thinking': {'type': thinking}, 'reasoning_effort':effort, 'max_tokens': self.max_tokens,
            'stream': False, 'response_format': {'type': 'json_object'}}
        prompt_bytes=json.dumps(payload['messages'],ensure_ascii=False).encode('utf-8')
        previous=getattr(self,'_previous_prompt_bytes',b'');shared=0
        for left,right in zip(prompt_bytes,previous):
            if left!=right:break
            shared+=1
        self._previous_prompt_bytes=prompt_bytes
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        if len(body) > (32*1024*1024 if _images else 65536):
            raise ValueError('DeepSeek request exceeds 64 KiB; no inference dispatched')
        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        request = Request(ENDPOINT, data=body, headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self._api_key}, method='POST')
        started = time.monotonic()
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=self.timeout) as response:
                raw = response.read(1048577)
        except HTTPError as error:
            try:body=error.read(8192)
            except Exception:body=b''
            raise DeepSeekHTTPError(error.code,body) from None
        except (URLError, TimeoutError, OSError):
            raise RuntimeError('DeepSeek transport failed or timed out; no retry, no desktop action dispatched by this call') from None
        result,usage=decode_decision(raw,schema,{'model':self.model,'thinking':thinking,'reasoning_effort':effort,
            'max_tokens':self.max_tokens,'http_elapsed_seconds':round(time.monotonic()-started,3)})
        # Deliberately do not log request headers, API keys, or reasoning_content.
        return {'decision': result['decision'], 'usage': {
            **usage, 'source': 'deepseek_official', 'common_prompt_prefix_bytes':shared, 'serialized_prompt_bytes':len(prompt_bytes), 'model': self.model,
            'image_count':sum(b.get('type')=='image_url' for m in payload['messages'] if isinstance(m['content'],list) for b in m['content']),'vision_enabled':self.vision,
            'thinking': thinking, 'reasoning_effort':effort, 'http_elapsed_seconds': time.monotonic() - started}}
