import test from 'node:test';
import assert from 'node:assert/strict';
import {effortLabel,plannedLabel,actualLabel} from '../src/reasoning.ts';

test('unknown strength is never presented as thinking disabled',()=>{
 assert.equal(effortLabel(undefined),'未记录');assert.equal(effortLabel('none'),'关闭');
});
test('multiple actual strengths and request counts remain visible',()=>{
 assert.equal(actualLabel({actual:[{effort:'none',calls:2},{effort:'high',calls:1}]}),'关闭 · 2次请求；高 · 1次请求');
 assert.equal(actualLabel({actual:[]}), '尚无请求记录');
});
test('inherited plan displays resolved strength and source',()=>{
 assert.equal(plannedLabel({planned:[{effort:'low',source:'继承整体执行设置',revision:2}]}),'低（继承整体执行设置 · 路线 2）');
});
