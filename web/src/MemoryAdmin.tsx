import {useEffect,useState} from 'react';

type Fact={id:string;subject:string;entity_name?:string;predicate:string;value:string;status:string;source_refs:string[];hidden?:boolean};
type LayerData=Record<string,unknown>;
type Job={id:string;state:string;result?:Record<string,unknown>};
type Usage={runs:number;model_calls:number;input_tokens:number;output_tokens:number;cache_hit_tokens:number;seconds:number;unknown_usage_runs?:number};
type Detail=Record<string,unknown>;
type Reflection={enabled:boolean;mode:string;settings:Record<string,unknown>};
type Form={mode:string;reasoning_effort:string;timeout_seconds:number;inflight_limit:number};

async function call(path:string,init?:RequestInit){
  const response=await fetch(path,{headers:{'content-type':'application/json'},...init});
  const text=await response.text();
  let value:unknown=text;
  try{value=JSON.parse(text);}catch{}
  if(!response.ok)throw new Error(typeof value==='string'?value:(value as {detail?:string}).detail||('HTTP '+response.status));
  return value as never;
}

export function MemoryAdmin(){
  const [status,setStatus]=useState<string>('');
  const [layers,setLayers]=useState<LayerData|null>(null);
  const [facts,setFacts]=useState<Fact[]>([]);
  const [jobs,setJobs]=useState<Job[]>([]);
  const [usage,setUsage]=useState<Usage|null>(null);
  const [detail,setDetail]=useState<Detail|null>(null);
  const [jobDetail,setJobDetail]=useState<Detail|null>(null);
  const [reflection,setReflection]=useState<Reflection|null>(null);
  const [unknown,setUnknown]=useState<Record<string,unknown>[]>([]);
  const [form,setForm]=useState<Form>({mode:'off',reasoning_effort:'low',timeout_seconds:90,
    inflight_limit:2});
  const [notice,setNotice]=useState('');
  const [busy,setBusy]=useState(false);

  function clearAll(){
    setLayers(null);setFacts([]);setJobs([]);setUsage(null);setDetail(null);setJobDetail(null);
    setReflection(null);setUnknown([]);
  }

  async function load(){
    setNotice('');
    setDetail(null);setJobDetail(null);
    try{
      const [layerValue,factValue,jobValue,usageValue,reflectionValue,unknownValue]=await Promise.all([
        call('/memory/layers'),call('/memory/semantic'),call('/memory/jobs'),call('/memory/usage'),
        call('/api/memory/reflection'),call('/api/memory/reflection/unknown')]);
      setLayers(layerValue as LayerData);
      setFacts((factValue as {items:Fact[]}).items);
      setJobs((jobValue as {items:Job[]}).items);
      setUsage(usageValue as Usage);
      const reflected=reflectionValue as Reflection;
      setReflection(reflected);
      setForm({mode:reflected.mode,
        reasoning_effort:String(reflected.settings.reasoning_effort||'low'),
        timeout_seconds:Number(reflected.settings.timeout_seconds||90),
        inflight_limit:Number(reflected.settings.inflight_limit||2)});
      setUnknown((unknownValue as {items:Record<string,unknown>[]}).items);
      setStatus('已连接隔离记忆后端');
    }catch(error){
      clearAll();
      setStatus('记忆后端未启用或加载失败；旧数据已清除');
      setNotice(String(error));
    }
  }
  useEffect(()=>{void load();},[]);

  async function showDetail(fact:Fact){
    try{setDetail(await call('/memory/semantic/'+encodeURIComponent(fact.id)) as Detail);}
    catch(error){setDetail(null);setNotice('详情加载失败：'+String(error));}
  }
  async function showJob(job:Job){
    try{setJobDetail(await call('/memory/jobs/'+encodeURIComponent(job.id)) as Detail);}
    catch(error){setJobDetail(null);setNotice('作业详情加载失败：'+String(error));}
  }
  async function saveSettings(){
    setBusy(true);
    try{
      await call('/api/memory/reflection',{method:'POST',body:JSON.stringify(form)});
      await load();
    }catch(error){setNotice('设置保存失败：'+String(error));}
    finally{setBusy(false);}
  }
  async function mutate(path:string,fact:Fact,label:string){
    if(!window.confirm(`确认${label}：${fact.entity_name||fact.subject} / ${fact.predicate} = ${fact.value}？\n影响范围：仅此条语义事实；操作会写入审计。`))return;
    setBusy(true);
    try{
      await call(path,{method:'POST',body:JSON.stringify({id:fact.id,layer:'semantic',
        reason:'界面'+label+'操作',confirm:true})});
      await load();
    }catch(error){setNotice(`${label}失败：${String(error)}`);}
    finally{setBusy(false);}
  }

  return <section className="setting-section">
    <h3>记忆管理（隔离预览）</h3>
    <p>隐藏只影响检索展示；遗忘索引会写抑制记录并保留墓碑；完整删除只对支持的层提供，历史层不支持。所有操作需要确认。</p>
    <p role="status">{status}</p>
    {notice&&<p className="settings-notice">{notice}</p>}
    <section><h4>反思设置</h4>
      <p>模式：<select value={form.mode} onChange={e=>setForm({...form,mode:e.target.value})}>
        <option value="off">off</option><option value="shadow">shadow</option><option value="apply">apply</option>
      </select>{' '}思考强度：<select value={form.reasoning_effort}
        onChange={e=>setForm({...form,reasoning_effort:e.target.value})}>
        <option value="none">none</option><option value="low">low</option>
        <option value="high">high</option><option value="max">max</option>
      </select>{' '}超时秒：<input type="number" min="1" max="120" value={form.timeout_seconds}
        onChange={e=>setForm({...form,timeout_seconds:Number(e.target.value)})}/>{' '}
      在途上限：<input type="number" min="1" max="4" value={form.inflight_limit}
        onChange={e=>setForm({...form,inflight_limit:Number(e.target.value)})}/>{' '}
      <button disabled={busy} onClick={()=>void saveSettings()}>保存设置</button></p>
      <p>当前：{reflection?`${reflection.mode} / enabled=${String(reflection.enabled)}`:'未加载'}</p>
      <h4>在途 / unknown</h4>
      <pre>{JSON.stringify(unknown,null,2)}</pre>
    </section>
    <div style={{display:'flex',gap:8,flexWrap:'wrap'}}>
      <button disabled={busy} onClick={()=>void load()}>刷新</button>
    </div>
    {layers&&<section><h4>分层状态</h4><pre>{JSON.stringify(layers,null,2)}</pre></section>}
    <section><h4>语义事实</h4>
      <table><thead><tr><th>主体</th><th>谓词=值</th><th>状态</th><th>来源</th><th>操作</th></tr></thead>
        <tbody>{facts.map(fact=><tr key={fact.id} onClick={()=>void showDetail(fact)} style={{cursor:'pointer'}}>
          <td>{fact.entity_name||fact.subject}</td>
          <td>{fact.predicate} = {fact.value}</td>
          <td>{fact.status}{fact.hidden?' · 已隐藏':''}</td>
          <td><code>{(fact.source_refs||[]).join(', ')}</code></td>
          <td onClick={event=>event.stopPropagation()}>
            <button disabled={busy} onClick={()=>void mutate('/memory/hide',fact,'隐藏')}>隐藏</button>
            <button disabled={busy} onClick={()=>void mutate('/memory/restore',fact,'恢复')}>恢复</button>
            <button disabled={busy} onClick={()=>void mutate('/memory/forget',fact,'遗忘索引')}>遗忘索引</button>
            <button disabled={busy} onClick={()=>void mutate('/memory/delete',fact,'完整删除')}>完整删除</button>
          </td>
        </tr>)}</tbody></table>
      <p>“完整删除”在历史层会被后端拒绝；“遗忘索引”不等同完整删除。</p>
    </section>
    {detail&&<section><h4>事实详情</h4><pre>{JSON.stringify(detail,null,2)}</pre></section>}
    <section><h4>反思作业</h4>
      <ul>{jobs.map(job=><li key={job.id} onClick={()=>void showJob(job)} style={{cursor:'pointer'}}>
        <code>{job.id}</code> · {job.state} · {JSON.stringify(job.result||{})}</li>)}</ul>
    </section>
    {jobDetail&&<section><h4>作业详情与回执</h4><pre>{JSON.stringify(jobDetail,null,2)}</pre></section>}
    {usage&&<section><h4>反思用量（独立分类）</h4><pre>{JSON.stringify(usage,null,2)}</pre></section>}
  </section>;
}
