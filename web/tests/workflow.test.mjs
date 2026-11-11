import test from 'node:test';
import assert from 'node:assert/strict';
import {plannedGraph,layoutWorkflow,workflowSpacing} from '../src/workflow.ts';
const step=(id,depends_on=[])=>({id,title:id,status:'pending',revision:1,depends_on});
const item=(id,kind,seq,step_id='a',status='observed')=>({id,kind,title:id,event_seq:seq,step_id,status,revision:1,summary:'',artifact_ids:[]});
const edge=(source,target,kind='flow')=>({id:source+'>'+target+kind,source,target,kind,label:kind});
const graph=(nodes,edges=[])=>({task_id:'t',nodes,edges,step_count:2,operation_count:nodes.filter(n=>n.kind==='action').length});
const at=(g,id)=>g.nodes.find(n=>n.id===id);

test('initial plan displays future steps without inventing observations',()=>{
 const g=layoutWorkflow(plannedGraph({id:'t',goal:'task',milestones:[step('a'),step('b',['a'])]}));
 assert.equal(g.nodes.length,3);assert.ok(at(g,'step:a').position.x<at(g,'step:b').position.x);
 assert.ok(g.edges.every(e=>e.planned));
});
test('chronological trunk stays on one row across steps, interleaved visits and replanning',()=>{
 const nodes=[item('goal','goal',0,null),item('step:a','milestone',undefined,'a'),item('step:b','milestone',undefined,'b'),
  item('d1','decision',10),item('a1','action',11),item('replan','replan',12,null),
  item('d2','decision',13,'b'),item('a2','action',14,'b'),item('d3','decision',15),item('a3','action',16)];
 const g=layoutWorkflow(graph(nodes,[edge('a3','d1','supports')]));
 let previous=-Infinity;
 for(const id of ['goal','step:a','d1','a1','replan','step:b','d2','a2','d3','a3']){
  assert.ok(at(g,id).position.x>previous,id+' must follow prior event');previous=at(g,id).position.x;assert.equal(at(g,id).position.y,0);
 }
 assert.equal(g.nodes.filter(n=>n.id==='step:a').length,1);
 assert.match(at(g,'a3').step_label,/步骤 1/);
 assert.ok(g.edges.every(e=>e.kind==='timeline'));
});
test('rejected attempts terminate below the trunk; a later decision and success advance in time',()=>{
 const nodes=[item('goal','goal',0,null),item('step:a','milestone',undefined),item('d1','decision',1),
  item('a1','action',2,'a','refused'),item('p1','evidence',2,'a','refused'),
  item('d2','decision',3),item('a2','action',4,'a','confirmed'),item('p2','evidence',4)];
 const g=layoutWorkflow(graph(nodes,[edge('d1','a1'),edge('a1','p1','rejection'),edge('d2','a2'),edge('a2','p2','evidence'),edge('p1','d2','feedback')]));
 assert.ok(at(g,'a1').position.y>0);assert.equal(at(g,'d2').position.y,0);assert.equal(at(g,'a2').position.y,0);
 assert.ok(at(g,'a2').position.x>at(g,'a1').position.x);
 assert.ok(g.edges.some(e=>e.source==='d1'&&e.target==='d2'&&e.kind==='timeline'));
 assert.ok(!g.edges.some(e=>e.source==='a1'&&e.target==='d2'));
 assert.ok(!g.edges.some(e=>e.source==='p1'&&e.target==='d2'));
 assert.ok(g.auxiliaryEdges.some(e=>e.source==='p1'&&e.target==='d2'&&e.kind==='feedback'));
 for(const id of ['1','2']){assert.equal(at(g,'p'+id).position.x,at(g,'a'+id).position.x);assert.ok(at(g,'p'+id).position.y>=at(g,'a'+id).position.y+at(g,'a'+id).height+workflowSpacing.evidence);}
});
test('unknown and unverified are not silently treated as successful progress',()=>{
 for(const state of ['unknown','unverified','failed']){
  const g=layoutWorkflow(graph([item('goal','goal',0,null),item('a','action',1,'a',state),item('finish','finish',undefined,null)]));
  assert.ok(at(g,'a').position.y>0);assert.equal(at(g,'a').status,state);
  assert.ok(g.edges.some(e=>e.source==='goal'&&e.target==='finish'&&e.kind==='timeline'));
 }
});
test('future planning rail stays separate from executed work and terminal outcome',()=>{
 const g=layoutWorkflow(graph([item('goal','goal',0,null),item('step:a','milestone',undefined),item('step:b','milestone',undefined,'b','pending'),item('a','action',1),item('finish','finish',undefined,null)]));
 assert.ok(at(g,'step:b').position.y<0);
 assert.ok(!g.edges.some(e=>e.source==='finish'&&e.target==='step:b'));
 assert.ok(!g.edges.some(e=>e.source==='step:b'&&e.target==='finish'));
});
test('compact mode removes execution and attachments but preserves step order',()=>{
 const g=layoutWorkflow(graph([item('goal','goal',0,null),item('step:a','milestone',undefined),item('a','action',1),item('p','evidence',1),item('finish','finish',undefined,null)],[edge('a','p','evidence')]),true);
 assert.deepEqual(g.nodes.map(n=>n.id),['goal','step:a','finish']);
 assert.ok(g.edges.some(e=>e.source==='step:a'&&e.target==='finish'));
});
test('synthetic grouping nodes never compete with time or duplicate the operation',()=>{
 const g=layoutWorkflow(graph([item('goal','goal',0,null),item('operation','operation',1),item('attempt','attempt',1),item('a','action',2)]));
 assert.deepEqual(g.nodes.map(n=>n.id),['goal','a']);
});
