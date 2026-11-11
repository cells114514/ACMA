import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.task_contract import ModelTaskPolicy,TOOLS,validate_contract
from acma.p2_desktop_agent import DesktopAgent,tool_definitions
from acma.model_session import schema
from acma.p2_deepseek_model import validate_json
from test_model_session import contract,reply


class OpenToolsTests(unittest.TestCase):
    def test_omitted_tool_list_prepares_with_every_registered_tool(self):
        c=contract();c.pop('tools')
        validate_json({'decision':reply('prepare_task',c)['decision']},schema([],True))
        p=ModelTaskPolicy(c)
        agent=DesktopAgent(None,None,p,'open-tools',lambda e:None)
        names={t['name'] for t in agent.available_tools()}
        self.assertEqual(names,{t['name'] for t in tool_definitions()}-{'set_value'})
        self.assertIn('scroll_to_element',names)
        self.assertIn('visual_answer',names)
        p.validate('health_report',{})

    def test_legacy_tool_list_neither_restricts_nor_introduces_tools(self):
        c=contract();c['tools']=['list_apps','set_value','shell']
        p=ModelTaskPolicy(c)
        self.assertEqual(p.allowed_tools,set(TOOLS))
        p.validate('health_report',{})
        for name in ['set_value','shell']:
            with self.assertRaises(ValueError):p.validate(name,{})

    def test_full_tool_access_does_not_authorize_unobserved_input_or_files(self):
        p=ModelTaskPolicy(contract())
        with self.assertRaises(ValueError):p.validate('click',{'pid':1,'window_id':2,'element_token':'fake'})
        with self.assertRaises(ValueError):validate_contract({**contract(),'files':['../escape.txt']})


if __name__=='__main__':unittest.main()
