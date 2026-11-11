import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_element_search import search_snapshot
from acma.p2_desktop_agent import DesktopAgent,BrowserSearchPolicy
from acma.p2_context import essential_last

TARGET={'pid':1,'window_id':2}


class ElementSearchTests(unittest.TestCase):
    def state(self):
        return {'snapshot_id':'fresh','elements_complete':True,'truncated':False,
                'window_bounds':{'x':0,'y':0,'width':1000,'height':700},
                'elements':[{'role':'Text','label':'unrelated '+str(i),'element_index':i} for i in range(1200)]+[
                    {'role':'Button','label':'在页面上查找','element_index':1200,'enabled':True},
                    {'role':'Edit','label':'在页面上查找','element_index':1201,'element_token':'fresh:1201','enabled':True,
                     'frame':{'x':542,'y':84,'w':160,'h':32}}]}

    def test_late_match_role_exact_and_no_unrelated_payload(self):
        r=search_snapshot(self.state(),{**TARGET,'query':'在页面上查找','role':'Edit','match':'exact'})
        self.assertTrue(r['search_complete']);self.assertEqual(r['matched_count'],1)
        self.assertEqual(r['matches'][0]['element_token'],'fresh:1201')
        self.assertTrue(r['matches'][0]['viewport_intersection'])
        self.assertNotIn('unrelated',json.dumps(r))

    def test_incomplete_is_not_not_found_and_return_limit_is_separate(self):
        s=self.state();s.update(truncated=True,elements_complete=False,truncation_reason='node_budget')
        r=search_snapshot(s,{**TARGET,'query':'absent'})
        self.assertEqual(r['status'],'incomplete');self.assertFalse(r['search_complete'])
        r=search_snapshot(self.state(),{**TARGET,'query':'查找','max_results':1})
        self.assertTrue(r['search_complete']);self.assertTrue(r['output_truncated']);self.assertEqual(r['matched_count'],2)
        self.assertEqual(search_snapshot(self.state(),{**TARGET,'query':'absent'})['status'],'not_found')

    def test_fields_scopes_casefold_and_parent_context(self):
        s=self.state();s['elements']=[{'role':'Document','label':'Page','element_index':0},
            {'role':'Edit','automation_id':'SearchBox','element_index':1,'parent_index':0,'in_web_content':True}]
        args={**TARGET,'query':'searchbox','fields':['automation_id']}
        r=search_snapshot(s,{**args,'scope':'web'})
        self.assertEqual(r['matches'][0]['context'][0]['label'],'Page')
        self.assertEqual(search_snapshot(s,{**args,'scope':'browser'})['matched_count'],0)
        self.assertEqual(r['matches'][0]['viewport_intersection'],'unknown')

    def test_payload_clipping_and_byte_limit(self):
        s=self.state();s['elements']=[{'role':'Text','label':'x'*5000,'value':'x'*5000,'element_index':i} for i in range(100)]
        r=search_snapshot(s,{**TARGET,'query':'x','max_results':20})
        self.assertTrue(r['text_clipped']);self.assertTrue(r['output_truncated'])
        self.assertLessEqual(len(json.dumps(r,ensure_ascii=False).encode()),12000)

    def agent(self):
        p=BrowserSearchPolicy('test');p.windows[(1,2)]='ACMA Browser Control Test - Edge'
        return DesktopAgent(None,None,p,'search-unit',lambda e:None)

    def test_permissions_blank_and_unobserved_target(self):
        a=self.agent()
        for args in ({**TARGET,'query':' '},{**TARGET,'query':'x','fields':[]},{'pid':1,'window_id':3,'query':'x'}):
            with self.assertRaises(ValueError):a.check_action('find_elements',args)
        a.check_action('find_elements',{**TARGET,'query':'查找'})

    def test_fixture_read_does_not_require_activation(self):
        from acma.p2_fixture_policy import FixturePolicy
        p=FixturePolicy();p.observed_windows[(1,2)]='existing observed window'
        a=DesktopAgent(None,None,p,'read-unit',lambda e:None)
        a.check_action('find_elements',{**TARGET,'query':'查找'})

    def test_agent_integrates_new_tokens_without_poisoning_window_cache(self):
        a=self.agent();state=self.state()
        with patch.object(a,'_call_once',return_value=state) as read:
            r=a.call('find_elements',{**TARGET,'query':'在页面上查找','role':'Edit'},time.time()+30)
        self.assertEqual(read.call_args.kwargs,{'search_collection':True})
        self.assertTrue(a.observation['search_filtered']);self.assertIsNone(a.window_cache)
        self.assertEqual(len(a.observation['elements']),1)
        self.assertIn('fresh:1201',a.policy.elements[(1,2)])
        summary=essential_last({'call':{'tool':'find_elements','arguments':TARGET},'result':r})
        self.assertTrue(summary['result']['search_complete'])
        self.assertNotIn('element_token',summary['result']['matches'][0])
        a.invalidate_references()
        with self.assertRaises(ValueError):a.check_action('click',{**TARGET,'element_token':'fresh:1201'})
