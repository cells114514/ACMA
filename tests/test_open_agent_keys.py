import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.model_session import schema
from acma.task_contract import ModelTaskPolicy
from acma.p2_deepseek_model import validate_json
import test_model_session as support


class OpenKeyTests(unittest.TestCase):
    def policy(self,allow_submit=False):
        c=support.contract();c.pop('keys');c.update(apps=['msedge.exe'],allow_submit=allow_submit)
        validate_json({'decision':support.reply('prepare_task',c)['decision']},schema([],True))
        p=ModelTaskPolicy(c)
        p.accept('list_windows',{'app':'msedge.exe'},{'windows':[{'pid':1,'window_id':2,'app_name':'msedge.exe','title':'Edge'}]})
        p.accept('bring_to_front',{'pid':1,'window_id':2},{'landed_on_target':True,'now_fg_hwnd':'0x2'})
        return p

    def test_shortcuts_digits_and_function_keys_do_not_require_task_declarations(self):
        p=self.policy()
        for key,mods in [('l',['ctrl']),('a',['ctrl']),('s',['ctrl','shift']),('f5',[]),('2',[])]:
            p.validate('press_key',{'pid':1,'window_id':2,'key':key,'modifiers':mods})
        p.validate('hotkey',{'pid':1,'window_id':2,'keys':['ctrl','shift','s']})
        self.assertEqual(p.contract['keys'],[])

    def test_submit_authorization_and_text_window_boundaries_remain(self):
        p=self.policy()
        with self.assertRaisesRegex(ValueError,'Enter submission'):
            p.validate('press_key',{'pid':1,'window_id':2,'key':'enter','modifiers':[]})
        p.validate('press_key',{'key':'l','modifiers':['ctrl']})
        with self.assertRaises(ValueError):
            p.validate('type_text',{'pid':99,'window_id':99,'text':'test'})
        self.policy(True).validate('press_key',{'pid':1,'window_id':2,'key':'enter','modifiers':[]})

    def test_legacy_key_list_does_not_restrict_or_change_new_contract(self):
        c=support.contract();c['keys']=['ctrl+s','f5','2']
        p=ModelTaskPolicy(c)
        self.assertEqual(p.contract['keys'],[])
        self.assertIn('no per-task key allowlist',p.describe()['key_selection'])


if __name__=='__main__':unittest.main()
