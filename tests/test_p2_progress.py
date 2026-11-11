import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_progress import ProgressMonitor,intent,evidence
from acma.p2_desktop_agent import BrowserSearchPolicy,DesktopAgent

TARGET={'pid':1,'window_id':2}


class ProgressTests(unittest.TestCase):
    def test_three_known_unchanged_actions_warn_and_fourth_is_blocked(self):
        m=ProgressMonitor();d=intent('get_window_state',TARGET);state={'target.value':'q'}
        for i in range(3):
            self.assertIsNone(m.before(d))
            r=m.record(d,TARGET,state,state)
            self.assertEqual(bool(r['warning']),i==2)
        self.assertEqual(r['warning']['classification'],'known_no_progress')
        self.assertFalse(m.before(d)['dispatched'])

    def test_unknown_focus_warns_about_missing_evidence_not_failed_click(self):
        m=ProgressMonitor();args={**TARGET,'element_token':'dynamic'}
        d=intent('click',args,{'role':'Edit','label':'address'})
        for i in range(3):r=m.record(d,args,{'target.value':'q'},{'target.value':'q'})
        self.assertEqual(r['outcome'],'unobservable')
        self.assertEqual(r['warning']['classification'],'repeated_without_new_evidence')
        self.assertIn('not proven failed',r['warning']['reason'])

    def test_new_state_resets_scope_counters_and_warning(self):
        m=ProgressMonitor();d=intent('get_window_state',TARGET)
        for i in range(3):m.record(d,TARGET,{'target.value':'old'},{'target.value':'old'})
        m.record(d,TARGET,{'target.value':'old'},{'target.value':'new'})
        self.assertIsNone(m.before(d))
        self.assertIsNone(m.feedback)
        r=m.record(d,TARGET,{'target.value':'new'},{'target.value':'new'})
        self.assertEqual(r['repeat_count'],1)

    def test_window_is_six_model_actions_and_unrelated_actions_expire_warning(self):
        m=ProgressMonitor();d=intent('get_window_state',TARGET)
        for i in range(3):m.record(d,TARGET,{'target.value':'q'},{'target.value':'q'})
        for i in range(6):m.skip(intent('list_windows',{'app':'other'+str(i)}))
        self.assertIsNone(m.before(d))
        self.assertEqual(len(m.window),6)

    def test_loading_poll_is_waiting_not_no_progress(self):
        m=ProgressMonitor();d=intent('get_window_state',TARGET);state={'document.urls':('url',)}
        for i in range(5):
            r=m.record(d,TARGET,state,state,waiting=True)
            self.assertEqual(r['outcome'],'waiting');self.assertIsNone(r['warning'])
        for i in range(3):r=m.record(d,TARGET,state,state,waiting=False)
        self.assertIsNotNone(r['warning'])

    def test_cache_loop_warning_still_allows_explicit_new_observation(self):
        m=ProgressMonitor();cached=intent('get_window_state',TARGET)
        for i in range(3):m.record(cached,TARGET,{'target.value':'q'},{'target.value':'q'})
        self.assertIsNotNone(m.before(cached))
        self.assertIsNone(m.before(intent('get_window_state',{**TARGET,'force_refresh':True})))

    def test_tokens_times_and_geometry_do_not_create_progress(self):
        p=BrowserSearchPolicy('q')
        a={**TARGET,'fresh':True,'window_title':'test','snapshot_id':'old','elements':[
            {'role':'Edit','label':'地址和搜索栏','enabled':True,'value':'q','element_token':'old','frame':{'x':0}}]}
        b=copy.deepcopy(a);b['snapshot_id']='new';b['observed_at']='new time'
        b['elements'][0].update(element_token='new',frame={'x':99})
        self.assertEqual(evidence(a,{},p,'get_window_state',TARGET),evidence(b,{},p,'get_window_state',TARGET))
        self.assertEqual(intent('click',{**TARGET,'element_token':'old'},a['elements'][0]),
                         intent('click',{**TARGET,'element_token':'new'},b['elements'][0]))

    def test_caret_change_is_evidence_even_if_text_is_same(self):
        m=ProgressMonitor();args={**TARGET,'key':'end','modifiers':[]};d=intent('press_key',args)
        r=m.record(d,args,{'target.value':'q','caret':0},{'target.value':'q','caret':1})
        self.assertEqual(r['outcome'],'changed_or_new_evidence')

    def test_agent_shows_warning_then_pauses_before_fourth_dispatch(self):
        class Model:
            def __init__(self):self.requests=[]
            def complete(self,system,context,schema):
                self.requests.append(copy.deepcopy(context))
                return {'decision':{'tool':'get_window_state','arguments':TARGET}}
        class Dispatcher:
            def __init__(self):self.status='running'
            def mode(self):return self.status
            def pause(self):self.status='paused'
        def state(token):return {**TARGET,'fresh':True,'window_title':'ACMA Browser Control Test - Edge','elements':[
            {'role':'Edit','label':'地址和搜索栏','enabled':True,'value':'q','element_token':token}]}
        class Agent(DesktopAgent):
            def __init__(self,*args):super().__init__(*args);self.executed=0
            def call(self,tool,args,deadline):
                self.executed+=1;r=state(str(self.executed));self.policy.accept(tool,args,r);return r
        p=BrowserSearchPolicy('q');p.windows[(1,2)]='ACMA Browser Control Test - Edge'
        model=Model();dispatcher=Dispatcher();events=[]
        a=Agent(model,dispatcher,p,'test',events.append);a.observation=state('initial')
        r=a.run('observe')
        self.assertEqual(r['state'],'paused_no_progress')
        self.assertEqual(a.executed,3)
        self.assertEqual(len(model.requests),4)
        self.assertEqual(model.requests[-1]['progress_monitor']['status'],'warning')
        self.assertEqual(dispatcher.mode(),'paused')
        self.assertTrue(any(e['kind']=='progress_pause' for e in events))


if __name__=='__main__':unittest.main()
