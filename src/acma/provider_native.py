"""OpenAI-chat transports with provider-specific reasoning and shared ACMA hooks."""
from typing import Any
import httpx
from langchain_openai import ChatOpenAI
from pydantic import Field
from openai import APIError
import time

from .provider_errors import ProviderRequestError, TRANSPORT_ERRORS


class ACMAChatOpenAI(ChatOpenAI):
    acma_options:dict=Field(default_factory=lambda:{'reasoning':'none','vision':False},exclude=True,repr=False)
    acma_budget_guard:Any=Field(default=None,exclude=True,repr=False)
    acma_usage_callback:Any=Field(default=None,exclude=True,repr=False)
    acma_prompt_callback:Any=Field(default=None,exclude=True,repr=False)

    def _generate(self,messages,stop=None,run_manager=None,**kwargs):
        if self.acma_budget_guard is not None:kwargs['timeout']=max(.1,min(float(kwargs.get('timeout',90)),self.acma_budget_guard()))
        started_at=time.monotonic()
        try:result=super()._generate(messages,stop=stop,run_manager=run_manager,**kwargs)
        except TRANSPORT_ERRORS as error:raise ProviderRequestError.from_error(error,started_at) from None
        usage=getattr(result.generations[0].message,'usage_metadata',None) if result.generations else None
        usage=usage or (result.llm_output or {}).get('token_usage')
        if self.acma_usage_callback is not None and usage:
            try:self.acma_usage_callback(usage)
            except Exception:pass
        return result

    def _get_request_payload(self,input_,*,stop=None,**kwargs):
        payload=super()._get_request_payload(input_,stop=stop,**kwargs)
        if not self.acma_options.get('vision') and any(isinstance(m.get('content'),list) and any(b.get('type')=='image_url' for b in m['content'] if isinstance(b,dict)) for m in payload.get('messages',[])):
            raise ValueError('当前模型配置未开启图片能力，请选择支持图片的模型配置')
        if self.acma_prompt_callback is not None:
            try:self.acma_prompt_callback(payload)
            except Exception:pass
        return payload


def effective_settings(model,settings):
    options=getattr(model,'acma_options',None)
    if options is None:return dict(settings) # Existing test/third-party adapters retain their contract.
    mode=options.get('reasoning','none');out=dict(settings);out['protocol']=mode
    if mode=='none':return {**out,'thinking':'provider_default','reasoning_effort':'unknown'}
    if mode in {'qwen','llamacpp'} and settings['thinking']=='enabled':out['reasoning_effort']='unknown'
    if mode=='openai' and out.get('reasoning_effort')=='max':out['reasoning_effort']='high'
    return out


def configure_model(model,settings,*,timeout=None,max_tokens=None,overrides=None):
    if not hasattr(model,'model_copy'):return model
    mode=getattr(model,'acma_options',{}).get('reasoning','deepseek')
    enabled=settings.get('thinking')=='enabled';effort=settings.get('reasoning_effort','high')
    extra={};updates={}
    if mode=='deepseek':extra={'thinking':{'type':'enabled' if enabled else 'disabled'},**({'reasoning_effort':effort} if enabled else {})}
    elif mode=='qwen':extra={'enable_thinking':enabled}
    elif mode=='llamacpp':extra={'chat_template_kwargs':{'enable_thinking':enabled}}
    elif mode=='openai':updates['reasoning_effort']=('high' if effort=='max' else effort) if enabled else 'none'
    if hasattr(model,'extra_body') or not hasattr(model,'acma_options'):updates['extra_body']=extra
    if timeout is not None:updates['request_timeout' if hasattr(model,'request_timeout') else 'timeout']=min(timeout,getattr(model,'acma_options',{}).get('timeout_seconds',timeout))
    if max_tokens is not None:updates['max_tokens']=min(max_tokens,getattr(model,'acma_options',{}).get('max_tokens',max_tokens))
    updates.update(overrides or {})
    return model.model_copy(update=updates)


def create_model(profile,session=None):
    from .model_providers import validate,resolve_key,local_url,request_headers
    from .deepseek_native import ACMADeepSeek
    profile=validate(profile)
    key=resolve_key(profile)
    headers=request_headers(profile,session=session)
    options={'reasoning':profile['reasoning'],'vision':profile['vision'],'profile_id':profile['id'],'preset':profile['preset'],'max_tokens':profile['max_tokens'],'timeout_seconds':profile['timeout_seconds']}
    common={'model':profile['model'],'api_key':key,'base_url':profile['base_url'],'max_retries':0,'timeout':profile['timeout_seconds'],
        'max_tokens':min(4096,profile['max_tokens']),'model_kwargs':{'parallel_tool_calls':False},'acma_options':options,
        'profile':{'max_input_tokens':profile['context_tokens'],'max_output_tokens':profile['max_tokens'],'tool_calling':True},
        **({'default_headers':headers} if headers else {})}
    # Do not follow redirects with provider credentials. Loopback inference never
    # inherits a system outbound proxy or a cloud provider's API key.
    common.update(http_client=httpx.Client(trust_env=not local_url(profile['base_url']),follow_redirects=False),
                  http_async_client=httpx.AsyncClient(trust_env=not local_url(profile['base_url']),follow_redirects=False))
    model=ACMADeepSeek(**common) if profile['reasoning']=='deepseek' else ACMAChatOpenAI(**common,use_responses_api=False)
    return configure_model(model,{'thinking':'disabled','reasoning_effort':'none'})
