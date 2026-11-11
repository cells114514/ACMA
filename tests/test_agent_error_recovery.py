import copy
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import test_model_session as support
from acma.model_session import ModelSession
from acma.p2_deepseek_model import DeepSeekResponseError,DeepSeekProtocolError,validate_json
from acma.p2_feedback import ActionResultError
from acma.p2_context import essential_last


def broken_json():
    return DeepSeekResponseError('invalid_decision_json','模型决策正文不是有效JSON',
        {'finish_reason':'stop','json_error_line':1,'json_error_column':303,'usage':{}})


class Decisions:
    def __init__(self,items):self.items=iter(items);self.contexts=[];self.callback=None
    def complete(self,system,context,shape):
        self.contexts.append(copy.deepcopy(context));item=next(self.items)
        if self.callback:self.callback()
        if isinstance(item,Exception):raise item
        validate_json({'decision':item['decision']},shape);return item


class RecoveryTests(unittest.TestCase):
    def session(self,items):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        s=ModelSession(support.AutoStore(temporary.name),Decisions(items),tool_loading='eager');s.dispatcher=support.FakeDispatcher(s.store);events=[];s.emit_callback=events.append
        s.send('测试范围内执行任务')
        def cleanup():
            for p in s.path.iterdir():p.unlink()
            s.path.rmdir()
        self.addCleanup(cleanup)
        return s,events

    def test_bad_json_after_completed_read_does_not_replay_it(self):
        s,events=self.session([support.reply('prepare_task',support.contract()),support.reply('list_apps',{}),broken_json(),support.reply('finish',{})])
        self.assertTrue(s.run()['verified'])
        self.assertEqual([c['tool'] for c in s.dispatcher.calls],['list_apps','list_apps']) # final independent verification only
        feedback=s.model.contexts[-1]['protocol_feedback'];self.assertEqual(feedback['structure']['code'],'invalid_decision_json')
        self.assertEqual(s.model.contexts[-1]['history'][-1]['call']['tool'],'list_apps')
        rejected=[e for e in events if e['kind']=='model_response_rejected']
        self.assertEqual(len(rejected),1);self.assertTrue(rejected[0]['will_retry']);self.assertFalse(rejected[0]['action_dispatched'])

    def test_syntax_and_schema_share_three_failure_limit(self):
        s,events=self.session([broken_json(),DeepSeekProtocolError('schema missing decision',{},{}),broken_json()])
        self.assertEqual(s.run()['state'],'protocol_error');self.assertEqual(s.dispatcher.calls,[])
        rejected=[e for e in events if e['kind']=='model_response_rejected']
        self.assertEqual(len(rejected),3);self.assertFalse(rejected[-1]['will_retry'])
        self.assertEqual(s.store.mode(),'paused')

    def test_empty_or_truncated_response_is_not_json_correction_retry(self):
        for code in ('empty_content','output_limit_reached','invalid_response_json'):
            s,events=self.session([DeepSeekResponseError(code,'terminal response failure',{})])
            self.assertEqual(s.run()['state'],'error');self.assertEqual(len(s.model.contexts),1)
            self.assertEqual(s.dispatcher.calls,[])
            self.assertTrue(any(e['kind']=='model_response_failed' for e in events))

    def test_correction_respects_budget(self):
        s,events=self.session([broken_json()]);s.max_calls=1
        self.assertEqual(s.run()['state'],'budget_exhausted');self.assertEqual(len(s.model.contexts),1)
        self.assertFalse(next(e for e in events if e['kind']=='model_response_rejected')['will_retry'])

    def test_pause_resume_during_bad_response_preserves_accepted_scope(self):
        s,events=self.session([support.reply('prepare_task',support.contract()),broken_json(),support.reply('list_apps',{}),support.reply('finish',{})])
        def toggle():
            if len(s.model.contexts)==2:
                s.store.control('pause_requested');s.store.control('resume_requested')
        s.model.callback=toggle
        self.assertTrue(s.run()['verified'])
        self.assertEqual(s.model.contexts[2]['phase'],'act')
        self.assertEqual(s.model.contexts[2]['task_scope']['status'],'accepted')
        self.assertTrue(s.model.contexts[2]['resume_feedback']['scope_preserved'])
        self.assertTrue(any(e['kind']=='decision_discarded' for e in events))
        self.assertEqual(len(s.dispatcher.calls),2)

    def test_pause_resume_during_document_discovery_preserves_scope_and_never_replays(self):
        missing=DeepSeekProtocolError('$.decision.tool: value outside allowed enum',support.reply('list_apps',{}),{})
        s,events=self.session([support.reply('prepare_task',support.contract()),missing,
            missing,support.reply('list_apps',{}),support.reply('finish',{})])
        s.tool_loading='on_demand'
        def toggle():
            if len(s.model.contexts)==2:
                s.store.control('pause_requested');s.store.control('resume_requested')
        s.model.callback=toggle
        self.assertTrue(s.run()['verified'])
        self.assertEqual(s.model.contexts[2]['task_scope']['status'],'accepted')
        self.assertEqual(sum(e['kind']=='task_contract' for e in events),1)
        self.assertEqual(len(s.dispatcher.calls),2)

    def test_refusal_evidence_survives_executor_agent_and_context(self):
        target={'pid':1,'window_id':2}
        c=support.contract();c.update(apps=['explorer.exe'],tools=['list_apps','list_windows','get_window_state','click'])
        s,events=self.session([support.reply('prepare_task',c),support.reply('list_windows',{'app':''}),support.reply('get_window_state',target),
                              support.reply('click',{**target,'element_token':'snapshot:0'}),support.reply('ask_human',{})])
        pointer={'confirmed':False,'reason':'hit_test_identity_occlusion_or_label_mismatch','expected_label':'QQ',
                 'checks':[{'x':39,'y':536,'hit_pid':1,'hit_root':2,'label_matched':False,
                            'uia_chain':[{'name':'FolderView','class':'SysListView32'}]}]}
        class Dispatcher(support.FakeDispatcher):
            def submit(self,spec,task):
                self.calls.append(spec);identifier=self.store.submit(spec,task);tool=spec['tool']
                if tool=='list_windows':result={'windows':[{'pid':1,'window_id':2,'app_name':'explorer.exe','title':'Program Manager'}]}
                elif tool=='get_window_state':result={**target,'snapshot_id':'snapshot','elements':[{'role':'ListItem','label':'QQ','enabled':True,'element_token':'snapshot:0'}]}
                else:result={'effect':'refused','error':'Pointer hit/occlusion validation failed','pointer_verification':pointer}
                self.store.finish(identifier,'refused' if tool=='click' else 'succeeded',result);return identifier
        s.dispatcher=Dispatcher(s.store)
        self.assertEqual(s.run()['state'],'needs_human')
        feedback=next(e['result'] for e in events if e['kind']=='agent_feedback' and e['tool']=='click')
        self.assertEqual(feedback['refusal']['code'],'target_label_unconfirmed')
        self.assertFalse(feedback['dispatched']);self.assertEqual(feedback['verification']['status'],'refused')
        self.assertEqual(feedback['operation']['outcome'],'refused');self.assertEqual(feedback['operation']['call_status'],'finished')
        last=s.model.contexts[-1]['history'][-1]['result']
        self.assertEqual(last['pointer_verification']['checks'][0]['uia_chain'][0]['name'],'FolderView')
        self.assertEqual(last['refusal']['stage'],'pointer_precheck')
        self.assertEqual(len([c for c in s.dispatcher.calls if c['tool']=='click']),1)

    def test_unknown_result_does_not_claim_nothing_was_sent(self):
        error=ActionResultError('action','unknown',{'error':'result lost'},'click',{'pid':1,'window_id':2})
        self.assertIsNone(error.feedback['dispatched']);self.assertEqual(error.feedback['effect'],'unknown')
        self.assertNotIn('refusal',error.feedback)


if __name__=='__main__':unittest.main()
