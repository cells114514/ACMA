import unittest
import test_console as support
from fastapi.testclient import TestClient
from acma.workflow_graph import build
from acma.console_service import Console,create_app


def task():
    return {'id':'t','goal':'打开浏览器并搜索','state':'running','milestones':[
        {'id':'open','title':'打开浏览器','status':'pending','revision':1,'created_revision':1,'depends_on':[]},
        {'id':'search','title':'搜索','status':'pending','revision':1,'created_revision':1,'depends_on':['open']} ]}


def record(seq,kind,tool=None,step='open',result=None,**values):
    return {'seq':seq,'kind':kind,'step_id':step,'tool':tool,'value':{'tool':tool,'step_id':step,'result':result or {},**values}}


class WorkflowGraphTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge

    def test_initial_nodes_are_plan_only_with_dependencies(self):
        g=build(task(),[],[])
        self.assertEqual([n['kind'] for n in g['nodes']],['goal','milestone','milestone'])
        self.assertTrue(any(e['source']=='step:open' and e['target']=='step:search' and e['planned'] for e in g['edges']))
        self.assertEqual(g['operation_count'],0)

    def test_real_decision_action_evidence_are_inserted_between_milestones(self):
        records=[record(1,'model_response',tool_calls=[{'id':'a'}],text='读取页面'),record(2,'native_tool_result','list_windows','open',{'event_id':1},call_id='run:a')]
        g=build(task(),records,[]);kinds={n['id']:n['kind'] for n in g['nodes']}
        self.assertEqual(kinds['decision:2'],'decision');self.assertEqual(kinds['action:2'],'observation');self.assertEqual(kinds['evidence:2'],'evidence')
        self.assertTrue(any(e['source']=='step:open' and e['target']=='step:search' and e['planned'] for e in g['edges']))

    def test_refusal_is_feedback_not_a_successful_continuation(self):
        records=[record(1,'native_tool_result','click',result={'effect':'refused','dispatched':False}),
                 record(2,'native_tool_result','list_windows')]
        g=build(task(),records,[])
        self.assertTrue(any(e['source']=='action:1' and e['target']=='evidence:1' and e['kind']=='rejection' for e in g['edges']))
        self.assertTrue(any(e['source']=='evidence:1' and e['target']=='action:2' and e['kind']=='feedback' for e in g['edges']))
        self.assertTrue(any(e['source']=='operation:1' and e['target']=='action:2' and e['kind']=='flow' for e in g['edges']))
        self.assertFalse(any(e['source']=='evidence:1' and e['target']=='step:search' for e in g['edges']))

    def test_rejected_and_accepted_attempts_are_siblings(self):
        t=task();t['milestones'][0]['status']='completed'
        records=[record(1,'native_tool_result','click',result={'effect':'refused'}),
                 record(2,'native_tool_result','click',result={'effect':'refused'}),
                 record(3,'native_tool_result','click',result={'effect':'confirmed'})]
        g=build(t,records,[]);nodes={n['id']:n for n in g['nodes']}
        for seq in (1,2,3):
            self.assertTrue(any(e['source']=='operation:1' and e['target']=='attempt:'+str(seq) and e['kind']=='attempt' for e in g['edges']))
            self.assertEqual(nodes['action:'+str(seq)]['attempt_number'],seq)
        self.assertTrue(any(e['source']=='action:3' and e['target']=='assessment:open' for e in g['edges']))
        for seq in (1,2):
            self.assertTrue(all(e['kind']=='feedback' for e in g['edges'] if e['source']=='evidence:'+str(seq)))
        self.assertTrue(any(e['source']=='evidence:2' and e['target']=='attempt:3' and e['kind']=='feedback' for e in g['edges']))

    def test_retry_preserves_model_decisions_on_backbone(self):
        records=[record(1,'model_response',tool_calls=[{'id':'a'}],text='尝试点击'),
                 record(2,'native_tool_result','click',result={'effect':'refused'},call_id='run:a'),
                 record(3,'model_response',tool_calls=[{'id':'b'}],text='调整投递后重试'),
                 record(4,'native_tool_result','click',result={'effect':'confirmed'},call_id='run:b')]
        g=build(task(),records,[]);nodes={n['id']:n for n in g['nodes']}
        self.assertEqual(nodes['decision:2']['kind'],'decision')
        self.assertEqual(nodes['decision:4']['summary'],'调整投递后重试')
        self.assertTrue(any(e['source']=='decision:2' and e['target']=='decision:4' and e['kind']=='decision_flow' for e in g['edges']))
        for seq in (2,4):
            self.assertTrue(any(e['source']=='operation:2' and e['target']=='attempt:'+str(seq) for e in g['edges']))
            self.assertTrue(any(e['source']=='decision:'+str(seq) and e['target']=='attempt:'+str(seq) and e['kind']=='decision_reference' for e in g['edges']))
        self.assertTrue(any(e['source']=='evidence:2' and e['target']=='decision:4' and e['kind']=='feedback' for e in g['edges']))

    def test_diagnostic_observation_does_not_serialize_retry(self):
        records=[record(1,'native_tool_result','click',result={'effect':'refused'}),
                 record(2,'native_tool_result','get_window_state',result={'event_id':42}),
                 record(3,'native_tool_result','click',result={'effect':'confirmed'})]
        g=build(task(),records,[])
        self.assertTrue(any(e['source']=='operation:1' and e['target']=='attempt:3' for e in g['edges']))
        self.assertTrue(any(e['source']=='evidence:2' and e['target']=='attempt:3' and e['kind']=='feedback' for e in g['edges']))
        self.assertFalse(any(e['source']=='evidence:1' and e['kind']!='feedback' for e in g['edges']))

    def test_different_known_targets_are_not_labeled_same_retry(self):
        records=[record(1,'native_tool_result','click',result={'effect':'refused'}),
                 record(2,'native_tool_result','click',result={'effect':'confirmed'})]
        records[0]['arguments']={'window_id':12,'label':'保存'}
        records[1]['arguments']={'window_id':12,'label':'取消'}
        g=build(task(),records,[])
        self.assertNotIn('attempt:2',{n['id'] for n in g['nodes']})
        self.assertTrue(any(e['source']=='evidence:1' and e['target']=='action:2' and e['kind']=='feedback' for e in g['edges']))

    def test_replanning_does_not_reuse_old_attempt_group(self):
        records=[record(1,'native_tool_result','click',result={'effect':'refused'}),
                 record(2,'planning_requested'),record(3,'plan_updated',value={'revision':2}),
                 record(4,'native_tool_result','click',result={'effect':'confirmed'},plan_revision=2)]
        g=build(task(),records,[])
        self.assertTrue(any(e['source']=='evidence:1' and e['target']=='plan:2' for e in g['edges']))
        self.assertNotIn('attempt:4',{n['id'] for n in g['nodes']})

    def test_uncertain_delivery_is_not_a_rejected_attempt_or_replayed(self):
        g=build(task(),[record(1,'native_tool_result','click',result={'effect':'unknown'}),
                        record(2,'native_tool_result','click',result={'effect':'confirmed'})],[])
        self.assertFalse(any(n['kind']=='operation' for n in g['nodes']))
        self.assertTrue(any(e['source']=='action:1' and e['target']=='action:2' and e['kind']=='flow' for e in g['edges']))
        self.assertFalse(any(e['source']=='evidence:1' for e in g['edges']))

    def test_completed_parent_connects_verified_tail_to_next_step(self):
        t=task();t['milestones'][0]['status']='completed'
        g=build(t,[record(1,'native_tool_result','click',result={'effect':'confirmed'})],[])
        self.assertTrue(any(e['source']=='assessment:open' and e['target']=='step:search' and not e['planned'] for e in g['edges']))

    def test_refused_and_unverified_are_not_marked_completed(self):
        records=[record(1,'native_tool_result','click',result={'error':'no input sent','effect':'refused'}),record(2,'native_tool_result','click',result={'effect':'unverifiable'})]
        states={n['id']:n['status'] for n in build(task(),records,[])['nodes']}
        self.assertEqual(states['action:1'],'refused');self.assertEqual(states['action:2'],'unverified')

    def test_transport_error_is_unknown_not_claimed_unsent(self):
        g=build(task(),[record(1,'native_tool_result','click',result={'error':'connection interrupted','verification':{'status':'unknown'}})],[])
        self.assertEqual(next(n for n in g['nodes'] if n['id']=='action:1')['status'],'unknown')

    def test_registered_screenshot_links_only_with_exact_record(self):
        records=[record(1,'native_tool_result','get_window_state',result={'artifact_id':'image-a','event_id':1})]
        artifacts=[{'id':'image-a','step_id':'open','path':'a.png'},{'id':'image-b','step_id':'open','path':'b.png'}]
        g=build(task(),records,artifacts);nodes={n['id']:n for n in g['nodes']}
        self.assertEqual(nodes['evidence:1']['artifact_ids'],['image-a'])
        self.assertEqual(nodes['action:1']['artifact_ids'],['image-a'])
        self.assertIn('capture:image-b',nodes)
        self.assertFalse(any(e['source']=='action:1' and e['target']=='capture:image-b' for e in g['edges']))

    def test_replan_keeps_old_nodes_and_connects_recorded_feedback(self):
        t=task();t['milestones'][0]['status']='replaced';t['milestones'].append({'id':'login','title':'登录','status':'pending','revision':2,'created_revision':2,'depends_on':[]})
        records=[record(1,'plan_updated',value={'revision':1}),record(2,'native_tool_result','get_window_state',result={'event_id':1}),record(3,'planning_requested'),record(4,'plan_updated',value={'revision':2,'revision_reason':'发现登录页'})]
        g=build(t,records,[])
        self.assertTrue(any(n['id']=='step:open' and n['status']=='replaced' for n in g['nodes']))
        self.assertTrue(any(e['source']=='action:2' and e['target']=='plan:2' for e in g['edges']))
        self.assertTrue(any(e['source']=='plan:2' and e['target']=='step:login' for e in g['edges']))

    def test_cross_step_later_reference_never_creates_a_cycle(self):
        t=task();t['milestones'][0].update(status='completed',evidence_ids=[2])
        g=build(t,[record(1,'native_tool_result','list_windows','search',{'event_id':2})],[])
        self.assertTrue(g['warnings'])
        self.assertFalse(any(e['source']=='evidence:1' and e['target']=='assessment:open' for e in g['edges']))

    def test_trace_limit_is_explicit_and_malformed_shortcut_stays_visible(self):
        records=[record(i,'native_tool_result','press_key',result={'error':'invalid keys'}) for i in range(1,5)]
        records[-1]['arguments']={'keys':42}
        g=build(task(),records,[],limit=2)
        self.assertEqual(g['omitted_operations'],2);self.assertTrue(g['truncated'])
        self.assertEqual(g['operation_count'],2)

    def test_graph_api_is_readonly_small_and_cache_updates(self):
        b=self.bridge()
        self.ledger.event(b.task_id,{'kind':'model_request','context':{'large':'DO-NOT-TRANSFER '*20000}})
        with TestClient(create_app(Console(self.ledger,b.control),start_worker=False)) as client:
            url='/api/tasks/'+b.task_id+'/graph';first=client.get(url)
            self.assertEqual(first.status_code,200);self.assertLess(len(first.content),5000)
            self.assertNotIn('DO-NOT-TRANSFER',first.text)
            self.ledger.event(b.task_id,{'kind':'native_tool_result','tool':'list_apps','call_id':'new','result':{'event_id':1}})
            self.assertEqual(client.get(url).json()['operation_count'],1)
            self.assertEqual(client.get('/api/tasks/missing/graph').status_code,404)
