import unittest
import test_console as support
from acma.reasoning_report import report
from acma.console_service import Console,create_app
from fastapi.testclient import TestClient


def row(seq,phase,step=None,settings=None,**extra):
    return {'seq':seq,'time':'2026-11-08T01:00:00+00:00','phase':phase,'step_id':step,'turn':seq,'revision':1,'settings':settings,**extra}


class ReasoningReportTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge

    def test_scope_includes_task_plan_and_verify_but_only_selected_execution(self):
        rows=[row(1,'plan',settings={'thinking':'enabled','reasoning_effort':'high'}),
              row(2,'act','a',{'thinking':'disabled','reasoning_effort':'none'}),
              row(3,'act','b',{'thinking':'enabled','reasoning_effort':'low'}),
              row(4,'verify',settings={'thinking':'enabled','reasoning_effort':'high'})]
        result=report('t',rows,'a')['phases']
        self.assertEqual([len(p['requests']) for p in result],[1,1,1])
        self.assertEqual([p['scope'] for p in result],['task','step','task'])
        self.assertEqual(result[1]['actual'],[{'effort':'none','calls':1}])

    def test_inheritance_is_resolved_and_step_override_stays_distinct(self):
        policy={'execution':'low','verification':'high','reason':'简单操作与核验分别设置'}
        steps=[{'id':'a','thinking':'none'},{'id':'b','thinking':'inherit'}]
        rows=[row(1,'act','a',{'thinking':'disabled'},policy=policy,steps=steps),row(2,'act','b',{'thinking':'enabled','reasoning_effort':'low'},policy=policy,steps=steps)]
        for step,expected in [('a','none'),('b','low')]:
            stage=report('t',rows,step)['phases'][1]
            self.assertEqual(stage['planned'][0]['effort'],expected)
            self.assertIn('简单操作',stage['reasons'][0])

    def test_actual_changes_do_not_get_flattened_to_latest_value(self):
        rows=[row(1,'act','a',{'thinking':'disabled'}),row(2,'act','a',{'thinking':'enabled','reasoning_effort':'high'})]
        actual=report('t',rows,'a')['phases'][1]['actual']
        self.assertEqual(actual,[{'effort':'none','calls':1},{'effort':'high','calls':1}])

    def test_missing_historical_configuration_is_not_fabricated(self):
        stage=report('t',[row(1,'act','a')],'a')['phases'][1]
        self.assertEqual(stage['planned'][0]['effort'],'unknown')
        self.assertEqual(stage['actual'][0]['effort'],'unknown')

    def test_explicit_plan_and_actual_request_can_differ(self):
        stage=report('t',[row(1,'act','a',{'thinking':'enabled','reasoning_effort':'low'},trace={'planned_effort':'high','source':'模型计划','reason':'复杂推理'})],'a')['phases'][1]
        self.assertEqual(stage['planned'][0]['effort'],'high')
        self.assertEqual(stage['actual'][0]['effort'],'low')

    def test_pending_step_shows_known_plan_without_faking_request(self):
        rows=[row(1,'act','a',{'thinking':'disabled'},policy={'execution':'low','reason':'已有计划'},steps=[{'id':'b','thinking':'max'}])]
        stage=report('t',rows,'b')['phases'][1]
        self.assertEqual(stage['planned'][0]['effort'],'max')
        self.assertEqual(stage['actual'],[])

    def test_api_uses_recorded_projection_and_excludes_large_context(self):
        b=self.bridge()
        self.ledger.event(b.task_id,{'kind':'model_request','phase':'act','step_id':'a','turn':1,'settings':{'thinking':'disabled','reasoning_effort':'none'},'context':{'large':'private-context '*10000}})
        with TestClient(create_app(Console(self.ledger,b.control),start_worker=False)) as client:
            response=client.get('/api/tasks/'+b.task_id+'/reasoning?step_id=a')
            self.assertEqual(response.status_code,200)
            self.assertLess(len(response.content),4000)
            self.assertNotIn('private-context',response.text)
            self.assertEqual(client.get('/api/tasks/missing/reasoning').status_code,404)
