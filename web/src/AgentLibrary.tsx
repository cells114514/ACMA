import React,{useEffect,useState} from 'react';
import {api} from './api';

type Doc={id:string,version:number,kind:string,name:string,description:string,body:string,enabled:boolean,state:string,metadata:Record<string,unknown>,success_count?:number,issue_count?:number};
type Task={id:string,goal:string,state:string};
type Library={documents:Doc[],settings:{task_profile:string,auto_learning:boolean,learning_effort:string},notice:string,recent_tasks:Task[]};
const kinds:Record<string,string>={soul:'Soul 角色',task_profile:'任务设定',skill:'应用技能',experience:'经验候选'};
const states:Record<string,string>={published:'已发布',candidate:'待验证',validated:'已验证',disabled:'已停用',superseded:'已替代',archived:'已归档'};

export function AgentLibrary({active=false}:{active?:boolean}){
 const [library,setLibrary]=useState<Library|null>(null),[selected,setSelected]=useState('soul'),[draft,setDraft]=useState<Doc|null>(null),[notice,setNotice]=useState(''),[busy,setBusy]=useState(false);
 const [versions,setVersions]=useState<{version:number,created:string}[]>([]),[issues,setIssues]=useState<any[]>([]);
 async function load(prefer=selected){const value:Library=await api('agent-library');setLibrary(value);const doc=value.documents.find(d=>d.id===prefer)||value.documents[0];setSelected(doc?.id||'');setDraft(doc?{...doc}:null);}
 useEffect(()=>{load().catch(e=>setNotice(String(e)));},[]);
 useEffect(()=>{setVersions([]);if(!draft?.version)return;let cancelled=false;api('agent-library/documents/'+draft.id+'/versions').then(v=>{if(!cancelled)setVersions(v);}).catch(e=>{if(!cancelled)setNotice(String(e));});return()=>{cancelled=true;};},[draft?.id,draft?.version]);
 useEffect(()=>{setIssues([]);if(draft?.kind!=='skill'||!draft.version)return;let cancelled=false;api('agent-library/documents/'+draft.id+'/issues').then(v=>{if(!cancelled)setIssues(v);}).catch(e=>{if(!cancelled)setNotice(String(e));});return()=>{cancelled=true;};},[draft?.id,draft?.version]);
 async function perform(operation:()=>Promise<unknown>,message:string,prefer=selected){setBusy(true);setNotice('');try{await operation();await load(prefer);setNotice(message);}catch(e){setNotice(e instanceof Error?e.message:String(e));}finally{setBusy(false);}}
 function choose(id:string){const doc=library?.documents.find(d=>d.id===id);if(!doc)return;if(draft&&JSON.stringify(draft)!==JSON.stringify(library?.documents.find(d=>d.id===draft.id))&&!window.confirm('放弃尚未保存的修改吗？'))return;setSelected(id);setDraft({...doc});}
 function create(kind:'skill'|'task_profile'){if(!window.confirm('创建新文档会放弃当前未保存的修改。继续吗？'))return;setSelected('');setDraft({id:'',kind,name:'',description:'',body:'# 操作方法\n\n适用条件：\n步骤与分支：\n如何核对结果：\n失效条件：',version:0,enabled:true,state:'published',metadata:{origin:'user'}});}
 return <section className="setting-section agent-library"><h3>角色、任务设定与应用技能</h3><p>{library?.notice||'正在读取知识配置…'}</p>
  {library&&<><label className="library-field">默认任务设定<select value={library.settings.task_profile} disabled={busy} onChange={e=>perform(()=>api('agent-library/settings',{task_profile:e.target.value}),'下一新任务使用此设定。')}>
   {library.documents.filter(d=>d.kind==='task_profile'&&d.enabled).map(d=><option key={d.id} value={d.id}>{d.name} · v{d.version}</option>)}
  </select></label><div className="library-actions"><button type="button" onClick={()=>create('skill')} disabled={busy}>新增技能</button><button type="button" onClick={()=>create('task_profile')} disabled={busy}>新增任务设定</button></div>
  <label className="library-field">编辑内容<select value={selected} onChange={e=>choose(e.target.value)} disabled={busy}><option value="" disabled>新文档</option>{library.documents.map(d=><option key={d.id} value={d.id}>{kinds[d.kind]} · {d.name} · v{d.version}{d.enabled?'':'（停用）'}</option>)}</select></label>
  {draft&&<form onSubmit={e=>{e.preventDefault();perform(()=>api('agent-library/documents/'+encodeURIComponent(draft.id),{document:draft,expected_version:draft.version}),'已保存新版本，下一新任务生效。',draft.id);}}><fieldset disabled={busy}>
   <div className="library-meta"><span>{kinds[draft.kind]} · {states[draft.state]||draft.state}{draft.kind==='skill'&&' · 成功 '+(draft.success_count||0)+' 次 · 本版本问题 '+(draft.issue_count||0)+' 条'}</span>{draft.kind!=='experience'&&<label><input type="checkbox" checked={draft.enabled} disabled={draft.state==='archived'} onChange={e=>setDraft({...draft,enabled:e.target.checked})}/>启用</label>}</div>
   {!draft.version&&<label className="library-field">唯一ID<input required pattern="[a-z0-9][a-z0-9-]{0,63}" value={draft.id} onChange={e=>setDraft({...draft,id:e.target.value})} placeholder="例如 browser-report"/></label>}
   <label className="library-field">名称<input required maxLength={100} value={draft.name} onChange={e=>setDraft({...draft,name:e.target.value})}/></label>
   <label className="library-field">何时使用<input maxLength={600} value={draft.description} onChange={e=>setDraft({...draft,description:e.target.value})}/></label>
   <label className="library-field">正文<textarea required maxLength={16000} rows={9} value={draft.body} onChange={e=>setDraft({...draft,body:e.target.value})}/></label>
   <div className="library-actions"><button type="submit" className="primary">保存新版本</button>{draft.version>0&&!['soul','task-default'].includes(draft.id)&&<button type="button" className="danger" onClick={()=>{if(window.confirm('删除此文档及其全部版本？当前任务的固定快照不变。'))perform(()=>api('agent-library/documents/'+draft.id+'/delete',{expected_version:draft.version}),'文档已删除。','soul');}}>删除</button>}</div>
  </fieldset></form>}
  {draft&&versions.length>1&&<details><summary>历史版本与回滚</summary><div className="library-versions">{versions.filter(v=>v.version!==draft.version).map(v=><button key={v.version} disabled={busy} onClick={()=>{if(window.confirm('将此历史正文保存为最新版本？当前任务不变。'))perform(()=>api('agent-library/documents/'+draft.id+'/rollback',{version:v.version,expected_version:draft.version}),'已回滚为一个新版本。');}}>恢复 v{v.version} · {new Date(v.created).toLocaleString()}</button>)}</div></details>}
  {draft?.kind==='skill'&&draft.version>0&&<><div className="library-actions"><button type="button" disabled={busy} onClick={()=>{const restore=draft.state==='archived';const reason=window.prompt(restore?'说明恢复使用的原因（至少5字）':'说明归档原因（至少5字）；归档保留正文与历史，不再推荐给新任务。');if(reason!==null)perform(()=>api('agent-library/documents/'+draft.id+'/archive',{expected_version:draft.version,reason,restore}),restore?'已恢复，下一新任务可检索。':'已归档，当前任务固定版本不变。');}}>{draft.state==='archived'?'恢复技能':'归档技能'}</button></div>{draft.metadata.lifecycle_reason&&<p>归档／恢复说明：{String(draft.metadata.lifecycle_reason)}</p>}<details><summary>问题记录（{issues.length}）</summary><p>按不适用、环境问题和操作错误分别记录；不因单次失败或数量阈值自动归档。旧版本问题不会算作新版本问题。</p>{issues.map((i:any)=><p key={i.version+':'+i.task_id+':'+i.category}>v{i.version} · {({skill_mismatch:'技能不适用',environment:'环境问题',execution:'操作错误'} as Record<string,string>)[i.category]||i.category} · {i.reason} · 证据 {i.evidence.join(', ')}</p>)}</details></>}
  <p>先检索少量相关技能简介，按需读取固定版本正文；可继续搜索。归档不删除历史，角色和技能不覆盖当前要求及执行端检查。</p></>}
  {library&&<LearningPanel library={library} candidate={draft?.kind==='experience'?draft:null} active={active} refresh={()=>load()}/>}
  {notice&&<p role="status">{notice}</p>}
 </section>;
}

function LearningPanel({library,candidate,active,refresh}:{library:Library,candidate:Doc|null,active:boolean,refresh:()=>Promise<void>}){
 const [jobs,setJobs]=useState<any[]>([]),[task,setTask]=useState(''),[validation,setValidation]=useState(''),[evidence,setEvidence]=useState<any[]>([]),[event,setEvent]=useState(''),[reason,setReason]=useState(''),[busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 useEffect(()=>{let live=true;async function poll(){try{const value=await api('agent-library/learning');if(live)setJobs(value);}catch(e){if(live)setNotice(String(e));}}poll();const timer=setInterval(poll,3000);return()=>{live=false;clearInterval(timer);};},[]);
 useEffect(()=>{let live=true;setEvidence([]);setEvent('');if(validation)api('agent-library/evidence?task_id='+encodeURIComponent(validation)).then(v=>{if(live)setEvidence(v);}).catch(e=>{if(live)setNotice(String(e));});return()=>{live=false;};},[validation]);
 async function run(action:()=>Promise<unknown>,message:string){setBusy(true);try{await action();await refresh();setJobs(await api('agent-library/learning'));setNotice(message);}catch(e){setNotice(String(e));}finally{setBusy(false);}}
 const target=candidate?'learned-'+candidate.id.replace(/^experience-/,''):'';
 return <div className="learning-panel"><h4>任务经验整理</h4><p>默认开启。成功任务结束后本地检索相似技能，在原有一次模型整理中决定沿用、修订、新增或不保存。流程未变只累计成功次数，不生成新版本；不按技能数量触发扫描。整理不操作桌面、不修改Soul；失败任务手动整理仍只保存候选。</p>
 <label><input type="checkbox" checked={library.settings.auto_learning} disabled={busy} onChange={e=>run(()=>api('agent-library/settings',{auto_learning:e.target.checked}),'已更新经验整理设置。')}/>成功后自动整理并发布技能</label>
 <label className="library-field">自动生成技能思考强度<select value={library.settings.learning_effort||'high'} disabled={busy} onChange={e=>run(()=>api('agent-library/settings',{learning_effort:e.target.value}),'已更新技能整理思考强度，下次整理生效。')}><option value="none">关闭</option><option value="low">低</option><option value="high">高（默认）</option><option value="max">最高</option></select></label>
 <p>独立于任务规划和验收强度，自动与手动整理共用；下次整理开始时读取。开启思考后最多输出8192 tokens、请求最多120秒，可能增加时间与费用。</p>
 <label className="library-field">手动整理已结束任务<select value={task} onChange={e=>setTask(e.target.value)}><option value="">选择任务</option>{library.recent_tasks.map(t=><option key={t.id} value={t.id}>{t.goal.slice(0,70)} · {t.state}</option>)}</select></label>
 <div className="library-actions"><button type="button" disabled={busy||!task} onClick={()=>run(()=>api('agent-library/learning',{task_id:task}),'已提交整理；成功任务可直接发布，失败请求不会自动重发。')}>整理任务经验</button><button type="button" disabled={busy} onClick={()=>run(async()=>{},'已刷新技能和候选。')}>刷新技能和候选</button></div>
 <ul>{jobs.slice(0,5).map(j=><li key={j.task_id}>{j.task_id.slice(0,8)} · {j.state}{j.result?.candidates!==undefined?' · '+j.result.candidates+' 条候选':''}{j.result?.published_skills&&' · 新增 '+j.result.published_skills.length+'，修订 '+j.result.updated_skills.length+'，沿用 '+j.result.unchanged_skills.length}{j.result?.message&&' · '+j.result.message}</li>)}</ul>
 {candidate&&<div><h4>独立复验后发布</h4><p>来源任务 {String(candidate.metadata.source_task_id||'')}；引用事件 {JSON.stringify(candidate.metadata.source_event_seqs||[])}。请选择另一任务的实际证据并说明其如何支持这条经验。</p>
 <label className="library-field">复验任务<select value={validation} onChange={e=>setValidation(e.target.value)}><option value="">选择另一次任务</option>{library.recent_tasks.filter(t=>t.id!==candidate.metadata.source_task_id).map(t=><option key={t.id} value={t.id}>{t.goal.slice(0,70)}</option>)}</select></label>
 <label className="library-field">复验证据<select value={event} onChange={e=>setEvent(e.target.value)}><option value="">选择实际工具回执</option>{evidence.map(e=><option key={e.event_seq} value={e.event_seq}>#{e.event_seq} · {e.tool} · {e.status}</option>)}</select></label>
 <label className="library-field">验证说明<textarea value={reason} onChange={e=>setReason(e.target.value)} rows={3}/></label><button type="button" disabled={busy||!event||reason.trim().length<5} onClick={()=>{if(window.confirm('确认该经验已经独立验证，并发布为下一新任务可用的技能？'))run(()=>api('agent-library/experience/'+candidate.id+'/publish',{expected_version:candidate.version,task_id:validation,event_seq:Number(event),reason,expected_skill_version:library.documents.find(d=>d.id===target)?.version||0}),'已发布新技能版本。');}}>验证并发布技能</button></div>}
 <p>清空学习内容会删除经验候选、自动生成技能、学习作业及任务知识快照；保留原始对话和手动配置。</p><button type="button" className="danger" disabled={active||busy} onClick={()=>{if(window.confirm('确认删除全部学习内容？此操作不可撤销，手动配置和原始对话保留。'))run(()=>api('agent-library/learning/clear',{confirm:true}),'学习内容已清空。');}}>清空学习内容</button>{notice&&<p role="status">{notice}</p>}</div>;
}

export function TaskKnowledge({taskId,stepId,eventSeq}:{taskId:string,stepId?:string,eventSeq?:number}){
 const [value,setValue]=useState<any>(null),[error,setError]=useState('');
 useEffect(()=>{let cancelled=false;setError('');api('tasks/'+taskId+'/knowledge').then(v=>{if(!cancelled)setValue(v);}).catch(e=>{if(!cancelled)setError(String(e));});return()=>{cancelled=true;};},[taskId,stepId,eventSeq]);
 return <section className="task-knowledge"><h4>本任务使用的知识</h4>{error?<p>{error}</p>:!value?<p>正在读取…</p>:!value.snapshot?<p>此历史任务没有知识版本快照。</p>:<><p>Soul v{value.snapshot.soul_version} · {value.snapshot.task_profile.name} v{value.snapshot.task_profile.version}</p>
  <small>固定版本：{value.snapshot.digest}</small><ul>{value.reads.filter((r:any)=>!stepId||r.step_id===stepId).map((r:any,i:number)=><li key={i}>{r.document_id} v{r.version} · 已读取 {r.returned_lines}/{r.total_lines} 行{r.evidence_id&&' · 证据 #'+r.evidence_id}</li>)}</ul>{!value.reads.length&&<p>尚未按需读取技能正文。</p>}
  {!!value.history_reads?.length&&<details><summary>历史检索与原文来源</summary>{value.history_reads.filter((r:any)=>!stepId||r.step_id===stepId).map((r:any)=><div key={r.event_seq}><small>事件 #{r.event_seq} · {r.tool} · {r.status||'已返回'}</small><ul>{r.sources.map((s:any)=><li key={s.source_id}><a href={'/api/knowledge/source/'+encodeURIComponent(s.source_id)} target="_blank" rel="noreferrer">来源 {s.source_id.slice(0,12)}</a>{s.time&&' · '+new Date(s.time).toLocaleString()}</li>)}</ul></div>)}</details>}</>}
 </section>;
}
