import test from 'node:test';
import assert from 'node:assert/strict';
import {compactOverview,plannedGraph} from '../src/workflow.ts';

function graph(){
 const milestones=['read','clean','check','report'].map((id,i)=>({
  id,title:id,revision:1,status:'pending',depends_on:[[],['read'],['read'],['clean','check']][i]
 }));
 return plannedGraph({id:'task-1',goal:'核对',milestones});
}

test('compact overview follows actual dependencies and centers both branches',()=>{
 const data=graph();
 const snapshot=structuredClone(data);
 const {nodes,edges}=compactOverview(data);
 const position=id=>nodes.find(n=>n.id===id).position;
 assert.deepEqual(data,snapshot);
 assert.equal(nodes.length,5);
 assert.equal(edges.length,5);
 const left=position('step:clean'),right=position('step:check');
 assert.equal(left.y,right.y);
 assert.ok(left.x+286<right.x);
 assert.equal((left.x+right.x)/2,position('step:report').x);
 assert.ok(position('step:read').y+96<left.y);
 assert.ok(position('step:report').y>left.y+96);
});

test('terminal status cannot promote pending steps or fabricate an edge',()=>{
 const data=graph();
 data.nodes.push({...data.nodes[0],id:'end',kind:'finish',status:'verified'});
 const {nodes,edges}=compactOverview(data);
 assert.ok(nodes.filter(n=>n.kind==='milestone').every(n=>n.status==='pending'));
 assert.ok(!edges.some(e=>e.target==='end'));
 assert.equal(nodes.find(n=>n.id==='end').status,'verified');
});

test('cycle remains visible and is flagged for review',()=>{
 const data=graph();
 data.edges.push({source:'step:report',target:'step:read',kind:'dependency',id:'loop'});
 const {nodes,cyclic}=compactOverview(data);
 assert.ok(cyclic);
 assert.equal(new Set(nodes.map(n=>JSON.stringify(n.position))).size,5);
});
