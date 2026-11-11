import test from 'node:test';
import assert from 'node:assert/strict';
import {routeNodes,routeColors,routeOffsets,curvePoint,curveStroke,routeBackground} from '../src/route.ts';
test('dynamic inserts stay between original milestones and retain revision colors',()=>{
 const nodes=routeNodes([
  {id:'a',title:'start',status:'completed',revision:3,created_revision:1,route_order:0},
  {id:'b',title:'end',status:'pending',revision:3,created_revision:1,route_order:3},
  {id:'x',title:'detour',status:'completed',revision:3,created_revision:2,route_order:1},
  {id:'y',title:'next detour',status:'pending',revision:3,created_revision:3,route_order:2}
 ]);
 assert.deepEqual(nodes.map(n=>n.id),['a','x','y','b']);
 assert.equal(nodes[0].color,nodes[3].color);
 assert.equal(nodes[1].color,routeColors[1]);
 assert.notEqual(nodes[1].color,nodes[2].color);
 assert.equal(nodes[3].inserted,false);
});
test('an empty or initial plan renders deterministically',()=>{
 assert.deepEqual(routeNodes([]),[]);
 assert.equal(routeNodes([{id:'s',title:'step',status:'pending',revision:1}])[0].color,routeColors[0]);
});
test('fixed curve is symmetric and central nodes and fonts can grow together',()=>{
 const top=curvePoint(0,600,700),mid=curvePoint(300,600,700),bottom=curvePoint(600,600,700);
 assert.equal(top.x,bottom.x);assert.ok(mid.x>top.x);assert.ok(mid.scale>top.scale);
 assert.equal(top.focus,bottom.focus);assert.equal(mid.focus,1);
 assert.deepEqual(routeOffsets([{inserted:false},{inserted:true},{inserted:true},{inserted:false}]),[0,68,116,184]);
});
test('route appearance produces local stroke and pattern styles',()=>{
 const appearance={route_width:3,route_color:'#112233',route_style:'dashed',route_background:'#ffffff',route_pattern:'grid',route_pattern_color:'#000000',route_pattern_size:32,route_pattern_opacity:.2};
 assert.deepEqual(curveStroke(appearance),{stroke:'#112233',strokeWidth:3,strokeDasharray:'9 6',strokeLinecap:'round'});
 const background=routeBackground(appearance);assert.equal(background.backgroundColor,'#ffffff');
 assert.equal(background.backgroundSize,'32px 32px');assert.match(background.backgroundImage,/linear-gradient/);
 assert.equal(routeBackground({...appearance,route_pattern:'none'}).backgroundImage,'none');
 assert.equal(curveStroke({...appearance,route_color:'auto',route_style:'solid'}).stroke,'var(--ink)');
 assert.notEqual(curveStroke({...appearance,route_style:'dotted'}).strokeDasharray,'none');
});
