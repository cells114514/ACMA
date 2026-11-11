import sys
from pathlib import Path
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_desktop_agent import BrowserSearchPolicy,DesktopAgent

TARGET={'pid':1,'window_id':2}


class ReplacementTests(unittest.TestCase):
    def agent(self,initial='old address',fresh=None,fail=None,drift=False,managed=False):
        policy=BrowserSearchPolicy('奇麒麟')
        if managed:
            from acma.task_contract import ModelTaskPolicy
            policy=ModelTaskPolicy({'goal':'奇麒麟','apps':['msedge.exe'],'texts':['奇麒麟'],'files':[],
                'keys':['a','l'],'allow_submit':False,'max_calls':20,'seconds':300,
                'completion':[{'kind':'field_equals','app':'msedge.exe','label':'地址和搜索栏','value':'奇麒麟'}]})
            policy.accept('list_windows',{'app':'msedge.exe'},{'windows':[{'pid':1,'window_id':2,'title':'ACMA Browser Control Test - Edge','app_name':'msedge.exe'}]})
        policy.windows[(1,2)]='ACMA Browser Control Test - Edge'
        policy.accept('bring_to_front',TARGET,{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        def snapshot(value,token):
            return {'window_title':'ACMA Browser Control Test - Edge','elements':[
                {'role':'Edit','enabled':True,'label':'地址和搜索栏','value':value,'element_token':token}]}
        policy.accept('get_window_state',TARGET,snapshot(initial,'initial'))
        class Agent(DesktopAgent):
            def __init__(self):
                super().__init__(None,None,policy,'test',lambda e:None)
                self.value=initial if fresh is None else fresh;self.calls=[];self.reads=0
            def _call_once(self,tool,args,deadline):
                policy.validate(tool,args)
                self.calls.append((tool,args.copy()))
                if tool=='type_text':self.note_text_queued(args,'fake-text')
                if tool==fail:raise RuntimeError('injected failure; no retry')
                if tool=='get_window_state':
                    self.reads+=1
                    if drift and self.reads==1:self.value='human changed value'
                    result=snapshot(self.value,'fresh'+str(self.reads))
                elif tool=='type_text':
                    self.value=args['text'];result={'effect':'unverifiable'}
                    self.note_text_result(args,'unverified')
                else:result={'effect':'unverifiable'}
                policy.accept(tool,args,result)
                return result
        return Agent()

    def args(self,old='old address'):
        return {**TARGET,'element_token':'initial','text':'奇麒麟'}

    def test_replacement_can_repair_pending_insertion_without_appending_or_enter(self):
        a=self.agent();a.pending_input[(1,2)]={'text':'奇麒麟','status':'mismatch'}
        r=a.call('replace_field',self.args(),999)
        self.assertEqual(r['verification']['status'],'confirmed')
        self.assertEqual(a.value,'奇麒麟')
        self.assertEqual(a.current_operation['call_status'],'finished')
        self.assertEqual(a.current_operation['verification'],'confirmed')
        self.assertNotIn('replacement in progress',str(a.focus))
        self.assertEqual(a.focus['control_focus']['status'],'unknown')
        self.assertEqual([t for t,_ in a.calls],['get_window_state','press_key','press_key','type_text','get_window_state'])
        self.assertEqual([args['key'] for t,args in a.calls if t=='press_key'],['l','a'])
        with self.assertRaises(ValueError):a.call('type_text',{**TARGET,'text':'奇麒麟'},999)

    def test_unobservable_edit_focus_does_not_cause_repeated_click_dispatch(self):
        a=self.agent()
        original=a._call_once
        def once(tool,args,deadline,**kw):
            result=original(tool,args,deadline)
            if tool=='click':result['pointer_verification']={'confirmed':True}
            return result
        a._call_once=once
        result=a.call('click',{**TARGET,'element_token':'initial'},999)
        self.assertEqual(result['verification']['status'],'unknown')
        self.assertIsNotNone(a.uncertain_edit_click)
        with self.assertRaisesRegex(ValueError,'previous click was dispatched'):
            a.call('click',{**TARGET,'element_token':'fresh1'},999)
        self.assertEqual(sum(t=='click' for t,_ in a.calls),1)
        a.call('type_text',{**TARGET,'text':a.policy.query},999)
        self.assertIsNone(a.uncertain_edit_click)

    def test_already_correct_is_noop(self):
        a=self.agent(initial='奇麒麟')
        r=a.call('replace_field',self.args('奇麒麟'),999)
        self.assertEqual(r['verification']['status'],'confirmed')
        self.assertFalse(r['execution']['text_dispatch_attempted'])
        self.assertEqual(r['operation']['call_status'],'finished')
        self.assertEqual(r['operation']['text_dispatch_status'],'not_dispatched')
        self.assertEqual(a.pending_input,{})
        self.assertEqual([t for t,_ in a.calls],['get_window_state'])

    def test_old_value_change_does_not_prevent_authorized_overwrite(self):
        a=self.agent(fresh='human changed value')
        r=a.call('replace_field',self.args(),999)
        self.assertEqual(r['verification']['status'],'confirmed')
        self.assertEqual(a.value,a.policy.query)
        self.assertEqual(sum(t=='type_text' for t,_ in a.calls),1)

    def test_changed_initial_read_is_overwritten_and_verified(self):
        a=self.agent(drift=True)
        r=a.call('replace_field',self.args(),999)
        self.assertEqual(r['verification']['status'],'confirmed')
        self.assertTrue(r['execution']['text_dispatch_attempted'])
        self.assertEqual(sum(t=='type_text' for t,_ in a.calls),1)

    def test_failed_input_is_never_retried_and_guard_remains(self):
        a=self.agent(fail='type_text')
        r=a.call('replace_field',self.args(),999)
        self.assertEqual(r['verification']['status'],'unknown')
        self.assertEqual(sum(t=='type_text' for t,_ in a.calls),1)
        self.assertIn((1,2),a.pending_input)
        self.assertEqual(a.current_operation['call_status'],'finished')
        self.assertEqual(a.current_operation['verification'],'unknown')
        self.assertNotIn('replacement in progress',str(a.focus))

    def test_unreadable_old_value_can_be_replaced_and_then_read_back(self):
        a=self.agent(initial=None)
        result=a.call('replace_field',self.args(),999)
        self.assertEqual(result['verification']['status'],'confirmed')
        self.assertEqual(a.value,a.policy.query)
        self.assertEqual(sum(t=='type_text' for t,_ in a.calls),1)

    def test_model_managed_edge_omnibox_uses_keyboard_instead_of_focus_sensitive_click(self):
        a=self.agent(initial=None,managed=True)
        result=a.call('replace_field',self.args(),999)
        self.assertEqual(result['verification']['status'],'confirmed')
        self.assertNotIn('click',[t for t,_ in a.calls])
        self.assertEqual([args['key'] for t,args in a.calls if t=='press_key'],['l','a'])

    def test_invalid_token_is_checked_before_any_dispatch(self):
        a=self.agent();args=self.args();args['element_token']='stale'
        with self.assertRaises(ValueError):a.call('replace_field',args,999)
        self.assertEqual(a.calls,[])


if __name__=='__main__':unittest.main()
