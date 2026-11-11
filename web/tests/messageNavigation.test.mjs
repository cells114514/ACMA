import test from 'node:test';
import assert from 'node:assert/strict';
import {messageTargets} from '../src/messageNavigation.ts';
const n=(id,kind,event_seq)=>({id,kind,event_seq,title:id,status:'confirmed',step_id:null,summary:'',revision:1,artifact_ids:[]});
const g={task_id:'task',nodes:[n('goal','goal'),n('decision:1','decision',1),n('attempt:2','attempt',2),n('action:2','action',2)],edges:[],step_count:0,operation_count:1,
 message_links:[{message_id:'m',node_ids:['decision:1','attempt:2','action:2','action:2'],relation:'event'}]};
test('message jump preserves all visible linked nodes and skips folded helper nodes',()=>{
 assert.deepEqual(messageTargets(g,'m'),{node_ids:['decision:1','action:2'],relation:'event'});
});
test('missing or no-longer-visible provenance explicitly targets the task',()=>{
 assert.deepEqual(messageTargets(g,'old'),{node_ids:['goal'],relation:'task'});
 assert.deepEqual(messageTargets({...g,message_links:[{message_id:'m',node_ids:['removed'],relation:'event'}]},'m'),{node_ids:['goal'],relation:'task'});
});
