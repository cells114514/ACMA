import sqlite3
import unittest
import test_console as support
from acma.conversation import ConversationStore
from acma.message_links import associate
from acma.workflow_graph import build


def task():
    return {'id':'t','goal':'task','state':'running','milestones':[{'id':'a','title':'step','status':'pending','revision':1}]}


def result(seq,call):
    return {'seq':seq,'kind':'native_tool_result','tool':'click','step_id':'a','value':{'call_id':'run:'+call,'step_id':'a','result':{'effect':'confirmed'}}}


def message(identifier,text,**extra):
    return {'id':identifier,'task_id':'t','role':'assistant','text':text,**extra}


class MessageLinkTests(unittest.TestCase):
    def test_one_response_links_multiple_actions_and_their_own_evidence(self):
        records=[{'seq':1,'kind':'model_response','step_id':'a','value':{'text':'two calls','tool_calls':[{'id':'x'},{'id':'y'}]}},result(2,'x'),result(3,'y')]
        g=associate(build(task(),records,[]),[message('m','two calls',source_event_seq=1)],records,task())
        link=g['message_links'][0]
        self.assertEqual(link['relation'],'event')
        self.assertEqual(set(link['node_ids']),{'decision:2','decision:3','action:2','action:3','evidence:2','evidence:3'})
        for n in g['nodes']:
            if n['id'] in link['node_ids']:self.assertEqual(n['message_ids'],['m'])

    def test_repeated_legacy_text_does_not_guess_by_time(self):
        records=[{'seq':1,'kind':'model_response','value':{'text':'try again','tool_calls':[{'id':'x'}]}},result(2,'x'),
                 {'seq':3,'kind':'model_response','value':{'text':'try again','tool_calls':[{'id':'y'}]}},result(4,'y')]
        g=associate(build(task(),records,[]),[message('old','try again'),message('new','try again',source_event_seq=3)],records,task())
        self.assertEqual(g['message_links'][0],{'message_id':'old','node_ids':['goal'],'relation':'task'})
        self.assertIn('decision:4',g['message_links'][1]['node_ids'])
        self.assertNotIn('decision:2',g['message_links'][1]['node_ids'])

    def test_unique_legacy_response_recovers_exact_origin(self):
        records=[{'seq':1,'kind':'model_response','value':{'text':'unique','tool_calls':[{'id':'x'}]}},result(2,'x')]
        g=associate(build(task(),records,[]),[message('old','unique')],records,task())
        self.assertEqual(g['message_links'][0]['relation'],'event')

    def test_summary_supplement_and_generic_messages_have_explicit_scope(self):
        t=task();t.update(state='verified',result={'summary':'finished'})
        messages=[message('s','finished',link_kind='summary'),message('p','supplement',role='user',step_id='a'),message('g','notice')]
        g=associate(build(t,[],[]),messages,[],t)
        self.assertEqual([(l['node_ids'],l['relation']) for l in g['message_links']],
                         [(['outcome'],'outcome'),(['step:a'],'step'),(['goal'],'task')])

    def test_rejected_plan_is_not_linked_to_some_later_successful_plan(self):
        records=[{'seq':1,'kind':'model_response','value':{'text':'plan','tool_calls':[{'id':'x','name':'create_plan'}]}},
                 {'seq':2,'kind':'native_tool_result','tool':'create_plan','value':{'call_id':'run:x','result':{'error':'invalid'}}},
                 {'seq':9,'kind':'plan_updated','value':{'value':{'revision':1}}}]
        g=associate(build(task(),records,[]),[message('m','plan',source_event_seq=1)],records,task())
        self.assertEqual(g['message_links'][0]['relation'],'task')


class MessageOriginStoreTests(unittest.TestCase):
    setUp=support.LedgerTests.setUp

    def test_origin_persists_and_new_messages_invalidate_graph_cache(self):
        t=self.ledger.create_task('goal')
        seq=self.ledger.event(t,{'kind':'model_response','text':'read','tool_calls':[{'id':'x'}]})
        self.ledger.event(t,{'kind':'native_tool_result','tool':'list_apps','call_id':'run:x','result':{}})
        first=self.ledger.workflow_graph(t)
        identifier=self.ledger.message(t,'assistant','read',source_event_seq=seq,link_kind='model_response')
        row=self.ledger.task_messages(t)[-1]
        self.assertEqual(row['source_event_seq'],seq)
        links=self.ledger.workflow_graph(t)['message_links']
        self.assertGreater(len(links),len(first['message_links']))
        self.assertEqual(next(l for l in links if l['message_id']==identifier)['relation'],'event')
        other=self.ledger.create_task('other')
        with self.assertRaises(ValueError):self.ledger.message(other,'assistant','read',source_event_seq=seq)

    def test_old_message_table_migrates_without_losing_records(self):
        path=self.path/'old';path.mkdir()
        with sqlite3.connect(path/'conversation.sqlite3') as db:
            db.execute('CREATE TABLE messages(id TEXT PRIMARY KEY,task_id TEXT,role TEXT,text TEXT,time TEXT)')
            db.execute("INSERT INTO messages VALUES('old','task','assistant','kept','2026-11-01')")
        db.close()
        ledger=ConversationStore(path)
        self.assertEqual(ledger.messages()[0]['text'],'kept')
        self.assertIsNone(ledger.messages()[0]['source_event_seq'])
