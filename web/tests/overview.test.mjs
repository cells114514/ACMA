import test from 'node:test';
import assert from 'node:assert/strict';
import {layoutOverview,defaultExpandedStep} from '../src/workflow.ts';
const item=(id,kind,step_id=null,event_seq=0,status='confirmed')=>({id,kind,step_id,event_seq,title:id,status,revision:1,summary:'',artifact_ids:[]});
const edge=(source,target,kind)=>({id:source+'>'+target,source,target,kind,label:''});
function fixture(count=2){
 const nodes=[item('goal','goal'),{...item('step:a','milestone','a'),status:'completed',order:0},{...item('step:b','milestone','b'),status:'in_progress',order:1},item('assessment:a','assessment','a')];
 const edges=[edge('goal','step:a','dependency'),edge('assessment:a','step:b','dependency')];
 nodes.find(n=>n.id==='assessment:a').summary='已独立核对';
 for(let i=0;i<count;i++){
  const s=i%2===0?'a':'b';nodes.push(item('d'+i,'decision',s,i*3+1),{...item('a'+i,'action',s,i*3+2),seconds:1.25},
   {...item('p'+i,'evidence',s,i*3+2),artifact_ids:['picture-'+i]});
  edges.push(edge('d'+i,'a'+i,'flow'),edge('a'+i,'p'+i,'evidence'));
 }
 return {task_id:'t',nodes,edges,operation_count:count,step_count:2};
}
const at=(view,id)=>view.nodes.find(n=>n.id===id);

test('default view expands the current step and completed tasks default to folded',()=>{
 const g=fixture();assert.equal(defaultExpandedStep(g),'step:b');
 for(const n of g.nodes.filter(n=>n.kind==='milestone'))n.status='completed';
 assert.equal(defaultExpandedStep(g),null);
});
test('folded overview keeps operation counts, actual tool time, outcome and screenshots',()=>{
 const view=layoutOverview(fixture(8),null);
 assert.equal(view.nodes.length,3);
 const a=at(view,'step:a');assert.deepEqual(a.step_stats,{operations:4,seconds:5,summary:'已独立核对'});
 assert.equal(a.artifact_ids.length,4);assert.equal(a.artifact_ids[0],'picture-6');
 assert.ok(view.edges.some(e=>e.source==='step:a'&&e.target==='step:b'));
});
test('only the selected step expands and long local execution does not widen overview',()=>{
 const small=layoutOverview(fixture(4),'step:b'),large=layoutOverview(fixture(60),'step:b');
 for(const id of ['goal','step:a','step:b'])assert.deepEqual(at(small,id).position,at(large,id).position);
 const width=v=>Math.max(...v.nodes.map(n=>n.position.x));
 assert.equal(width(small),width(large));
 assert.ok(!large.nodes.some(n=>n.kind==='action'&&n.step_id==='a'));
 const b=large.nodes.filter(n=>n.kind==='decision'&&n.step_id==='b');
 for(let i=1;i<b.length;i++)assert.ok(b[i].position.y>b[i-1].position.y);
});
test('local evidence attaches to its own operation on the right and never becomes a main step',()=>{
 const view=layoutOverview(fixture(4),'step:b');
 for(const e of view.edges.filter(e=>e.kind==='local_evidence')){
  const a=at(view,e.source),p=at(view,e.target);assert.ok(p.position.x>a.position.x);assert.equal(p.position.y,a.position.y);
 }
 assert.ok(!view.edges.some(e=>at(view,e.source)?.kind==='evidence'&&e.kind==='local_flow'));
});
test('rejected operation is a side branch and does not precede the next decision',()=>{
 const g=fixture(4);at(g,'a1').status='refused';const v=layoutOverview(g,'step:b');
 assert.ok(at(v,'a1').position.x>at(v,'d1').position.x);
 assert.ok(v.edges.some(e=>e.source==='d1'&&e.target==='d3'&&e.kind==='local_flow'));
 assert.ok(!v.edges.some(e=>e.source==='a1'&&e.target==='d3'&&e.kind==='local_flow'));
});
test('parallel plan branches, replanning and future steps remain visible while collapsed',()=>{
 const g=fixture();g.nodes.push({...item('step:c','milestone','c',0,'pending'),revision:2,order:2});
 g.edges.push(edge('goal','step:c','dependency'));
 const v=layoutOverview(g,null);assert.equal(v.nodes.length,4);assert.equal(at(v,'step:c').revision,2);
 assert.equal(at(v,'step:c').position.x,at(v,'step:a').position.x);
 assert.notEqual(at(v,'step:c').position.y,at(v,'step:a').position.y);
});
