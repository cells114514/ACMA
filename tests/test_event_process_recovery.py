"""Real process kills and SQLite recovery; no guest/backend/model execution."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.conversation import ConversationStore
from acma.control import Store
from acma.event_runtime import EventRuntime

CHILD=r'''
import json,sys,time
from pathlib import Path
from acma.conversation import ConversationStore
from acma.control import Store,VM_ID
from acma.event_runtime import EventRuntime
from acma.action_identity import bind
root=Path(sys.argv[1]);phase=sys.argv[2]
h=ConversationStore(root/'history');c=Store(root/'control');c.set_mode('running')
rt=EventRuntime(h);rt.acquire('child-owner')
task=rt.receive('local recovery fixture',[],'fixed-source','local recovery fixture')
event=rt.claim('child-owner');data={'task':task,'event':event['id'],'phase':phase}
if phase!='before_begin':
    run=rt.begin(task,event['id'],300);data['run']=run
    plan={'task_id':task,'revision':1,'steps':[{'id':'same','status':'pending'}]}
    bind(c,task,run,plan)
    if phase in {'queued','claimed'}:
        identity={'task_id':task,'run_id':run,'step_id':'same','plan_revision':1,'control_epoch':0,'level':'step'}
        data['action']=c.submit({'vm_id':VM_ID,'kind':'observe','tool':'list_apps','arguments':{},'_acma_identity':identity},task)
        if phase=='claimed':c.claim() # Simulated dispatch boundary only: no backend invoked.
    if phase=='completed':rt.complete(task,run,event['id'],{'state':'answered','verified':False},{'task_id':task},'fixture reply')
(root/'ready.json').write_text(json.dumps(data),encoding='utf-8')
while True:time.sleep(.1)
'''


class EventProcessRecoveryTests(unittest.TestCase):
    def run_phase(self,phase):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')}
            child=subprocess.Popen([sys.executable,'-c',CHILD,str(root),phase],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            try:
                deadline=time.monotonic()+15
                while not (root/'ready.json').exists() and child.poll() is None and time.monotonic()<deadline:time.sleep(.03)
                self.assertTrue((root/'ready.json').exists(),(child.stderr.read().decode(errors='replace') if child.poll() is not None else 'child did not become ready'))
                data=json.loads((root/'ready.json').read_text(encoding='utf-8'))
                child.kill();child.wait(timeout=5)
                h=ConversationStore(root/'history');control=Store(root/'control');rt=EventRuntime(h)
                rt.acquire('parent-owner');control.recover();rt.recover(control)
                if phase=='before_begin':self.assertEqual(rt.claim('parent-owner')['id'],data['event'])
                elif phase=='completed':
                    self.assertIsNone(rt.claim('parent-owner'));self.assertEqual(rt.route(data['task'])['state'],'answered')
                    self.assertEqual(len([m for m in h.task_messages(data['task']) if m['role']=='assistant']),1)
                else:
                    self.assertIsNone(rt.claim('parent-owner'));self.assertEqual(rt.route(data['task'])['state'],'needs_review')
                    self.assertIsNone(control.claim())
                    if phase in {'queued','claimed'}:
                        row=control.get(data['action']);self.assertEqual(row['identity']['run_id'],data['run'])
                        self.assertEqual(row['state'],'cancelled' if phase=='queued' else 'unknown')
            finally:
                if child.poll() is None:child.kill();child.wait(timeout=5)
                if child.stderr:child.stderr.close()

    def test_kill_after_event_claim_before_run(self):self.run_phase('before_begin')
    def test_kill_after_run_started(self):self.run_phase('begun')
    def test_kill_after_action_queued(self):self.run_phase('queued')
    def test_kill_after_simulated_dispatch_claim(self):self.run_phase('claimed')
    def test_kill_after_reply_and_ack_commit(self):self.run_phase('completed')
