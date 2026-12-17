import test from 'node:test';
import assert from 'node:assert/strict';
import {continuationBody,handoffStatus,pauseRequestPending} from '../src/eventControls.ts';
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

test('handoff receipt distinguishes unclaimed wake, run start, and failed recovery',()=>{
 const handoff={phase:'switch_committed',settled:1,wake_state:'received',target_run_id:null,target_run_state:null};
 assert.equal(handoffStatus(handoff),'等待目标领取');
 assert.equal(handoffStatus({...handoff,wake_state:'claimed'}),'已领取，等待开始');
 assert.equal(handoffStatus({...handoff,wake_state:'expired'}),'目标恢复待核对');
 assert.equal(handoffStatus({...handoff,target_run_id:'run-B',target_run_state:'running'}),'目标已接手');
 assert.equal(handoffStatus({...handoff,target_run_id:'run-B',target_run_state:'needs_review'}),'目标恢复待核对');
});

test('only the matching pause receipt or a verified controller pause settles the pending request',()=>{
 const request={task:'A',run:'A-current'};
 const state={active_task:'A',active_run:'A-current',controller:'running'};
 const route={task_id:'A',active_run:'A-previous',state:'paused_by_user'};
 assert.equal(pauseRequestPending(request,state,route),true);
 assert.equal(pauseRequestPending(request,state,{...route,active_run:'A-current'}),false);
 assert.equal(pauseRequestPending(request,{...state,controller:'paused'},route),false);
 assert.equal(pauseRequestPending(request,{...state,active_task:'B',active_run:'B-current'},route),false);
});
