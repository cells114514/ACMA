import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_desktop_agent import BrowserSearchPolicy,DesktopAgent

TARGET={'pid':1,'window_id':2}


class Dispatcher:
    def __init__(self):self.specs=[];self.counter=0
    def mode(self):return 'running'
    def submit(self,spec,session):self.specs.append(copy.deepcopy(spec));return str(len(self.specs)-1)
    def wait(self,identifier,deadline):
        spec=self.specs[int(identifier)];tool=spec['tool']
        if tool=='get_window_state':
            self.counter+=1
            result={**TARGET,'snapshot_id':str(self.counter),'window_title':'ACMA Browser Control Test - Edge','elements':[
                {'role':'Edit','label':'地址和搜索栏','enabled':True,'value':'old','element_token':'token'+str(self.counter)},
                {'role':'Document','value':'https://www.bing.com/search?q=q'},
                {'role':'Hyperlink','label':'q result'}]}
        elif tool=='list_windows':result={'windows':[{**TARGET,'app_name':'msedge.exe','title':'ACMA Browser Control Test - Edge'}]}
        elif tool=='bring_to_front':result={'landed_on_target':True,'now_fg_hwnd':'0x2'}
        else:raise AssertionError('unexpected tool '+tool)
        return {'state':'succeeded','result':result}


class ReadbackReuseTests(unittest.TestCase):
    def agent(self):
        p=BrowserSearchPolicy('q');p.windows[(1,2)]='ACMA Browser Control Test - Edge'
        d=Dispatcher();events=[]
        return DesktopAgent(None,d,p,'test',events.append),d,events

    def test_recent_read_reused_with_age_without_guest_dispatch_or_age_reset(self):
        a,d,events=self.agent()
        with patch('acma.p2_desktop_agent.time.monotonic',return_value=100):first=a.call('get_window_state',TARGET,999)
        with patch('acma.p2_desktop_agent.time.monotonic',return_value=102):second=a.call('get_window_state',TARGET,999)
        self.assertEqual(len(d.specs),1)
        self.assertEqual(second['snapshot_id'],first['snapshot_id'])
        self.assertEqual(second['readback_source'],'cached_observation')
        self.assertEqual(second['readback_age_seconds'],2)
        with patch('acma.p2_desktop_agent.time.monotonic',return_value=105.1):third=a.call('get_window_state',TARGET,999)
        self.assertEqual(len(d.specs),2)
        self.assertNotEqual(third['snapshot_id'],first['snapshot_id'])

    def test_force_refresh_bypasses_cache_and_is_not_sent_to_driver(self):
        a,d,_=self.agent();a.call('get_window_state',TARGET,999)
        a.call('get_window_state',{**TARGET,'force_refresh':True},999)
        self.assertEqual(len(d.specs),2)
        self.assertNotIn('force_refresh',d.specs[-1]['arguments'])

    def test_inventory_scope_and_force_refresh(self):
        a,d,_=self.agent();a.call('list_windows',{'app':'msedge'},999)
        cached=a.call('list_windows',{'app':'msedge.exe'},999)
        self.assertEqual(cached['readback_source'],'cached_observation')
        self.assertEqual(len(d.specs),1)
        a.call('list_windows',{'app':'','force_refresh':True},999)
        self.assertEqual(len(d.specs),2)

    def test_input_invalidates_old_readback(self):
        a,d,_=self.agent();a.call('get_window_state',TARGET,999)
        a.call('bring_to_front',TARGET,999)
        a.call('get_window_state',TARGET,999)
        self.assertEqual([s['tool'] for s in d.specs],['get_window_state','bring_to_front','get_window_state'])

    def test_finish_always_independently_refreshes(self):
        class Model:
            def complete(self,*args):return {'decision':{'tool':'finish','arguments':{}}}
        a,d,_=self.agent();a.model=Model();a.call('get_window_state',TARGET,999)
        result=a.run('verify results')
        self.assertTrue(result['verified'])
        self.assertEqual([s['tool'] for s in d.specs],['get_window_state','get_window_state'])

    def test_optional_refresh_flag_is_strictly_boolean(self):
        a,d,_=self.agent()
        with self.assertRaises(ValueError):a.call('get_window_state',{**TARGET,'force_refresh':'yes'},999)
        self.assertEqual(d.specs,[])

    def test_default_activation_lasts_300_seconds_and_is_disclosed(self):
        p=BrowserSearchPolicy('q');p.windows[(1,2)]='ACMA Browser Control Test - Edge'
        with patch('acma.p2_desktop_agent.time.monotonic',return_value=100):
            p.accept('bring_to_front',TARGET,{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        with patch('acma.p2_desktop_agent.time.monotonic',return_value=145):
            p.validate('type_text',{**TARGET,'text':'q'})
            self.assertEqual(p.describe()['activation']['remaining_seconds'],255)
        with patch('acma.p2_desktop_agent.time.monotonic',return_value=401):
            with self.assertRaises(ValueError):p.validate('type_text',{**TARGET,'text':'q'})
        self.assertEqual(p.activation_seconds,300)


if __name__=='__main__':unittest.main()
