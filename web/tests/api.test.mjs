import test from 'node:test';
import assert from 'node:assert/strict';
import {api,ConnectionError,coalescedRead} from '../src/api.ts';

test('read disconnect is recoverable and a later read succeeds',async t=>{
 let calls=0;
 t.mock.method(globalThis,'fetch',async()=>{if(++calls===1)throw TypeError('Failed to fetch');return new Response(JSON.stringify({controller:'paused'}));});
 await assert.rejects(api('state'),e=>e instanceof ConnectionError&&!e.mutation);
 assert.equal((await api('state')).controller,'paused');assert.equal(calls,2);
});
test('lost mutation reply never automatically resends the task',async t=>{
 let calls=0;
 t.mock.method(globalThis,'fetch',async()=>{calls++;throw TypeError('Failed to fetch');});
 await assert.rejects(api('messages',{text:'test'}),e=>e instanceof ConnectionError&&e.mutation&&e.message.includes('不要重复提交'));
 assert.equal(calls,1);
});
test('server rejection retains the actual reason',async t=>{
 t.mock.method(globalThis,'fetch',async()=>new Response(JSON.stringify({detail:'任务尚未结束'}),{status:409}));
 await assert.rejects(api('messages',{}),/任务尚未结束/);
});

test('event bursts share one read and request only one trailing refresh',async()=>{
 let count=0,resolve;const accepted=[];
 const refresh=coalescedRead(()=>{count++;return new Promise(r=>resolve=r);},v=>accepted.push(v),()=>{});
 const first=refresh();for(let i=0;i<100;i++)refresh();
 assert.equal(count,1);
 resolve('first');await first;
 assert.equal(count,2);assert.deepEqual(accepted,['first']);
 const second=refresh();resolve('second');await second;
 assert.deepEqual(accepted,['first','second']);
 // The call while the second request was active schedules one last read.
 resolve('last');await new Promise(r=>setTimeout(r,0));
 assert.equal(count,3);
});
