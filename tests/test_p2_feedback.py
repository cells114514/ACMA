import sys
from pathlib import Path
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_desktop_agent import BrowserSearchPolicy, DesktopAgent
from acma.p2_feedback import verify_action
from acma.p2_context import summarize

TARGET={'pid':1,'window_id':2}


def state(value='奇麒麟'):
    return {'pid':1,'window_id':2,'window_title':'ACMA Browser Control Test - Edge',
            'elements':[{'role':'Edit','enabled':True,'label':'地址和搜索栏','value':value,'element_token':'new'}]}


def focus(length=3):
    return {'window_foreground':{'status':'known','is_target':True},
            'control_focus':{'status':'known','label_status':'known','label':'地址和搜索栏'},
            'selection':{'status':'known','start':0,'end':length,'length':length}}


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.policy=BrowserSearchPolicy('奇麒麟')
        self.policy.windows[(1,2)]='ACMA Browser Control Test - Edge'
        self.policy.accept('bring_to_front',TARGET,{'landed_on_target':True,'now_fg_hwnd':'0x2'})

    def test_click_verifies_focus_without_requiring_value_change(self):
        v=verify_action('click',TARGET,self.policy,state('unchanged'),focus(),{'role':'Edit','label':'地址和搜索栏'})
        self.assertEqual(v['status'],'confirmed')
        self.assertEqual(verify_action('click',TARGET,self.policy,state(),{}, {'role':'Edit','label':'地址和搜索栏'})['status'],'unknown')

    def test_delivered_text_requires_exact_independent_value(self):
        for value,expected in [('奇麒麟','confirmed'),('奇麒麟奇麒麟','mismatch'),(None,'unknown')]:
            v=verify_action('type_text',{'text':'奇麒麟'},self.policy,state(value))
            self.assertEqual(v['status'],expected)

    def test_select_all_requires_focus_and_observed_selection(self):
        args={**TARGET,'key':'a','modifiers':['ctrl']}
        self.assertEqual(verify_action('press_key',args,self.policy,state(),focus())['status'],'confirmed')
        self.assertEqual(verify_action('press_key',args,self.policy,state(),focus(0))['status'],'mismatch')
        self.assertEqual(verify_action('press_key',args,self.policy,state(),{})['status'],'unknown')

    def agent(self,fail_readback=False,selection_length=3):
        policy=self.policy
        class Fake(DesktopAgent):
            def __init__(self):
                super().__init__(None,None,policy,'test',lambda e:None)
                self.calls=[]
            def _call_once(self,tool,args,deadline):
                self.calls.append(tool)
                if tool=='type_text':
                    self.note_text_queued(args,'fake-text')
                    self.note_text_result(args,'unverified')
                if tool=='get_window_state':
                    if fail_readback:raise RuntimeError('readback unavailable')
                    result=state();self.policy.accept(tool,args,result);return result
                if tool=='get_focus_state':return focus(selection_length)
                return {'effect':'unverifiable','hint':'Read before typing again'}
        return Fake()

    def test_auto_readback_and_duplicate_write_block(self):
        agent=self.agent()
        result=agent.call('type_text',{**TARGET,'text':'奇麒麟'},999)
        self.assertEqual(agent.calls,['type_text','get_window_state'])
        self.assertEqual(result['verification']['status'],'confirmed')
        self.assertEqual(result['operation']['call_status'],'finished')
        self.assertEqual(result['operation']['text_dispatch_status'],'returned')
        self.assertEqual(agent.pending_input[(1,2)]['status'],'confirmed')
        self.assertNotIn('in progress',str(agent.focus))
        self.assertTrue(agent.observation['fresh'])
        self.assertIn('execution',result)
        with self.assertRaisesRegex(ValueError,'Repeated text'):agent.call('type_text',{**TARGET,'text':'奇麒麟'},999)
        self.assertEqual(agent.calls,['type_text','get_window_state'])

    def test_disabled_focus_probe_never_dispatches(self):
        agent=self.agent()
        result=agent.call('get_focus_state',TARGET,999)
        self.assertFalse(result['available'])
        self.assertFalse(result['observed'])
        self.assertEqual(agent.calls,[])

    def test_failed_readback_never_resends_and_keeps_write_guard(self):
        agent=self.agent(fail_readback=True)
        result=agent.call('type_text',{**TARGET,'text':'奇麒麟'},999)
        self.assertEqual(result['verification']['status'],'unknown')
        with self.assertRaises(ValueError):agent.call('type_text',{**TARGET,'text':'奇麒麟'},999)
        self.assertEqual(agent.calls.count('type_text'),1)

    def test_unknown_select_all_does_not_unlock_repeated_input(self):
        agent=self.agent(selection_length=0)
        agent.pending_input[(1,2)]={'text':'奇麒麟','status':'unknown'}
        agent.call('press_key',{**TARGET,'key':'a','modifiers':['ctrl']},999)
        self.assertIn((1,2),agent.pending_input)

    def test_warning_and_verification_survive_context_compaction(self):
        raw={'effect':'unverifiable','hint':'Read before typing again; duplication risk',
             'verification':{'status':'unknown','reason':'provider unavailable'},
             'post_readback':{'field_value':None}}
        compact=summarize({'call':{'tool':'type_text','arguments':{'text':'奇麒麟'}},'result':raw})['result']
        self.assertEqual(compact,raw)


if __name__=='__main__':unittest.main()
