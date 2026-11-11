from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_element_scroll import geometry,scroll_to_element

TARGET={'pid':1,'window_id':2,'element_token':'old:1'}


def state(y,role='Hyperlink'):
    parent={'element_index':0,'role':'Document','label':'page','value':'https://example.test',
            'frame':{'x':0,'y':80,'w':1000,'h':600},'actions':['scroll']}
    e={'element_index':1,'element_token':'fresh:'+str(y),'parent_index':0,'role':role,'label':'target',
       'value':'https://example.test/#target','enabled':True,'frame':{'x':30,'y':y,'w':100,'h':30}}
    return {'window_bounds':{'x':0,'y':0,'width':1000,'height':700},'elements':[parent,e]}


class Fake:
    def __init__(self,states):
        self.states=iter(states);self.reads=0;self.gestures=[];self.events=[]
        self.policy=SimpleNamespace(elements={(1,2):{'old:1':state(2000)['elements'][1]}})
        self.dispatcher=SimpleNamespace(mode=lambda:'running')
        self.current_capture={'capture':'cap','pid':1,'window_id':2}
    def _call_once(self,tool,args,deadline,**kwargs):
        if tool=='get_window_state':self.reads+=1;return next(self.states)
        self.gestures.append((tool,args,kwargs));return {}
    def remember_read(self,*args):self.remembered=args
    def invalidate_references(self):pass
    def emit(self,e):self.events.append(e)


class ElementScrollTests(unittest.TestCase):
    def test_container_clips_browser_chrome(self):
        s=state(50);g=geometry(s,s['elements'][1]);self.assertEqual(g['status'],'outside')
        self.assertEqual(g['viewport_rect'],(0,80,1000,680))
    def test_nested_scroll_container_clipped_by_outer_viewport(self):
        s=state(400);s['elements'][0]['parent_index']=2
        s['elements'].append({'element_index':2,'role':'Pane','actions':['scroll'],'frame':{'x':0,'y':80,'w':1000,'h':200}})
        self.assertEqual(geometry(s,s['elements'][1])['status'],'outside')
    def test_scroll_permission_and_stale_reference(self):
        from acma.p2_desktop_agent import DesktopAgent,BrowserSearchPolicy
        p=BrowserSearchPolicy('test');p.windows[(1,2)]='ACMA Browser Control Test - Edge'
        p.elements[(1,2)]={'old:1':state(2000)['elements'][1]}
        a=DesktopAgent(None,None,p,'unit-scroll',lambda e:None)
        with self.assertRaises(ValueError):a.check_action('scroll_to_element',TARGET)
        p.activated=(1,2);p.activation_time=time.monotonic()
        a.check_action('scroll_to_element',TARGET)
        a.observation={**TARGET,'tokens_valid':False}
        with self.assertRaises(ValueError):a.check_action('scroll_to_element',TARGET)
    def test_visible_is_noop(self):
        a=Fake([state(100)]);r=scroll_to_element(a,TARGET,time.time()+60)
        self.assertEqual(r['status'],'already_in_view');self.assertFalse(a.gestures)
    def test_scrolled_success_independent_read_and_captured_point(self):
        a=Fake([state(2000),state(300)]);r=scroll_to_element(a,TARGET,time.time()+60)
        self.assertEqual(r['status'],'scrolled_into_view');self.assertEqual(a.reads,2)
        self.assertEqual(r['scroll_count'],1)
        self.assertEqual(a.gestures[0][2]['scroll_point']['capture'],'cap')
        self.assertEqual(a.gestures[0][1]['direction'],'down')
    def test_no_progress_never_repeats_unchanged_gesture(self):
        a=Fake([state(2000),state(2000)]);r=scroll_to_element(a,TARGET,time.time()+60)
        self.assertEqual(r['status'],'no_progress');self.assertEqual(len(a.gestures),1)
    def test_target_above_viewport_scrolls_up(self):
        a=Fake([state(-500),state(300)]);r=scroll_to_element(a,TARGET,time.time()+60)
        self.assertEqual(r['status'],'scrolled_into_view')
        self.assertEqual(a.gestures[0][1]['direction'],'up')
    def test_missing_ambiguous_and_bounds_unknown(self):
        s=state(2000);s['elements'].append(dict(s['elements'][1]))
        a=Fake([s]);self.assertEqual(scroll_to_element(a,TARGET,time.time()+60)['status'],'target_lost')
        s=state(2000);s['elements'][1].pop('frame');a=Fake([s])
        self.assertEqual(scroll_to_element(a,TARGET,time.time()+60)['status'],'unknown');self.assertFalse(a.gestures)
    def test_budget_and_pause(self):
        a=Fake([state(2000-i*10) for i in range(7)])
        self.assertEqual(scroll_to_element(a,TARGET,time.time()+60)['status'],'budget_exhausted');self.assertEqual(len(a.gestures),6)
        a=Fake([]);a.dispatcher.mode=lambda:'paused'
        self.assertEqual(scroll_to_element(a,TARGET,time.time()+60)['status'],'stopped');self.assertFalse(a.gestures)
    def test_unknown_delivery_propagates_without_retry(self):
        a=Fake([state(2000)]);original=a._call_once
        def call(tool,args,deadline,**kwargs):
            if tool=='scroll':raise RuntimeError('unknown; no repeat')
            return original(tool,args,deadline,**kwargs)
        a._call_once=call
        with self.assertRaises(RuntimeError):scroll_to_element(a,TARGET,time.time()+60)
        self.assertEqual(a.reads,1)
    def test_editor_bounds_do_not_represent_substring(self):
        s=state(100);e=s['elements'][1];e.update(role='Edit',actions=['scroll']);e.pop('parent_index')
        g=geometry(s,e);self.assertEqual(g['status'],'in_view')
        self.assertEqual(g['scope'],'element_bounds_not_text_substring')
