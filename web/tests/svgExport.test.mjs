import test from 'node:test';
import assert from 'node:assert/strict';
import {makeSvg,screenshotData,embedPreference} from '../src/svgExport.ts';
const node=(id,x=0,y=0)=>({id,kind:'action',title:'测试 <&"',summary:'完成证据',status:'verified',revision:1,step_id:null,artifact_ids:[],position:{x,y},height:156});
test('export uses standalone vector primitives and bounds include offscreen and negative nodes',()=>{
 const svg=makeSvg({title:'任务 <script>',nodes:[node('a',-600,-200),node('b',2000,700)],edges:[{id:'ab',source:'a',target:'b',kind:'timeline',label:''}]});
 assert.ok(svg.includes('viewBox="-648 -300 2982 1204"'));assert.ok(svg.includes('<path'));assert.ok(svg.includes('<text'));assert.ok(svg.includes('&lt;script&gt;'));assert.ok(svg.includes('测试 &lt;&amp;&quot;'));assert.ok(!svg.includes('<foreignObject'));assert.ok(!svg.includes('<script>'));
});
test('screenshots embed once in defs and are reused without external links',()=>{
 const a=node('a'),b=node('b',560);a.artifact_ids=['shot'];b.artifact_ids=['shot'];
 const svg=makeSvg({title:'test',nodes:[a,b],edges:[],images:{shot:'data:image/png;base64,AA=='}});
 assert.equal((svg.match(/data:image\/png;base64/g)||[]).length,1);assert.equal((svg.match(/<use /g)||[]).length,2);
 assert.throws(()=>makeSvg({title:'test',nodes:[a],edges:[]}),/截图数据不完整/);
 assert.throws(()=>makeSvg({title:'test',nodes:[a],edges:[],images:{shot:'https://example.com/image'}}),/截图数据不完整/);
 assert.ok(!makeSvg({title:'test',nodes:[a],edges:[],embed:false}).includes('<image'));
});
test('default embedding is on and only explicit false disables it',()=>{
 for(const value of [null,'true','bad'])assert.equal(embedPreference(value),true);assert.equal(embedPreference('false'),false);
});
test('image loading deduplicates IDs and rejects failure or active formats',async()=>{
 let count=0;const fetcher=async()=>{count++;return new Response(new Blob([new Uint8Array([0,1,2])],{type:'image/png'}));};
 const images=await screenshotData(['a','a'],fetcher);assert.equal(count,1);assert.equal(images.a,'data:image/png;base64,AAEC');
 await assert.rejects(()=>screenshotData(['a'],async()=>new Response('',{status:404})),/读取失败/);
 await assert.rejects(()=>screenshotData(['a'],async()=>new Response(new Blob(['<svg/>'],{type:'image/svg+xml'}))),/格式不支持/);
});
test('custom node annotation fills survive export without changing its status',()=>{
 const svg=makeSvg({title:'test',nodes:[node('a')],edges:[],colors:{a:'#734c99'}});
 assert.ok(svg.includes('fill="#734c99"'));assert.ok(svg.includes('核验通过'));assert.ok(svg.includes('fill="#24694f"'));
});
test('backward curve control points do not get clipped by node-only bounds',()=>{
 const svg=makeSvg({title:'backward',nodes:[node('a'),node('b',1000)],edges:[{id:'back',source:'b',target:'a',kind:'timeline',label:''}]});
 const [x,,width]=svg.match(/viewBox="([^"]+)"/)[1].split(' ').map(Number);
 assert.ok(x<0);assert.ok(x+width>1286+643);
});
