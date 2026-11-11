import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_feedback import ActionResultError
from acma.p2_context import essential_last


class DialogFeedbackTests(unittest.TestCase):
    def test_other_root_is_not_reported_as_matching_window(self):
        result={'effect':'refused','pointer_verification':{'confirmed':False,'reason':'element_identity_evidence_unconfirmed',
                'checks':[{'hit_pid':7,'hit_root':99,'label_matched':None}]}}
        feedback=ActionResultError('test','refused',result,'click',{'pid':7,'window_id':8}).feedback
        self.assertEqual(feedback['refusal']['code'],'target_window_mismatch')
        self.assertEqual(feedback['refusal']['observed_other_windows'],[{'pid':7,'window_id':99}])
        self.assertIn('list_windows',feedback['hint'])
        self.assertFalse(feedback['dispatched'])
        compact=essential_last({'call':{'tool':'replace_field','arguments':{}},'result':{
            'post_readback':{'action_failure':feedback},'verification':{'status':'refused'}}})
        self.assertEqual(compact['result']['post_readback']['action_failure']['refusal']['code'],'target_window_mismatch')

    def test_different_process_is_not_a_same_process_dialog_hint(self):
        result={'pointer_verification':{'reason':'element_identity_evidence_unconfirmed',
                'checks':[{'hit_pid':70,'hit_root':99}]}}
        f=ActionResultError('test','refused',result,'click',{'pid':7,'window_id':8}).feedback
        self.assertNotEqual(f['refusal']['code'],'target_window_mismatch')
        self.assertNotIn('observed_other_windows',f['refusal'])


if __name__=='__main__':unittest.main()
