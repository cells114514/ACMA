import io,json,sys,unittest
from pathlib import Path
from unittest.mock import patch,MagicMock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_local_model import LocalChatModel,decision_schema


def context():
    return {'task':{'files':['result.txt'],'window':None,'click_labels':[]},'observation':{'files':{},'elements':[]}}


class LocalModelTests(unittest.TestCase):
    def test_token_count_uses_local_template_and_tokenizer_and_caches(self):
        opener=MagicMock()
        opener.open.side_effect=[io.BytesIO(b'{"prompt":"templated"}'),io.BytesIO(b'{"tokens":[1,2,3]}')]
        with patch('acma.p2_local_model.build_opener',return_value=opener):
            model=LocalChatModel('http://127.0.0.1:12345/v1/chat/completions',input_token_limit=6000)
            self.assertEqual(model.count_prompt_tokens('system',context()),3)
            self.assertEqual(model.count_prompt_tokens('system',context()),3)
        urls=[c.args[0].full_url for c in opener.open.call_args_list]
        self.assertEqual(urls,['http://127.0.0.1:12345/apply-template','http://127.0.0.1:12345/tokenize'])

    def test_token_overflow_stops_before_inference(self):
        model=LocalChatModel('http://127.0.0.1:12345/v1/chat/completions',input_token_limit=6000)
        with patch.object(model,'count_prompt_tokens',return_value=6001), patch('acma.p2_local_model.build_opener') as opener:
            with self.assertRaisesRegex(ValueError,'no inference dispatched'):
                model.decide(context())
        opener.assert_not_called()

    def test_nonlocal_credentialed_or_redirect_style_endpoints_rejected(self):
        for endpoint in ['http://example.com:8000/v1/chat/completions',
                         'https://127.0.0.1:8000/v1/chat/completions',
                         'http://user:password@127.0.0.1:8000/v1/chat/completions',
                         'http://127.0.0.1:8000/v1/chat/completions?key=private',
                         'http://127.0.0.1/v1/chat/completions']:
            with self.assertRaises(ValueError): LocalChatModel(endpoint)

    def test_schema_removes_unavailable_desktop_tools_and_binds_filename(self):
        options=decision_schema(context())['properties']['decision']['anyOf']
        self.assertEqual(len(options),2)
        self.assertEqual(options[1]['properties']['arguments']['properties']['file']['enum'],['result.txt'])

    def test_ambiguous_editor_not_offered_in_schema(self):
        c=context();c['task']['files']=[];c['task']['window']={'pid':1}
        c['observation']['elements']=[{'role':'Edit','label':'editor','enabled':True}]*2
        self.assertEqual(len(decision_schema(c)['properties']['decision']['anyOf']),1)

    def test_readonly_policy_removes_all_action_branches(self):
        c=context();c['task']['allowed_tools']=[]
        self.assertEqual(len(decision_schema(c)['properties']['decision']['anyOf']),1)

    def test_decodes_actual_chat_response_and_preserves_usage(self):
        response={'choices':[{'message':{'content':'{"decision":{"type":"finish"}}'},'finish_reason':'stop'}],
                  'usage':{'prompt_tokens':100,'completion_tokens':10}}
        opener=MagicMock();opener.open.return_value=io.BytesIO(json.dumps(response).encode())
        with patch('acma.p2_local_model.build_opener',return_value=opener):
            model=LocalChatModel('http://127.0.0.1:12345/v1/chat/completions')
            reply=model.decide(context())
        self.assertEqual(reply['decision'],{'type':'finish'})
        self.assertEqual(reply['usage']['prompt_tokens'],100)
        self.assertEqual(reply['usage']['source'],'local_llama_cpp')
        request=opener.open.call_args.args[0];body=json.loads(request.data)
        self.assertEqual(body['response_format']['type'],'json_object')
        self.assertEqual(body['messages'][0]['role'],'system')
        self.assertNotIn('Authorization',request.headers)
        self.assertEqual(opener.open.call_count,1)

    def test_partial_output_and_network_failure_are_not_retried(self):
        opener=MagicMock();opener.open.return_value=io.BytesIO(json.dumps({'choices':[{'finish_reason':'length','message':{'content':'{}'}}]}).encode())
        with patch('acma.p2_local_model.build_opener',return_value=opener):
            with self.assertRaises(ValueError): LocalChatModel('http://127.0.0.1:12345/v1/chat/completions').decide(context())
        self.assertEqual(opener.open.call_count,1)
        opener=MagicMock();opener.open.side_effect=TimeoutError('local inference timeout')
        with patch('acma.p2_local_model.build_opener',return_value=opener):
            with self.assertRaises(TimeoutError): LocalChatModel('http://127.0.0.1:12345/v1/chat/completions').decide(context())
        self.assertEqual(opener.open.call_count,1)


if __name__=='__main__':unittest.main()
