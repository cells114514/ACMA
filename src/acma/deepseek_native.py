"""Provider protocol compatibility; private reasoning is never a UI/log field."""
from langchain_deepseek import ChatDeepSeek
from langchain_core.messages import AIMessage
from pydantic import Field
from typing import Any
from openai import APIError
import time

from .provider_errors import ProviderRequestError, TRANSPORT_ERRORS


class ACMADeepSeek(ChatDeepSeek):
    acma_options: dict = Field(default_factory=lambda:{'reasoning':'deepseek','vision':True},exclude=True,repr=False)
    acma_budget_guard: Any = Field(default=None,exclude=True,repr=False)
    acma_usage_callback: Any = Field(default=None,exclude=True,repr=False)
    acma_prompt_callback: Any = Field(default=None,exclude=True,repr=False)

    def _generate(self,messages,stop=None,run_manager=None,**kwargs):
        # Covers SDK compaction calls as well as the main inference loop.
        if self.acma_budget_guard is not None:
            remaining=self.acma_budget_guard()
            kwargs['timeout']=max(.1,min(float(kwargs.get('timeout',90)),remaining))
        started_at=time.monotonic()
        try:result=super()._generate(messages,stop=stop,run_manager=run_manager,**kwargs)
        except TRANSPORT_ERRORS as error:raise ProviderRequestError.from_error(error,started_at) from None
        if self.acma_usage_callback is not None:
            usage=getattr(result.generations[0].message,'usage_metadata',None) if result.generations else None
            usage=usage or (result.llm_output or {}).get('token_usage')
            if usage:
                try:self.acma_usage_callback(usage)
                except Exception:pass # Audit failure cannot turn a returned inference into a retry.
        return result

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload=super()._get_request_payload(input_,stop=stop,**kwargs)
        original=self._convert_input(input_).to_messages()
        # langchain-deepseek 1.1.1 preserves inbound reasoning_content, but
        # its OpenAI superclass omits it on outbound tool continuations.
        # DeepSeek thinking mode requires the provider-issued field verbatim.
        for source,target in zip(original,payload.get('messages',[])):
            if isinstance(source,AIMessage) and target.get('role')=='assistant':
                value=source.additional_kwargs.get('reasoning_content')
                if value is not None:target['reasoning_content']=value
        if self.acma_prompt_callback is not None:
            try:self.acma_prompt_callback(payload)
            except Exception:pass # Diagnostics must never turn a send into a retry.
        return payload
