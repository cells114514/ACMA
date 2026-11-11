import asyncio
import copy
import json
import unittest
from unittest.mock import patch
import test_console as support
from test_p3 import plan,step
from test_model_session import FakeDispatcher
from acma.console_service import Console,create_app


class AdaptiveWorkflowTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    def bridge(self):
        b=support.LedgerTests.bridge(self)
        b.engine.dispatcher=FakeDispatcher(b.control)
        return b

    def test_plan_selects_execution_and_step_override_and_verification(self):
        b=self.bridge();p=plan();p['reasoning']={'execution':'low','verification':'high','reason':'按步骤选择，推理步骤需要高强度'}
        p['steps'][0]['thinking']='max'
        self.assertEqual(b.model_settings()['reasoning_effort'],'high')
        self.assertTrue(b.call('p','create_plan',p)['accepted'])
        self.assertEqual(b.model_settings()['reasoning_effort'],'max')
        b.engine.completion_review={'status':'awaiting_model'}
        self.assertEqual(b.model_settings()['reasoning_effort'],'high')

    def test_time_sensitive_step_disables_thinking(self):
        b=self.bridge();p=plan();p['steps'][0]['thinking']='none'
        p['reasoning']={'execution':'high','verification':'low','reason':'操作有时效，当前步骤关闭思考'}
        b.call('p','create_plan',p)
        self.assertEqual(b.model_settings(),{'thinking':'disabled','reasoning_effort':'none'})
        b.engine.completion_review={'status':'awaiting_model'}
        self.assertEqual(b.model_settings()['reasoning_effort'],'low')

    def test_replanning_reassesses_and_manual_override_preserves_old_rule(self):
        b=self.bridge();p=plan();b.call('p','create_plan',p)
        b.call('read','list_apps',{})
        b.call('request','request_planning',{'reason':'取得新证据，改变策略'})
        p['reasoning']={'execution':'high','verification':'max','reason':'新证据显示需要更复杂推理'}
        self.assertTrue(b.call('p2','create_plan',p)['accepted'])
        self.assertEqual(b.model_settings()['reasoning_effort'],'high')
        b.engine.request_settings.update(True,'low')
        self.assertEqual(b.model_settings()['thinking'],'disabled')
        b.engine.completion_review={'status':'awaiting_model'}
        self.assertEqual(b.model_settings()['reasoning_effort'],'low')

    def test_atomic_step_updates_precede_action_and_evidence_attribution(self):
        b=self.bridge();p=plan();p['steps']=[step('first'),step('second',['first'])]
        b.call('p','create_plan',p)
        first=b.call('r1','list_apps',{},action_context={'step_id':'first'})
        result=b.call('r2','list_apps',{},action_context={'step_id':'second','step_updates':[{'step_id':'first','status':'completed','evidence_ids':[first['event_id']],'reason':'实际应用清单已读取'}]})
        self.assertIn('event_id',result)
        self.assertEqual(b.engine.plan_state.data['steps'][0]['status'],'completed')
        self.assertEqual(b.engine.plan_state.data['current_step_id'],'second')
        events=self.ledger.events(task_id=b.task_id,limit=1000)
        self.assertEqual([e for e in events if e.get('call_id')=='r2'][0]['step_id'],'second')

    def test_cannot_advance_with_missing_or_unfinished_step(self):
        b=self.bridge();p=plan();p['steps']=[step('first'),step('second',['first'])]
        b.call('p','create_plan',p)
        for i,context in enumerate([{}, {'step_id':'second'}, {'step_id':'missing'}]):
            result=b.call('r'+str(i),'list_apps',{},action_context=context)
            self.assertIn('error',result)
        self.assertEqual(len(b.engine.dispatcher.calls),0)
        self.assertEqual(b.engine.plan_state.data['current_step_id'],'first')

    def test_optional_readback_is_additive_and_default_is_unchanged(self):
        b=self.bridge();b.call('p','create_plan',plan())
        base=b.call('r1','list_apps',{},action_context={'step_id':'observe'})
        self.assertNotIn('incremental_readback',base)
        self.assertEqual(len(b.engine.dispatcher.calls),1)
        result=b.call('r2','list_apps',{},action_context={'step_id':'observe','readback':['windows']})
        self.assertIn('windows',result['incremental_readback'])
        self.assertEqual([c['tool'] for c in b.engine.dispatcher.calls],['list_apps','list_apps','list_windows'])

    def test_optional_readback_failure_never_repeats_original(self):
        b=self.bridge();b.call('p','create_plan',plan())
        old=b.engine.agent.call
        def call(tool,args,deadline):
            if tool=='list_windows':raise ValueError('readback unavailable')
            return old(tool,args,deadline)
        with patch.object(b.engine.agent,'call',side_effect=call):
            result=b.call('r','list_apps',{},action_context={'step_id':'observe','readback':['windows']})
        self.assertIn('error',result['incremental_readback']['windows'])
        self.assertEqual(len(b.engine.dispatcher.calls),1)

    def test_existing_screenshot_is_reused(self):
        b=self.bridge();b.call('p','create_plan',plan())
        with patch.object(b.engine.agent,'call',side_effect=AssertionError('must reuse')):
            result=b.add_readback({}, {'image_path':'existing.png','capture':'capture'},['screenshot'])
        self.assertEqual(result['incremental_readback']['screenshot']['source'],'existing_action_readback')

    def test_sse_refresh_emits_cursor_only_not_historical_payload(self):
        self.ledger.event(None,{'kind':'model_request','context':{'large':'private-context '*10000}})
        console=Console(self.ledger,self.bridge().control)
        route=next(r for r in create_app(console,start_worker=False).routes if r.path=='/api/stream')
        class Request:
            headers={}
            async def is_disconnected(self):return False
        async def read():
            with patch.object(self.ledger,'events',side_effect=AssertionError('No history replay')):
                response=await route.endpoint(Request(),0)
                value=await anext(response.body_iterator)
                await response.body_iterator.aclose()
                return value
        value=asyncio.run(read())
        self.assertLess(len(value),100)
        self.assertIn('state_changed',value)
        self.assertNotIn('private-context',value)
        self.assertEqual(self.ledger.event_cursor(),1)
