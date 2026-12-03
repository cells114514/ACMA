import React,{useEffect,useState} from 'react';
import {api} from './api';
import {applyPresetModel,findPresetModel,type ProviderPreset} from './providerPresets';
type Profile={id:string,name:string,preset:string,base_url:string,model:string,auth:'key'|'none',vision:boolean,reasoning:string,context_tokens:number,max_tokens:number,timeout_seconds:number};
type PublicProfile=Profile&{key_configured:boolean,key_source:string};
type Preset=ProviderPreset;
type Config={active:string,profiles:PublicProfile[],presets:Preset[]};
export function ModelProviders({active}:{active:boolean}){
 const [config,setConfig]=useState<Config|null>(null),[draft,setDraft]=useState<Profile|null>(null),[key,setKey]=useState(''),[busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 useEffect(()=>{let live=true;api('model-providers').then(value=>{if(live)setConfig(value);}).catch(e=>{if(live)setNotice(String(e));});return()=>{live=false;};},[]);
 function edit(profile:PublicProfile){const {key_configured:_,key_source:__,...value}=profile;setDraft(value);setKey('');setNotice('');}
 function create(id:string){const preset=config?.presets.find(p=>p.id===id);if(!preset)return;
  const meta=findPresetModel(preset,preset.model);
  setDraft({id:'provider-'+crypto.randomUUID().slice(0,12),name:preset.name,preset:id,base_url:preset.base_url,model:preset.model,auth:preset.local?'none':'key',vision:meta?.vision??preset.vision,reasoning:preset.reasoning,context_tokens:meta?.context_tokens??(preset.local?8192:128000),max_tokens:preset.local?1024:8192,timeout_seconds:90});setKey('');setNotice('');}
 async function change(body:{action:string,[key:string]:unknown}){setBusy(true);setNotice('');try{setConfig(await api('model-providers',body));setNotice(body.action==='activate'?'已切换当前模型，新任务及后续技能整理使用该配置。':body.action==='delete'?'模型配置已删除。':'模型配置已保存；只有点击“设为当前”才会切换。');return true;}catch(e){setNotice(String(e));return false;}finally{setBusy(false);}}
 async function test(id:string){setBusy(true);setNotice('正在发送一次简短连通请求，不运行客户机任务…');try{const r=await api('model-providers/test',{profile_id:id});setNotice('连接通过（'+r.seconds+'秒）：'+r.reply+'。仅验证文字连通，未验收工具调用和图片能力；当前模型未切换。');}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 const draftPreset=config?.presets.find(p=>p.id===draft?.preset);
 return <section className="setting-section model-providers"><h3>模型供应商</h3><p>新增配置不会自动切换，原DeepSeek默认配置保留。云端使用独立密钥；本地接入已启动的Ollama、LM Studio、llama.cpp或vLLM服务。Qwen、Llama等是模型名称，需填写推理服务公布的模型ID。</p>
  {config&&<><div className="provider-list">{config.profiles.map(p=><div className="provider-card" key={p.id}><div><strong>{p.name}</strong><span className="pill">{config.active===p.id?'当前使用':p.id==='deepseek-default'?'DeepSeek默认':'备用'}</span><small>{p.model} · {p.auth==='none'?'本机免密钥':p.key_configured?'密钥已配置':'未配置密钥'}</small></div><div className="library-actions"><button disabled={busy||active} onClick={()=>edit(p)}>编辑</button><button disabled={busy||active} onClick={()=>test(p.id)}>测试连通</button><button disabled={busy||active||config.active===p.id} onClick={()=>change({action:'activate',profile_id:p.id})}>设为当前</button>{p.id!=='deepseek-default'&&p.id!==config.active&&<button disabled={busy||active} onClick={()=>{if(window.confirm('删除这份模型配置？不影响其他配置。'))change({action:'delete',profile_id:p.id});}}>删除</button>}</div></div>)}</div>
  <label className="library-field">添加配置（选择预设）<select value="" disabled={busy||active} onChange={e=>create(e.target.value)}><option value="">请选择供应商或本地服务</option>{config.presets.map(p=><option value={p.id} key={p.id}>{p.name}</option>)}</select></label></>}
  {draft&&<form onSubmit={async e=>{e.preventDefault();if(await change({action:'save',profile:draft,key})){setKey('');setDraft(null);}}}><fieldset disabled={busy||active}>
   <h4>编辑配置</h4><label className="library-field">显示名称<input required maxLength={80} value={draft.name} onChange={e=>setDraft({...draft,name:e.target.value})}/></label>
   <label className="library-field">API根地址<input type="url" required value={draft.base_url} placeholder="http://127.0.0.1:8080/v1" onChange={e=>setDraft({...draft,base_url:e.target.value})}/></label>
   <label className="library-field">模型ID<input required maxLength={160} list={draftPreset?.models?'provider-model-ids':undefined} value={draft.model} placeholder="推理服务或供应商提供的准确模型名称" onChange={e=>setDraft(applyPresetModel(draft,draftPreset,e.target.value))}/></label>
   {draftPreset?.models&&<datalist id="provider-model-ids">{draftPreset.models.map(m=><option key={m.id} value={m.id}>{m.name}</option>)}</datalist>}
   {draft.preset==='opencode-go'&&<p>OpenCode Go 使用独立 Key，根地址已按官方 Chat Completions 文档预填。模型ID仍可编辑；只有与官方模型目录精确匹配时才套用该模型的图片能力和上下文窗口。切换到未知ID会回退为不含图片、128000上下文、输出上限不超过8192，并关闭思考参数；未知模型能力未验证，请手动确认后再配置。默认不发送思考参数，确认模型支持的协议后再手动选择。保存不会切换当前模型，也不会自动发送请求。</p>}
   <label className="library-field">认证<select value={draft.auth} onChange={e=>{setDraft({...draft,auth:e.target.value as 'key'|'none'});setKey('');}}><option value="key">独立API Key</option><option value="none">无密钥（仅本机服务）</option></select></label>
   {draft.auth==='key'&&<label className="library-field">API Key<input type="password" autoComplete="new-password" value={key} placeholder="留空保留本配置原Key；更换地址须填写新Key" onChange={e=>setKey(e.target.value)}/></label>}
   <details><summary>能力与预算</summary><label className="setting-row">模型支持图片<input type="checkbox" checked={draft.vision} onChange={e=>setDraft({...draft,vision:e.target.checked})}/></label>
    <label className="library-field">思考参数协议<select value={draft.reasoning} onChange={e=>setDraft({...draft,reasoning:e.target.value})}><option value="none">不发送思考参数（模型默认）</option><option value="deepseek">DeepSeek thinking</option><option value="openai">OpenAI reasoning_effort</option><option value="qwen">Qwen enable_thinking</option><option value="llamacpp">llama.cpp chat_template_kwargs</option></select></label><p>只选择模型实际支持的协议。不支持分级的接口只切换开关；没有参数控制时，实际强度显示未知，不伪报关闭。</p>
    <label className="library-field">上下文窗口（tokens）<input type="number" required min={2048} max={2000000} value={draft.context_tokens} onChange={e=>setDraft({...draft,context_tokens:Number(e.target.value)})}/></label>
    <label className="library-field">单次输出上限（tokens）<input type="number" required min={32} max={131072} value={draft.max_tokens} onChange={e=>setDraft({...draft,max_tokens:Number(e.target.value)})}/></label>
    <label className="library-field">请求超时（秒）<input type="number" required min={1} max={300} value={draft.timeout_seconds} onChange={e=>setDraft({...draft,timeout_seconds:Number(e.target.value)})}/></label>
   </details><div className="library-actions"><button className="primary" type="submit">保存配置</button><button type="button" onClick={()=>{setDraft(null);setKey('');}}>取消</button></div>
  </fieldset></form>}
  {active&&<p>当前任务结束后才能编辑、测试或切换模型。</p>}{notice&&<p role="status">{notice}</p>}
 </section>;
}
