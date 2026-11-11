import unittest
import test_console as support
from test_p3 import plan
from test_model_session import FakeDispatcher
from unittest.mock import Mock
from acma.control import Store,Worker,VM_ID,validate,now
from acma.desktop_inputs import driver_call,key_arguments


class DesktopInputTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp
    bridge=support.LedgerTests.bridge

    def test_public_win_and_hotkey_are_windowless(self):
        b=self.bridge();b.engine.dispatcher=FakeDispatcher(b.control)
        b.call('plan','create_plan',plan())
        for index,(name,args) in enumerate([('press_key',{'key':'win','modifiers':[]}),('hotkey',{'keys':['win','d']})]):
            result=b.call('key'+str(index),name,args)
            self.assertIn('action_id',result)
            spec=b.control.get(result['action_id'])['spec']
            self.assertEqual(spec['tool'],'desktop_input')
            self.assertEqual(spec['arguments']['action'],'key')
            self.assertNotIn('pid',spec['arguments']);self.assertNotIn('window_id',spec['arguments'])
        self.assertFalse(any(s['tool']=='bring_to_front' for s in b.engine.dispatcher.calls))

    def test_legacy_target_is_ignored_for_public_shortcuts(self):
        self.assertEqual(key_arguments('press_key',{'pid':99,'window_id':100,'key':'escape','modifiers':[]}),
                         {'action':'key','key':'escape','modifiers':[]})

    def test_worker_global_input_never_activates_or_hit_checks_window(self):
        store=Store(self.path/'worker');store.set_mode('running')
        backend=Mock();backend.desktop_input.return_value={'effect':'unverifiable'}
        worker=Worker(store,backend)
        spec={'vm_id':VM_ID,'kind':'desktop','tool':'desktop_input','arguments':{'action':'key','key':'win','modifiers':[]}}
        validate(spec)
        state,result=worker.execute('action',spec)
        self.assertEqual(state,'unverified');self.assertFalse(result['dispatch']['window_activation'])
        backend.cua.assert_not_called();backend.pointer_probe.assert_not_called()

    def test_text_insertion_remains_bound_and_requires_activation(self):
        b=self.bridge();b.call('plan','create_plan',plan())
        for args in [{'text':'test'},{'pid':1,'window_id':2,'text':'test'}]:
            self.assertIn('error',b.call('type'+str(len(args)),'type_text',args))
        with self.assertRaises(ValueError):
            validate({'vm_id':VM_ID,'kind':'desktop','tool':'type_text','arguments':{'scope':'desktop','text':'test'}})
        with self.assertRaises(ValueError):
            validate({'vm_id':VM_ID,'kind':'desktop','tool':'desktop_input','arguments':{'action':'key','key':'a','modifiers':[],'text':'test'}})

    def test_mouse_native_routes_clicks_wheel_and_drag_without_target(self):
        for action,tool in [('click','click'),('double_click','click'),('right_click','click'),('move','move_cursor')]:
            name,args=driver_call({'action':action,'x':10,'y':20})
            self.assertEqual(name,tool);self.assertEqual(args['scope'],'desktop');self.assertNotIn('pid',args)
            if action=='right_click':self.assertEqual(args['button'],'right')
            if action=='double_click':self.assertEqual(args['count'],2)
        tool,args=driver_call({'action':'scroll','x':1,'y':2,'direction':'down','amount':3})
        self.assertEqual(tool,'scroll');self.assertEqual(args['by'],'line')
        tool,args=driver_call({'action':'drag','from_x':1,'from_y':2,'to_x':3,'to_y':4,'duration_ms':600})
        self.assertEqual(tool,'drag');self.assertNotIn('window_id',args)

    def test_mouse_requires_desktop_capture_and_bounded_points(self):
        s=Store(self.path/'mouse');s.set_mode('running')
        capture=s.submit({'vm_id':VM_ID,'kind':'observe','tool':'get_desktop_state','arguments':{}},'t')
        s.finish(capture,'succeeded',{'capture_id':'cap','width':100,'height':80,'observed_at':now()})
        spec={'vm_id':VM_ID,'kind':'desktop','tool':'desktop_input','capture':capture,'arguments':{'action':'click','x':10,'y':20}}
        validate(spec);s.check_capture(spec)
        spec['arguments']['x']=100
        with self.assertRaises(ValueError):s.check_capture(spec)
        spec['arguments']['x']=10
        s.finish(capture,'succeeded',{'capture_id':'cap','width':100,'height':80,'observed_at':'2020-01-01T00:00:00+00:00'})
        with self.assertRaises(ValueError):s.check_capture(spec)

    def test_unknown_and_paused_still_block_global_input(self):
        b=self.bridge();b.engine.dispatcher=FakeDispatcher(b.control);b.call('plan','create_plan',plan())
        b.control.set_mode('paused')
        self.assertIn('error',b.call('key','press_key',{'key':'win','modifiers':[]}))
        self.assertEqual(len(b.engine.dispatcher.calls),0)

    def test_agent_desktop_mouse_needs_no_window_inventory_or_activation(self):
        import time
        b=self.bridge();b.engine.dispatcher=FakeDispatcher(b.control);b.call('plan','create_plan',plan())
        capture=b.control.submit({'vm_id':VM_ID,'kind':'observe','tool':'get_desktop_state','arguments':{}},b.task_id)
        b.control.finish(capture,'succeeded',{'capture_id':'cap','width':100,'height':80,'observed_at':now()})
        agent=b.engine.agent
        agent.capture_records[capture]={'kind':'desktop','width':100,'height':80,'time':time.monotonic()}
        agent.current_capture={'capture':capture}
        result=b.call('mouse','desktop_mouse',{'action':'right_click','capture':capture,'coordinate_space':'screenshot_pixels','x':50,'y':40})
        self.assertIn('action_id',result)
        spec=b.control.get(result['action_id'])['spec']
        self.assertEqual(spec['arguments'],{'action':'right_click','x':50,'y':40})
        self.assertFalse(any(s['tool']=='bring_to_front' for s in b.engine.dispatcher.calls))
        self.assertIn('error',b.call('safe','right_click',{'x':50,'y':40}))
