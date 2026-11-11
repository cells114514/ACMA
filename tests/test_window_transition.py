import base64
import copy
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.control import Store,Worker,VM_ID,now
from acma.window_transition import post_click_window,verify_transition

ERROR='foreground_unavailable: exact target HWND 0x2 or a verified same-process post-action window was not foreground after the click (actual foreground HWND 0x3)'
TARGET={'pid':1,'window_id':2}


def evidence():
    before=[{**TARGET,'app_name':'msedge.exe','title':'page','is_on_screen':True}]
    after=before+[{'pid':7,'window_id':3,'app_name':'msedge.exe','title':'打开','is_on_screen':True}]
    probe={'read_only':True,'target':{**TARGET,'exe_path':r'C:\Edge\msedge.exe','session_id':1},
           'candidate':{'pid':7,'window_id':3,'exe_path':r'C:\Edge\msedge.exe','session_id':1,'visible':True,'owner_chain':[2]}}
    return before,after,probe


class TransitionTests(unittest.TestCase):
    def handoff(self):
        before,after,probe=evidence();after=after[1:]
        prior={**probe['target'],'process_started_at':'2026-01-01T00:00:00Z','checked_at_utc':now()}
        probe['target']={'window_id':2,'pid':0};probe['candidate']['owner_chain']=[];probe['foreground_hwnd']=3
        return before,after,probe,prior

    def test_disappeared_source_handoff_requires_prior_native_proof_and_actual_foreground(self):
        before,after,probe,prior=self.handoff()
        result=verify_transition(TARGET,before,after,probe,3,prior)
        self.assertEqual(result['status'],'verified');self.assertFalse(result['input_replayed'])
        self.assertIn('source_disappeared',result['reason'])
        self.assertEqual(verify_transition(TARGET,before,after,probe,3)['status'],'unverified')
        self.assertEqual(verify_transition(TARGET,before,before+after,probe,3,prior)['status'],'unverified')

    def test_handoff_rejects_changed_program_session_identity_or_foreground(self):
        for change in [{'exe_path':r'C:\Other\msedge.exe'},{'session_id':2},{'pid':99},{'checked_at_utc':None}]:
            before,after,probe,prior=self.handoff();prior.update(change)
            self.assertEqual(verify_transition(TARGET,before,after,probe,3,prior)['status'],'unverified')
        before,after,probe,prior=self.handoff();probe['foreground_hwnd']=9
        self.assertEqual(verify_transition(TARGET,before,after,probe,3,prior)['status'],'unverified')

    def test_handoff_accepts_fresh_readback_when_foreground_has_moved(self):
        before,after,probe,prior=self.handoff();probe['foreground_hwnd']=99
        read={'pid':7,'window_id':3,'snapshot_id':'new','elements':[{'role':'Document','value':'app://workspace'}]}
        result=verify_transition(TARGET,before,after,probe,3,prior,read)
        self.assertEqual(result['status'],'verified');self.assertFalse(result['foreground']['confirmed'])
        self.assertTrue(result['foreground']['activation_required_before_input']);self.assertFalse(result['input_replayed'])
        for change in [{'pid':99},{'window_id':99},{'elements':[]},{'error':'read failed'},{'effect':'refused'}]:
            self.assertEqual(verify_transition(TARGET,before,after,probe,3,prior,{**read,**change})['status'],'unverified')

    def test_worker_handoff_with_changed_foreground_reads_new_window_without_replay(self):
        self._worker_transition(handoff=True,foreground_moved=True)

    def test_cross_process_owned_dialog_is_verified(self):
        before,after,probe=evidence()
        self.assertEqual(post_click_window(ERROR),3)
        result=verify_transition(TARGET,before,after,probe,3)
        self.assertEqual(result['status'],'verified');self.assertEqual(result['next_target']['pid'],7)
        self.assertFalse(result['input_replayed'])
        self.assertIsNone(post_click_window('transport timed out'))

    def test_same_name_or_program_alone_does_not_verify(self):
        for change in [{'owner_chain':[]},{'exe_path':r'C:\Other\msedge.exe'},{'session_id':2},{'pid':99},{'visible':False}]:
            before,after,probe=evidence();probe['candidate'].update(change)
            self.assertEqual(verify_transition(TARGET,before,after,probe,3)['status'],'unverified')

    def test_existing_or_ambiguous_window_does_not_count_as_new_transition(self):
        before,after,probe=evidence()
        self.assertEqual(verify_transition(TARGET,after,after,probe,3)['status'],'unverified')
        self.assertEqual(verify_transition(TARGET,before,after+[after[-1]],probe,3)['status'],'unverified')

    def test_agent_rebinds_to_verified_dialog_and_reads_new_elements(self):
        from acma.task_contract import ModelTaskPolicy
        from acma.p2_desktop_agent import DesktopAgent
        before,after,probe=evidence();p=ModelTaskPolicy({'goal':'open','apps':['msedge.exe'],'texts':[],
            'files':[],'allow_submit':False,'seconds':300,'max_calls':20,
            'completion':[{'kind':'title_contains','app':'msedge.exe','label':'','value':'打开'}]})
        p.accept('list_windows',{'app':''},{'windows':before})
        p.accept('get_window_state',TARGET,{'elements':[{'role':'Button','enabled':True,'label':'open','element_token':'s1:0'}]})
        transition=verify_transition(TARGET,before,after,probe,3)
        class Agent(DesktopAgent):
            def __init__(self):super().__init__(None,None,p,'test',lambda e:None);self.calls=[]
            def _call_once(self,tool,args,deadline):
                self.policy.validate(tool,args);self.calls.append((tool,args))
                if tool=='click':return {'effect':'confirmed','window_transition':transition}
                result={'pid':7,'window_id':3,'window_title':'打开','elements':[{'role':'Edit','label':'File','enabled':True,'element_token':'s2:0'}]}
                self.policy.accept(tool,args,result);return result
        agent=Agent();result=agent.call('click',{**TARGET,'element_token':'s1:0'},999)
        self.assertEqual([t for t,a in agent.calls],['click','get_window_state'])
        self.assertEqual(agent.calls[-1][1],{'pid':7,'window_id':3})
        self.assertEqual(agent.observation['window_id'],3)
        self.assertNotIn((1,2),p.elements)
        self.assertEqual(result['verification']['status'],'confirmed')

    def test_worker_confirms_owned_window_without_replaying_click_and_saves_diagnostic(self):
        self._worker_transition()

    def test_worker_confirms_disappeared_source_handoff_without_replaying_click(self):
        self._worker_transition(handoff=True)

    def _worker_transition(self,handoff=False,foreground_moved=False):
        before,after,probe=evidence()
        prior=None
        if handoff:before,after,probe,prior=self.handoff()
        if foreground_moved:probe['foreground_hwnd']=99
        class Backend:
            diagnostic_screenshots=True
            def __init__(self):self.clicked=False;self.clicks=0
            def cua(self,tool,args):
                if tool=='list_windows':return {'windows':after if self.clicked else before}
                if tool=='click':self.clicked=True;self.clicks+=1;return {'effect':'unknown','error':ERROR}
                if tool=='get_window_state':
                    from acma.control import validate
                    validate({'vm_id':VM_ID,'kind':'observe','tool':tool,'arguments':args})
                    return {'pid':7,'window_id':3,'elements':[{'role':'Document','value':'app://workspace'}]}
                if tool=='get_desktop_state':return {'screenshot_png_b64':base64.b64encode(b'\x89PNG\r\n\x1a\nfixture').decode()}
                raise AssertionError(tool)
            def pointer_probe(self,args,source):return {'confirmed':True,'target_identity':prior}
            def window_transition_probe(self,target,candidate):return probe
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory);store.set_mode('running');backend=Backend();worker=Worker(store,backend)
            read=store.submit({'vm_id':VM_ID,'kind':'observe','tool':'get_window_state','arguments':{}})
            store.finish(read,'succeeded',{**TARGET,'observed_at':now(),'window_bounds':{'x':0,'y':0,'width':100,'height':100},
                'elements':[{'role':'Button','label':'open','element_token':'s1:0','frame':{'x':1,'y':1,'w':10,'h':10}}]})
            action=store.submit({'vm_id':VM_ID,'kind':'desktop','tool':'click','arguments':{**TARGET,'element_token':'s1:0','delivery_mode':'foreground'}})
            worker.tick();row=store.get(action)
            self.assertEqual(row['state'],'succeeded');self.assertEqual(backend.clicks,1)
            self.assertEqual(row['result']['original_error'],ERROR)
            self.assertEqual(row['result']['window_transition']['next_target']['window_id'],3)
            self.assertTrue(Path(row['result']['diagnostic_snapshot']['image_path']).is_file())
            self.assertEqual(store.mode(),'running')
