import test from 'node:test';
import assert from 'node:assert/strict';
import {applyPresetModel,findPresetModel} from '../src/providerPresets.ts';

const models=[
 {id:'deepseek-v4.1-flash',name:'DeepSeek V4.1 Flash',vision:true,context_tokens:1000000},
 {id:'deepseek-v4-pro',name:'DeepSeek V4 Pro',vision:false,context_tokens:1000000}
];
const go={id:'opencode-go',name:'OpenCode Go',base_url:'https://opencode.ai/inference/go/openai/v1',model:'deepseek-v4.1-flash',reasoning:'none',vision:true,local:false,models};
const draft={model:'deepseek-v4.1-flash',vision:true,context_tokens:1000000,max_tokens:131072,reasoning:'deepseek'};

test('only an exact official model id applies that model capability metadata',()=>{
 assert.equal(findPresetModel(go,'deepseek-v4-pro').vision,false);
 const changed=applyPresetModel(draft,go,'deepseek-v4-pro');
 assert.equal(changed.model,'deepseek-v4-pro');
 assert.equal(changed.vision,false);
 assert.equal(changed.context_tokens,1000000);
 assert.equal(changed.max_tokens,131072);
 assert.equal(changed.reasoning,'none');
});

test('an unknown id falls back to unverified conservative capabilities',()=>{
 const changed=applyPresetModel(draft,go,'some-future-model');
 assert.equal(changed.model,'some-future-model');
 assert.equal(changed.vision,false);
 assert.equal(changed.context_tokens,128000);
 assert.equal(changed.max_tokens,8192);
 assert.ok(changed.max_tokens<changed.context_tokens);
 assert.equal(changed.reasoning,'none');
 assert.equal(findPresetModel(go,'some-future-model'),undefined);
});

test('known to unknown to another known id does not inherit the previous capabilities',()=>{
 const flash=applyPresetModel(draft,go,'deepseek-v4.1-flash');
 assert.equal(flash.vision,true);
 assert.equal(flash.context_tokens,1000000);
 const unknown=applyPresetModel(flash,go,'some-future-model');
 assert.equal(unknown.vision,false);
 assert.equal(unknown.context_tokens,128000);
 assert.equal(unknown.max_tokens,8192);
 assert.equal(unknown.reasoning,'none');
 const pro=applyPresetModel(unknown,go,'deepseek-v4-pro');
 assert.equal(pro.vision,false);
 assert.equal(pro.context_tokens,1000000);
 assert.equal(pro.max_tokens,8192);
 assert.ok(pro.max_tokens<pro.context_tokens);
 assert.equal(pro.reasoning,'none');
});

test('a preset without a catalogue never changes capabilities',()=>{
 const changed=applyPresetModel({model:'acma-qwen-local',vision:false,context_tokens:8192,max_tokens:512,reasoning:'llamacpp'},{id:'llamacpp',name:'local',base_url:'http://127.0.0.1:8080/v1',model:'',reasoning:'none',vision:false,local:true},'typed-id');
 assert.deepEqual(changed,{model:'typed-id',vision:false,context_tokens:8192,max_tokens:512,reasoning:'llamacpp'});
});
