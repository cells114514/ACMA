import test from 'node:test';
import assert from 'node:assert/strict';
import {stepColumns} from '../src/workflow.ts';

const item=(id,kind,step_id=null,event_seq=undefined)=>({
 id,kind,title:id,step_id,event_seq,status:'recorded',revision:1,summary:'',artifact_ids:[]
});
test('all columns keep retries, revisits, evidence and unassigned actions without collisions',()=>{
 const nodes=[item('goal','goal'),item('s1','milestone','a'),item('s2','milestone','b'),
  item('pending','milestone','c'),item('unassigned','milestone'),
  item('last','action','a',12),item('attempt:6','attempt','a',6),
  {...item('evidence','evidence','a',6),artifact_ids:['screen']},
  {...item('refused','action','a',6),status:'refused'},
  item('read','observation','b',7),item('orphan','action',null,8),item('decision','decision','a',5)];
 const graph={nodes,edges:[]};
 const view=stepColumns(graph);
 assert.deepEqual(new Set(view.nodes.map(n=>n.id)),new Set(nodes.map(n=>n.id)));
 const byId=new Map(view.nodes.map(n=>[n.id,n]));
 assert.deepEqual(view.heads.map(h=>h.count),[0,2,1,0,1]);
 assert.equal(byId.get('orphan').position.x,byId.get('unassigned').position.x);
 const col=view.nodes.filter(n=>n.step_id==='a');
 assert.deepEqual(col.map(n=>n.id),['s1','decision','attempt:6','refused','evidence','last']);
 assert.ok(col.every(n=>n.position.x===col[0].position.x));
 assert.ok(col.slice(1).every((n,i)=>n.position.y>col[i].position.y+col[i].height));
 assert.ok(byId.get('s2').position.x>col[0].position.x);
 assert.equal(byId.get('refused').status,'refused');
});
test('QQ stages expand the action ledger and count only distinct actions',()=>{
 const graph={task_id:'task',nodes:[item('goal','goal'),item('qq:0','observation'),item('qq:1','assessment')],edges:[{source:'qq:0',target:'goal',kind:'evidence'}]};
 const actions=Array.from({length:201},(_,i)=>({action_id:'id'+i,state:'succeeded',label:'read',seconds:.1}));
 const view=stepColumns(graph,{stages:[{actions},{actions:[actions[0]]}]});
 assert.equal(view.nodes.length,204);
 assert.equal(view.heads[0].count,201);
 assert.equal(view.nodes.at(201).action_id,'id200');
 assert.equal(view.nodes.at(201).task_id,'task');
});
test('no operation count limit in the full graph',()=>{
 const ops=Array.from({length:205},(_,i)=>item('a'+i,'action','a',i));
 const view=stepColumns({nodes:[item('s','milestone','a'),...ops],edges:[]});
 assert.equal(view.heads[0].count,205);
 assert.equal(view.nodes.length,206);
});
