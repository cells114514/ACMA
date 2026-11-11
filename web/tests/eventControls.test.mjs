import test from 'node:test';
import assert from 'node:assert/strict';
import {continuationBody} from '../src/eventControls.ts';
import {graphBelongsTo,plannedGraph} from '../src/workflow.ts';

test('continuation request carries the selected task version and stable request id',()=>{
 const route={task_id:'A',state:'waiting_continue',version:4};
 assert.deepEqual(continuationBody('A',route,'click-1'),{version:4,request_id:'click-1'});
});
test('a viewed task cannot submit another task continuation metadata',()=>{
 assert.throws(()=>continuationBody('B',{task_id:'A',state:'waiting_continue',version:4},'click'));
 assert.throws(()=>continuationBody('A',undefined,'click'));
});
test('completed, cancelled and reporting tasks do not offer continuation',()=>{
 for(const state of ['completed','cancelled','reporting','running'])assert.throws(()=>continuationBody('A',{task_id:'A',state,version:4},'click'));
 for(const state of ['waiting_continue','needs_review','waiting_event'])assert.equal(continuationBody('A',{task_id:'A',state,version:4},'click').version,4);
});
test('identical local step ids remain scoped to their owning task graph',()=>{
 const task=id=>({id,goal:'test',milestones:[{id:'same',title:'step',status:'pending',revision:1}]});
 const a=plannedGraph(task('A')),b=plannedGraph(task('B'));
 assert.equal(graphBelongsTo(a,'A'),true);assert.equal(graphBelongsTo(b,'A'),false);
 assert.equal(a.nodes.find(n=>n.step_id==='same').task_id,'A');
 assert.equal(graphBelongsTo({...a,nodes:[...a.nodes,b.nodes[1]]},'A'),false);
});
