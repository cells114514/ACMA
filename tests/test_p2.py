import base64
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2 import Engine, TaskStore, NeedsReview, check_task
from acma.p2_model import ReplayModel, JsonEndpointModel
from acma.control import Store


def task():
    return {'goal':'create result','files':['result.txt'],'window':None,'click_labels':[],
            'completion':[{'kind':'file_equals','target':'result.txt','equals':'中文 OK'}],
            'budget':{'actions':20,'model_calls':4,'seconds':300}}


def write(text='中文 OK', filename='result.txt'):
    return {'type':'act','tool':'write_text','arguments':{'file':filename,'text':text},
            'expect':{'kind':'file_equals','target':filename,'equals':text}}


class Dispatcher:
    def __init__(self):
        self.current_mode='running'; self.files={}; self.rows={}; self.specs=[]
        self.drop_write=False; self.field='before'; self.duplicate=False; self.focused=False

    def mode(self): return self.current_mode

    def pause(self):
        self.current_mode='paused'
        return self.current_mode

    def submit(self,spec,task_id):
        self.specs.append(spec); identifier=str(len(self.specs))
        if spec['kind']=='command':
            name=re.search(r"\$path=Join-Path \$root '([^']+)'",spec['script'])[1]
            payload=re.search(r"FromBase64String\('([^']*)'\)",spec['script'])
            if payload and not self.drop_write:
                self.files[name]=base64.b64decode(payload[1]).decode('utf-8')
            result={'exit_code':0,'stdout':json.dumps({'exists':name in self.files,'content':self.files.get(name)})}
        elif spec['kind']=='observe':
            element={'role':'Edit','label':'测试区','enabled':True,'actions':['set_value','scroll'] if self.focused else ['set_value'],'value':self.field,'element_token':'fresh'}
            result={'pid':10,'window_id':20,'window_title':'ACMA Browser Control Test - fixture','elements_complete':True,
                    'elements':[element,dict(element)] if self.duplicate else [element]}
        else:
            if spec['tool']=='click': self.focused=True
            if spec['tool']=='type_text': self.field=spec['arguments']['text']
            result={'effect':'unverifiable'}
        self.rows[identifier]={'state':'unverified' if spec['kind']=='desktop' else 'succeeded','result':result}
        return identifier

    def wait(self,identifier,deadline): return self.rows[identifier]


class P2Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.tasks=TaskStore(self.temp.name); self.dispatcher=Dispatcher()

    def run_task(self, decisions, spec=None):
        identifier=self.tasks.create(spec or task())
        return Engine(self.tasks,self.dispatcher,ReplayModel(decisions)).run(identifier)

    def test_file_loop_requires_independent_read_and_final_verification(self):
        result=self.run_task([write(),{'type':'finish'}])
        self.assertEqual(result['state'],'verified')
        self.assertEqual(result['actions'],6)
        self.assertEqual(result['model_calls'],2)
        events=result['events']
        change=next(e for e in events if e['kind']=='verification')
        self.assertFalse(change['before']['files']['result.txt']['exists'])
        self.assertEqual(change['after']['files']['result.txt']['content'],'中文 OK')
        self.assertTrue(change['passed'])

    def test_model_finish_cannot_claim_success_without_file(self):
        result=self.run_task([{'type':'finish'}])
        self.assertEqual(result['state'],'needs_review')
        self.assertFalse(next(e for e in result['events'] if e['kind']=='final_verification')['passed'])

    def test_write_reported_success_but_readback_missing_stops_once(self):
        self.dispatcher.drop_write=True
        result=self.run_task([write(),write()])
        self.assertEqual(result['state'],'needs_review')
        self.assertEqual(result['model_calls'],1)
        self.assertEqual(sum('WriteAllText' in s.get('script','') for s in self.dispatcher.specs),1)

    def test_scope_and_shell_injection_rejected_before_mutation(self):
        for name in ['../bad.txt',"a';whoami;.txt",'CON.txt',r'C:\bad.txt']:
            spec=task(); spec['files']=[name]
            with self.assertRaises(ValueError): check_task(spec)
        result=self.run_task([write(filename='other.txt')])
        self.assertEqual(result['state'],'needs_review')
        self.assertEqual(self.dispatcher.files,{})

    def test_readonly_tool_policy_blocks_even_a_valid_write_decision(self):
        definition=task();definition['allowed_tools']=[]
        result=self.run_task([write()],definition)
        self.assertEqual(result['state'],'needs_review')
        self.assertIn('not authorized',result['detail'])
        self.assertEqual(self.dispatcher.files,{})
        self.assertFalse(any('WriteAllText' in s.get('script','') for s in self.dispatcher.specs))

    def test_budget_reserves_action_before_dispatch(self):
        spec=task(); spec['budget']['actions']=1
        result=self.run_task([write()],spec)
        self.assertEqual(result['state'],'needs_review')
        self.assertEqual(len(self.dispatcher.specs),1)
        self.assertEqual(self.dispatcher.files,{})

    def test_paused_controller_sends_nothing(self):
        self.dispatcher.current_mode='paused'
        result=self.run_task([write()])
        self.assertEqual(result['state'],'paused')
        self.assertEqual(self.dispatcher.specs,[])

    def test_pause_while_model_thinks_blocks_write(self):
        identifier=self.tasks.create(task()); dispatcher=self.dispatcher
        class Model:
            def decide(self, context):
                dispatcher.current_mode='pause_requested'
                return {'decision':write()}
        result=Engine(self.tasks,dispatcher,Model()).run(identifier)
        self.assertEqual(result['state'],'paused')
        self.assertEqual(dispatcher.files,{})

    def test_edit_during_model_decision_blocks_overwrite(self):
        identifier=self.tasks.create(task()); dispatcher=self.dispatcher
        class Model:
            def decide(self,context):
                dispatcher.files['result.txt']='human edit'
                return {'decision':write()}
        result=Engine(self.tasks,dispatcher,Model()).run(identifier)
        self.assertEqual(result['state'],'needs_review')
        self.assertEqual(dispatcher.files['result.txt'],'human edit')
        self.assertFalse(any('WriteAllText' in s.get('script','') for s in dispatcher.specs))

    def test_crashed_task_is_not_replayed_and_blocks_second_task(self):
        first=self.tasks.create(task()); self.tasks.claim(first)
        with self.assertRaises(NeedsReview): self.tasks.claim(first)
        second=self.tasks.create(task())
        with self.assertRaises(NeedsReview): self.tasks.claim(second)

    def test_each_explicit_resume_uses_a_new_desktop_session(self):
        identifier=self.tasks.create(task())
        self.dispatcher.current_mode='paused'
        first=Engine(self.tasks,self.dispatcher,ReplayModel([])).run(identifier)
        second=Engine(self.tasks,self.dispatcher,ReplayModel([])).run(identifier)
        self.assertNotEqual(first['desktop_session'],second['desktop_session'])
        self.assertEqual(self.dispatcher.specs,[])

    def test_task_reconciliation_preserves_evidence_and_does_not_resume(self):
        record=self.run_task([{'type':'finish'}])
        p1=Store(Path(self.temp.name)/'p1')
        recovered=self.tasks.reconcile(record['id'],'Independent read confirms no write was sent; retain original failed final verification.',p1)
        self.assertEqual(recovered['state'],'paused')
        self.assertEqual(p1.mode(),'paused')
        self.assertEqual(recovered['events'][-1]['kind'],'operator_reconciled')
        self.assertEqual(recovered['events'][-1]['previous_state'],'needs_review')

    def test_unknown_p1_result_blocks_task_reconciliation(self):
        record=self.run_task([{'type':'finish'}])
        p1=Store(Path(self.temp.name)/'p1');p1.set_mode('running')
        with self.assertRaises(NeedsReview):self.tasks.reconcile(record['id'],'Independent evidence has sufficient length.',p1)
        p1.set_mode('paused')
        from acma.control import VM_ID
        identifier=p1.submit({'vm_id':VM_ID,'kind':'observe','tool':'get_screen_size','arguments':{}})
        with self.assertRaises(NeedsReview):self.tasks.reconcile(record['id'],'Independent evidence has sufficient length.',p1)
        p1.finish(identifier,'unknown',{'error':'injected unknown read result'})
        p1.set_mode('paused')
        with self.assertRaises(NeedsReview):self.tasks.reconcile(record['id'],'Independent evidence has sufficient length.',p1)

    def test_window_input_unverified_delivery_can_pass_independent_readback(self):
        spec=task(); spec['files']=[]
        spec['window']={'pid':10,'window_id':20,'title':'ACMA Browser Control Test - fixture'}
        expected={'kind':'field_equals','target':'测试区','equals':'中文 OK'}
        spec['completion']=[expected]
        action={'type':'act','tool':'fill_text','arguments':{'label':'测试区','text':'中文 OK'},'expect':expected}
        result=self.run_task([action,{'type':'finish'}],spec)
        self.assertEqual(result['state'],'verified')
        self.assertEqual(next(s for s in self.dispatcher.specs if s['kind']=='desktop')['arguments']['element_token'],'fresh')

    def test_ambiguous_element_refused_without_desktop_write(self):
        self.dispatcher.duplicate=True
        spec=task(); spec['files']=[]
        spec['window']={'pid':10,'window_id':20,'title':'ACMA Browser Control Test - fixture'}
        expected={'kind':'field_equals','target':'测试区','equals':'中文 OK'}; spec['completion']=[expected]
        result=self.run_task([{'type':'act','tool':'fill_text','arguments':{'label':'测试区','text':'中文 OK'},'expect':expected}],spec)
        self.assertEqual(result['state'],'needs_review')
        self.assertFalse(any(s['kind']=='desktop' for s in self.dispatcher.specs))

    def test_fill_guards_only_read_window_but_keep_final_file_verification(self):
        spec=task()
        spec['window']={'pid':10,'window_id':20,'title':'ACMA Browser Control Test - fixture'}
        expected={'kind':'field_equals','target':'测试区','equals':'中文 OK'}
        spec['completion'].append(expected)
        self.dispatcher.files['result.txt']='中文 OK'
        result=self.run_task([{'type':'act','tool':'fill_text','arguments':{'label':'测试区','text':'中文 OK'},'expect':expected},{'type':'finish'}],spec)
        self.assertEqual(result['state'],'verified')
        commands=[s for s in self.dispatcher.specs if s['kind']=='command']
        self.assertEqual(len(commands),5)
        guards=[e for e in result['events'] if e['kind']=='observation' and e['purpose']=='fill_guard']
        self.assertEqual(len(guards),2)
        self.assertTrue(all(e['scope']=='window_only' and e['file_count']==0 for e in guards))
        final=next(e for e in result['events'] if e['kind']=='final_verification')
        self.assertTrue(final['passed'])
        self.assertEqual(final['observation']['files']['result.txt']['content'],'中文 OK')

    def test_window_only_guard_still_blocks_human_editor_change_after_click(self):
        definition=task();definition['window']={'pid':10,'window_id':20,'title':'ACMA Browser Control Test - fixture'}
        self.dispatcher.files['result.txt']='中文 OK'
        expected={'kind':'field_equals','target':'测试区','equals':'中文 OK'}
        definition['completion'].append(expected)
        submit=self.dispatcher.submit
        def changed(spec,task_id):
            identifier=submit(spec,task_id)
            if spec.get('tool')=='click':self.dispatcher.field='human edit after click'
            return identifier
        self.dispatcher.submit=changed
        result=self.run_task([{'type':'act','tool':'fill_text','arguments':{'label':'测试区','text':'中文 OK'},'expect':expected}],definition)
        self.assertEqual(result['state'],'needs_review')
        self.assertEqual(self.dispatcher.field,'human edit after click')
        self.assertFalse(any(s.get('tool') in {'press_key','type_text'} for s in self.dispatcher.specs))

    def test_window_only_guard_still_blocks_human_editor_change_after_ctrl_a(self):
        definition=task();definition['window']={'pid':10,'window_id':20,'title':'ACMA Browser Control Test - fixture'}
        self.dispatcher.files['result.txt']='中文 OK'
        expected={'kind':'field_equals','target':'测试区','equals':'中文 OK'}
        definition['completion'].append(expected)
        submit=self.dispatcher.submit
        def changed(spec,task_id):
            identifier=submit(spec,task_id)
            if spec.get('tool')=='press_key':self.dispatcher.field='human edit after ctrl+a'
            return identifier
        self.dispatcher.submit=changed
        result=self.run_task([{'type':'act','tool':'fill_text','arguments':{'label':'测试区','text':'中文 OK'},'expect':expected}],definition)
        self.assertEqual(result['state'],'needs_review')
        self.assertEqual(self.dispatcher.field,'human edit after ctrl+a')
        self.assertTrue(any(s.get('tool')=='press_key' for s in self.dispatcher.specs))
        self.assertFalse(any(s.get('tool')=='type_text' for s in self.dispatcher.specs))

    def test_model_endpoint_credentials_and_plain_remote_http_refused(self):
        for url in ['http://example.com/model','https://user:secret@example.com/model','https://example.com/?key=secret']:
            with self.assertRaises(ValueError): JsonEndpointModel(url)
        JsonEndpointModel('http://127.0.0.1:8099/decide')


if __name__=='__main__': unittest.main()
