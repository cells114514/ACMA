"""Offline final-payload diagnostics; no HTTP request is sent."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.prompt_audit import PromptAudit


class PromptAuditTests(unittest.TestCase):
    def test_skill_retrieval_marker_is_reported_without_catalog_text(self):
        row=PromptAudit().record({'messages':[{'role':'system','content':'<acma_soul>固定</acma_soul>只读应用技能检索：按需查找'}]})
        self.assertEqual(row['skill_discovery_mode'],'retrieval')
        self.assertGreater(row['skills_offset'],row['soul_offset'])

    def test_only_metadata_is_emitted_and_prefix_estimate_tracks_changes(self):
        audit=PromptAudit();system='<acma_soul>角色</acma_soul><acma_task_profile>任务</acma_task_profile>只读应用技能目录'
        first={'messages':[{'role':'system','content':system},{'role':'assistant','content':'VISIBLE','reasoning_content':'PRIVATE_REASONING_SENTINEL'}],'tools':[]}
        a=audit.record(first);self.assertIsNone(a['logical_common_prefix_chars'])
        second={**first,'messages':first['messages']+[{'role':'user','content':'NEW_REQUEST'}]}
        b=audit.record(second)
        self.assertGreater(b['logical_common_prefix_chars'],len(system))
        self.assertEqual(a['system_sha256'],b['system_sha256'])
        self.assertNotIn('PRIVATE_REASONING_SENTINEL',str(b));self.assertNotIn('VISIBLE',str(b))
        self.assertEqual(b['soul_copies'],1)
        self.assertLess(b['soul_offset'],b['task_profile_offset'])
        self.assertLess(b['task_profile_offset'],b['skills_offset'])

    def test_provider_callback_sees_final_prompt_but_cannot_break_sending(self):
        from acma.deepseek_native import ACMADeepSeek
        from langchain_core.messages import SystemMessage,HumanMessage
        events=[];audit=PromptAudit()
        model=ACMADeepSeek(model='deepseek-flash',api_key='not-a-real-key',acma_prompt_callback=lambda p:events.append(audit.record(p)))
        messages=[SystemMessage(content=[{'type':'text','text':'<acma_soul>PINNED</acma_soul>'}]),HumanMessage(content='offline only')]
        model._get_request_payload(messages)
        self.assertEqual(events[0]['soul_copies'],1)
        self.assertNotIn('not-a-real-key',str(events))
        def fail(payload):raise RuntimeError('audit unavailable')
        copied=model.model_copy(update={'acma_prompt_callback':fail})
        self.assertTrue(copied._get_request_payload(messages)['messages'])


if __name__=='__main__':unittest.main()
