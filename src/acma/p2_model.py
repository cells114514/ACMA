"""Replaceable decision providers. No vendor SDK or credentials in task records."""
import json
import os
from urllib.parse import urlsplit
from urllib.request import Request


class ReplayModel:
    """Deterministic fixture, explicitly not a live model."""
    def __init__(self, decisions):
        self.decisions = iter(decisions)

    def decide(self, context):
        return {'decision':next(self.decisions),'usage':{'source':'offline_replay'}}


class JsonEndpointModel:
    """ACMA JSON decision endpoint contract; not a vendor's API protocol.

    POST context JSON; receive {decision: {...}, usage?: {...}}.
    An external model adapter translates this to the chosen provider's API.
    """
    def __init__(self, endpoint, timeout=20):
        url = urlsplit(endpoint)
        if url.username or url.password or url.query or url.fragment or not url.hostname:
            raise ValueError('Invalid decision endpoint')
        if url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in {'127.0.0.1','localhost','::1'}):
            raise ValueError('HTTPS required except loopback')
        if not 1 <= timeout <= 30:
            raise ValueError('Model timeout must be at most 30 seconds')
        self.endpoint, self.timeout = endpoint, timeout

    def decide(self, context):
        data=json.dumps(context,ensure_ascii=False).encode('utf-8')
        if len(data)>131072:
            raise ValueError('Model context exceeds 128 KiB')
        headers={'Content-Type':'application/json'}
        token=os.environ.get('ACMA_MODEL_TOKEN')
        if token: headers['Authorization']='Bearer '+token
        request=Request(self.endpoint,data=data,headers=headers,method='POST')
        # No retries and no redirects: avoid duplicate calls or credential forwarding.
        from urllib.request import HTTPRedirectHandler, build_opener
        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        with build_opener(NoRedirect()).open(request,timeout=self.timeout) as response:
            raw=response.read(65537)
        if len(raw)>65536:
            raise ValueError('Model response exceeds 64 KiB')
        reply=json.loads(raw.decode('utf-8'))
        if not isinstance(reply,dict) or not isinstance(reply.get('decision'),dict):
            raise ValueError('Expected structured decision response')
        return reply
