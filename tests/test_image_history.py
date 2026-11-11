import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import copy
import unittest
from langchain_core.messages import ToolMessage
from acma.image_history import ImageHistory


class HistoryTests(unittest.TestCase):
    def test_images_are_removed_only_on_interval_rollover(self):
        history=ImageHistory(keep=3,interval=8)
        for i in range(10):history.add(str(i),{'source_capture':str(i)},{'type':'image_url','image_url':{'url':'fake-'+str(i)}})
        self.assertEqual(len(history.blocks()),10);self.assertEqual(history.cutoff,0)
        history.add('10',{'source_capture':'10'},{'type':'image_url','image_url':{'url':'fake-10'}})
        self.assertEqual(len(history.blocks()),3);self.assertEqual(history.cutoff,8)
        for i in range(11,18):history.add(str(i),{}, {'type':'image_url','image_url':{'url':str(i)}})
        self.assertEqual(history.cutoff,8)

    def test_prefix_and_checkpoint_messages_stay_unchanged_between_rollovers(self):
        history=ImageHistory();messages=[ToolMessage(content='original evidence',tool_call_id='one')]
        before=copy.deepcopy(messages[0].content)
        history.add('first',{'source_capture':'a'},{'type':'image_url','image_url':{'url':'a'}},'one')
        projected=history.project(messages)[1].content
        history.add('second',{'source_capture':'b'},{'type':'image_url','image_url':{'url':'b'}},'two')
        self.assertEqual(history.project(messages)[1].content,projected)
        self.assertEqual(messages[0].content,before)
        self.assertEqual(history.project(messages)[1].type,'human')

    def test_duplicate_frame_and_new_task_scope(self):
        history=ImageHistory();history.reset_scope('task-a')
        history.add('same',{},{});history.add('same',{}, {})
        self.assertEqual(len(history.frames),1)
        history.reset_scope('task-b');self.assertEqual(history.frames,[])

    def test_sibling_tool_responses_are_not_split_by_images(self):
        history=ImageHistory();history.add('image',{}, {'type':'image_url','image_url':{'url':'a'}},'one')
        messages=[ToolMessage(content='a',tool_call_id='one'),ToolMessage(content='b',tool_call_id='two')]
        self.assertEqual([m.type for m in history.project(messages)],['tool','tool','human'])

    def test_pruned_image_can_be_explicitly_revisited(self):
        history=ImageHistory(keep=1,interval=2)
        for i in range(3):history.add(str(i),{}, {'type':'image_url','image_url':{'url':str(i)}})
        self.assertIsNone(history.by_id['0']['block'])
        history.add('0',{}, {'type':'image_url','image_url':{'url':'0'}})
        self.assertIsNotNone(history.by_id['0']['block'])
