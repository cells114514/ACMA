"""Metadata-only diagnostics for the final provider prompt; never logs text."""
import hashlib
import json
import os


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


class PromptAudit:
    def __init__(self):self.previous=None

    def record(self,payload):
        messages=payload.get('messages',[])
        system=[]
        for message in messages:
            if message.get('role')!='system':continue
            content=message.get('content','')
            system.append(content if isinstance(content,str) else '\n'.join(b.get('text','') for b in content if isinstance(b,dict) and b.get('type')=='text'))
        text='\n'.join(system)
        # Private provider continuation fields are hashed in memory but never
        # exposed in this diagnostic event, nor are image bytes or secrets.
        logical=json.dumps({'tools':payload.get('tools',[]),'messages':messages},ensure_ascii=False,sort_keys=True,separators=(',',':'))
        common=len(os.path.commonprefix([self.previous,logical])) if self.previous is not None else None
        self.previous=logical
        return {'system_sha256':digest(text),'system_chars':len(text),
            'soul_offset':text.find('<acma_soul>'),'task_profile_offset':text.find('<acma_task_profile>'),
            'skills_offset':text.find('只读应用技能检索') if '只读应用技能检索' in text else text.find('只读应用技能目录'),
            'skill_discovery_mode':'retrieval' if '只读应用技能检索' in text else 'catalog' if '只读应用技能目录' in text else 'absent','soul_copies':text.count('<acma_soul>'),
            'tools_sha256':digest(json.dumps(payload.get('tools',[]),ensure_ascii=False,sort_keys=True)),
            'message_count':len(messages),'logical_prompt_chars':len(logical),'logical_common_prefix_chars':common,
            'diagnostic_only':'Character prefix estimate, not provider token counts or measured cache hits.'}
