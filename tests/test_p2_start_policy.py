import sys
from pathlib import Path
import time
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_start_policy import StartMenuPolicy,layout


def state(store_x=100,store_y=100):
    return {'pid':1,'window_id':2,'window_bounds':{'x':0,'y':0,'width':800,'height':700},'screenshot_width':800,'screenshot_height':700,
            'elements':[{'role':'ListItem','label':'Microsoft Store','enabled':True,'frame':{'x':store_x,'y':store_y,'w':100,'h':100}},
                        {'role':'ListItem','label':'照片','enabled':True,'frame':{'x':300,'y':100,'w':100,'h':100}}]}


class StartPolicyTests(unittest.TestCase):
    def policy(self):
        p=StartMenuPolicy();p.windows[(1,2)]='Start';p.menu_windows.add((1,2));p.activated=(1,2);p.activation_time=time.monotonic();p.states[(1,2)]=state()
        return p
    def test_layout_requires_immediate_right_same_row(self):
        self.assertFalse(layout(state())['confirmed'])
        self.assertTrue(layout(state(408))['confirmed'])
        self.assertFalse(layout(state(408,300))['confirmed'])
        self.assertFalse(layout(state(650))['confirmed'])
    def test_drag_source_and_destination_limited(self):
        p=self.policy();a={'pid':1,'window_id':2,'capture':'cap','coordinate_space':'screenshot_pixels','from_x':150,'from_y':150,'to_x':450,'to_y':150,'duration_ms':1000}
        p.validate('drag',a)
        for change in ({'from_x':500},{'to_x':100},{'to_y':500}):
            with self.assertRaises(ValueError):p.validate('drag',{**a,**change})
        p.drag_count=2
        with self.assertRaises(ValueError):p.validate('drag',a)
    def test_no_click_text_or_commands(self):
        p=self.policy()
        for tool in ('click','type_text','run_command','launch_app'):
            with self.assertRaises(ValueError):p.validate(tool,{})
    def test_only_shell_ctrl_escape(self):
        p=self.policy();p.shell_windows.add((1,2))
        p.validate('press_key',{'pid':1,'window_id':2,'key':'escape','modifiers':['ctrl']})
        with self.assertRaises(ValueError):p.validate('press_key',{'pid':1,'window_id':2,'key':'delete','modifiers':[]})
    def test_observed_process_scope(self):
        p=StartMenuPolicy();p.accept('list_windows',{}, {'windows':[{'pid':1,'window_id':2,'app_name':'StartMenuExperienceHost.exe','title':'Start'}, {'pid':3,'window_id':4,'app_name':'other.exe','title':'Other'}]})
        self.assertIn((1,2),p.menu_windows);self.assertNotIn((3,4),p.windows)
    def test_existing_menu_blocks_explorer_refocus(self):
        p=self.policy();p.shell_windows.add((3,4));p.windows[(3,4)]='Explorer'
        with self.assertRaises(ValueError):p.validate('bring_to_front',{'pid':3,'window_id':4})
    def test_start_key_readback_enumerates_new_window(self):
        from unittest.mock import patch
        from acma.p2_desktop_agent import DesktopAgent
        p=self.policy();a=DesktopAgent(None,None,p,'unit',lambda e:None)
        replies=[{'effect':'unverifiable'},{'windows':[{'pid':1,'window_id':2,'app_name':'StartMenuExperienceHost.exe','title':'启动'}]}]
        with patch.object(a,'_call_once',side_effect=replies) as calls:
            result=a.perform_capability('press_key',{'pid':3,'window_id':4,'key':'escape','modifiers':['ctrl']},time.time()+30)
        self.assertEqual([c.args[0] for c in calls.call_args_list],['press_key','list_windows'])
        self.assertEqual(result['verification']['status'],'confirmed')
