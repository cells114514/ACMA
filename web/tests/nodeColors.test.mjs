import test from 'node:test';
import assert from 'node:assert/strict';
import {statusColor,statusColors,nodePalette,validNodeColor,parseNodeColors,nodeColorKey} from '../src/nodeColors.ts';

test('status fills distinguish confirmed, error and unverified outcomes',()=>{
 for(const s of ['verified','completed','confirmed','succeeded'])assert.equal(statusColor(s),statusColors.normal);
 for(const s of ['failed','error','refused','blocked'])assert.equal(statusColor(s),statusColors.error);
 for(const s of ['unknown','unverified','needs_review'])assert.equal(statusColor(s),statusColors.unverified);
 assert.equal(statusColor('pending'),statusColors.neutral);
});
test('user palette cannot use reserved status colors and remains readable with white text',()=>{
 for(const {color} of nodePalette){
  assert.equal(Object.values(statusColors).includes(color),false);assert.equal(validNodeColor(color),true);
  const rgb=color.slice(1).match(/../g).map(v=>parseInt(v,16)/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4);
  const luminance=rgb[0]*.2126+rgb[1]*.7152+rgb[2]*.0722;assert.ok(1.05/(luminance+.05)>=4.5,color);
 }
 assert.equal(validNodeColor('#ff0000'),false);assert.equal(validNodeColor('url(example)'),false);
});
test('saved annotations are task scoped and invalid or reserved colors are discarded',()=>{
 assert.notEqual(nodeColorKey('task-a'),nodeColorKey('task-b'));
 assert.deepEqual(parseNodeColors(JSON.stringify({goal:nodePalette[0].color,error:statusColors.error,bad:'red'})),{goal:nodePalette[0].color});
 for(const value of ['null','[]','oops'])assert.deepEqual(parseNodeColors(value),{});
});
