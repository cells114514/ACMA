import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.task_report import facts, render, progress_from_model,summary_messages


class ReportTests(unittest.TestCase):
    def report(self, state='verified', **kwargs):
        result={'state':state,'verified':state=='verified','source':'fixed_hyperv_host_evidence'}
        return facts(result,[{'title':'创建检查点并重启','status':'completed'}],67,kwargs.get('expired',False),kwargs.get('pending',[]),[])

    def test_success_has_controller_stop_reason_and_host_attribution(self):
        report=self.report();text=render(report,progress_from_model(json.dumps({'progress_summary':'检查点已创建，重启后状态为Running。'})))
        self.assertIn('宿主 Hyper-V',text);self.assertIn('模型判断',text)
        self.assertIn('67.0秒',text);self.assertNotIn('是否继续300秒',text)
        self.assertFalse(report['stopped_by_budget'])

    def test_hallucinated_budget_message_is_rejected_and_fallback_is_truthful(self):
        for text in ('倒计时结束，请继续300秒','预算已耗尽','Budget expired','任务超时'):
            with self.assertRaises(ValueError):progress_from_model(json.dumps({'progress_summary':text}))
        self.assertIn('目标完成',render(self.report()))

    def test_late_timer_cannot_change_success_into_budget_stop(self):
        report=self.report(expired=True)
        self.assertEqual(report['stop_reason'],'completed')
        self.assertFalse(report['stopped_by_budget']);self.assertNotIn('是否继续',render(report))

    def test_real_budget_stop_and_pending_operation_are_explicit(self):
        report=self.report('budget_exhausted',expired=True,pending=[{'state':'running'}])
        text=render(report)
        self.assertTrue(report['stopped_by_budget']);self.assertIn('用户决定是否继续',text)
        self.assertIn('不能重发',text)

    def test_malformed_summary_and_extra_outcome_fields_rejected(self):
        for text in ('plain text','{}','{"progress_summary":"ok","state":"verified"}'):
            with self.assertRaises(ValueError):progress_from_model(text)

    def test_error_does_not_claim_budget_exhaustion(self):
        report=self.report('error');report['error']='连接不可用'
        text=render(report)
        self.assertIn('连接不可用',text);self.assertNotIn('是否继续',text)

    def test_summary_uses_pinned_soul_and_disabled_soul_is_not_leaked(self):
        snapshot={'soul':{'version':7,'enabled':True,'body':'PINNED_PERSONA 主人'}}
        messages=summary_messages(snapshot,['看桌面'],self.report(),[],{},[])
        self.assertIn('PINNED_PERSONA',messages[0].text)
        self.assertIn('版本 7',messages[0].text)
        self.assertEqual(messages[0].text.count('<acma_soul>'),1)
        self.assertIn('直接回答用户原问题',messages[0].text)
        snapshot['soul']['enabled']=False
        self.assertNotIn('PINNED_PERSONA',summary_messages(snapshot,[],self.report(),[],{},[])[0].text)

    def test_persona_expression_does_not_change_authoritative_footer(self):
        report=self.report();plain=render(report,'原始结果。');styled=render(report,'主人，检查点已经建好啦。')
        self.assertEqual(plain.split('\n\n',1)[1],styled.split('\n\n',1)[1])


if __name__=='__main__':unittest.main()
