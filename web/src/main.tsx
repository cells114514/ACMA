import './qq-receipt.css';
import React, {useEffect,useMemo,useState,useRef} from 'react';
import {createRoot} from 'react-dom/client';
import {routeBackground,type RouteAppearance} from './route';
import {WorkflowMap} from './WorkflowMap';
import {embedPreference,exportPreferenceKey} from './svgExport';
import {ExportLocation} from './ExportLocation';
const ModelProviders=React.lazy(()=>import('./ModelProviders').then(module=>({default:module.ModelProviders})));
import {kindLabels,graphStatuses,type GraphItem,type GraphFocus,type Workflow} from './workflow';
import {messageTargets} from './messageNavigation';
import {AgentLibrary,TaskKnowledge} from './AgentLibrary';
import {MessageBody} from './MessageBody';
import {handoffStatus,pauseRequestPending,type Handoff,type TaskRoute} from './eventControls';
import * as Tabs from '@radix-ui/react-tabs';
import './style.css';
import './workbench.css';
import './studio.css';
import {Activity,PanelsTopLeft,Boxes,Brain,Cpu,History,Settings,PanelLeft,PanelRight,Maximize,Minimize,Pin,ArrowUpRight,Sun,Moon,Network,List,Clock3,ChevronDown,ChevronRight} from 'lucide-react';
import {RunTimeline,loadPaneSize} from './RunTimeline';
import {HandoffBar} from './SchedulingStatus';
import {clampSize,usePointerDrag} from './workbenchResize';
import {TaskListScroll} from './TaskListScroll';
import {api,ConnectionError,coalescedRead} from './api';
import {effortLabel,plannedLabel,actualLabel,type ReasoningReport} from './reasoning';

type Step={id:string,title:string,status:string,revision:number,created_revision?:number,route_order?:number,reason?:string,evidence_ids?:number[],depends_on?:string[],completion_condition?:string};
type Artifact={id:string,step_id:string,time:string,kind:string};
type QQDelivery={version:string,state:string,label:string,seconds?:number|null,stages:{
 title:string,at:string,seconds?:number|null,detail?:string,
 actions?:{label:string,state:string,action_id:string,seconds:number|null}[]
}[]};
function QQReceipt({delivery:q}:{delivery:QQDelivery}){
 return <details className="qq-receipt">
  <summary>QQ 自动回复 · {q.label}{q.seconds!=null&&' · 共 '+q.seconds+' 秒'} · 执行记录</summary>
  {q.stages.map((stage,i)=><div key={i}>
   <strong>{stage.title}</strong> · {new Date(stage.at).toLocaleTimeString()}{stage.seconds!=null&&' · '+stage.seconds+' 秒'}
   {stage.detail&&<small>{stage.detail}</small>}
   {stage.actions?.length?<details><summary>{stage.actions.length} 个动作</summary>
    {stage.actions.map(a=><small key={a.action_id}>{a.label} · {status(a.state)}{a.seconds!=null&&' · '+a.seconds+' 秒'} · {a.action_id}</small>)}
   </details>:null}
  </div>)}
 </details>;
}
type Task={qq?:QQDelivery,id:string,goal:string,state:string,created:string,finished?:string,event_route?:TaskRoute,result?:{summary?:string|{text?:string},error?:string,reason?:string},milestones:Step[],artifacts:Artifact[]};
type Message={id:string,task_id:string,role:string,text:string,time:string,link_kind?:string,attachments?:string[],screenshots?:{id:string,task_id:string,time:string,kind:string,url:string}[]};
type Event={event_seq:number,task_id:string,kind:string,step_id?:string,tool?:string,time?:string|number,run_id?:string,seconds?:number,text?:string,result?:any,usage?:any,event_id?:number};
import {UsageMetrics,type Usage} from './UsageMetrics';
import {VMSettings} from './VMSettings';
import {QQReplySettings} from './QQReplySettings';
import {MemoryAdmin} from './MemoryAdmin';
type State={event_runtime?:{routes:TaskRoute[],waits:{id:string,task_id:string,step_id:string,kind:string,deadline:number,reason?:string}[],pending_events:number,engine:string},usage:Usage,conversation_id:string,tasks:Task[],messages:Message[],event_seq:number,controller:string,worker_ready:boolean,worker_error?:string,active_task?:string,active_run?:string,model_loop?:{state:string,active_goal_id:string|null},scheduling?:{latest_handoff:Handoff|null},budget:{seconds:number,remaining_seconds:number|null,expires_at:number|null},thinking:{thinking:string,reasoning_effort:string,adaptive?:boolean}};
const labels:Record<string,string>={ignored:'无需处理',waiting_event:'等待事件',waiting_continue:'等待继续',paused_by_user:'用户已暂停',reporting:'正在汇报',pending:'待执行',in_progress:'进行中',completed:'已完成',blocked:'受阻',replaced:'已替换',cancelled:'已取消',verified:'核验通过',answered:'已答复',running:'执行中',paused:'已暂停',queued:'排队中',budget_exhausted:'时间已到，等待继续',interrupted:'已中断',historical:'历史记录',error:'错误',needs_review:'待核对',needs_human:'需要协助',stopped:'已停止',pause_requested:'正在暂停',resume_requested:'正在恢复',stop_requested:'正在结束',unknown:'结果待核对'};
const status=(s:string)=>s==='yielded'?'等待恢复':labels[s]||graphStatuses[s]||s;
class MapBoundary extends React.Component<React.PropsWithChildren,{failed:boolean}>{
 state={failed:false};
 static getDerivedStateFromError(){return {failed:true};}
 componentDidCatch(error:Error,info:React.ErrorInfo){api('ui-errors',{message:error.message,stack:info.componentStack}).catch(()=>{});}
 render(){return this.state.failed?<div className="empty">路线显示遇到错误。<button onClick={()=>this.setState({failed:false})}>重新显示</button></div>:this.props.children;}
}
type Appearance=RouteAppearance&{dark:boolean,accent:string,map_ratio:number};
type Draft={text:string,images:{id:string,name:string,url:string}[]};
const emptyDraft:Draft={text:'',images:[]};
const openStates=new Set(['queued','running','reporting','waiting_event','waiting_continue','paused_by_user','yielded','paused','budget_exhausted','needs_review','needs_human','interrupted']);
const taskStep=(task:Task|undefined)=>task?.milestones?.find(step=>step.status==='in_progress'||step.status==='running');
type Preferences={api:{base_url:string,model:string,key_configured:boolean,key_source:string},appearance:Appearance,task_budget_seconds:number};
const defaults:Preferences={api:{base_url:'https://api.deepseek.com',model:'deepseek-flash',key_configured:false,key_source:'windows_dpapi'},task_budget_seconds:300,appearance:{dark:true,accent:'#8bc9c0',map_ratio:2/3,route_width:2.3,route_color:'auto',route_style:'solid',route_background:'auto',route_pattern:'none',route_pattern_color:'auto',route_pattern_size:24,route_pattern_opacity:.18}};
function taskSummary(task:Task){const s=task.result?.summary;return typeof s==='string'?s:s?.text||task.result?.reason||task.result?.error||'';}
function eventTime(value:string|number|undefined){return value?new Date(typeof value==='number'?value*1000:value).toLocaleTimeString():'';}
function Gear(){return <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><path d="m9 3-.6 2.4-2 .9L4.2 5.6 2 9.4l1.7 1.7v2L2 14.7l2.2 3.8 2.3-.6 1.8 1 .7 2.1h4.2l.6-2.3 1.9-1 2.3.6 2.1-3.7-1.7-1.7v-2l1.7-1.6-2.2-3.8-2.3.7-1.8-1L13.2 3Z"/><circle cx="11.2" cy="12" r="3.2"/></svg>;}
function ColorChoice({value,fallback,onChange,label}:{value:string,fallback:string,onChange:(v:string)=>void,label:string}){return <div className="color-choice"><label><input type="checkbox" checked={value==='auto'} onChange={e=>onChange(e.target.checked?'auto':fallback)}/>跟随主题</label><input type="color" aria-label={label} value={value==='auto'?fallback:value} disabled={value==='auto'} onChange={e=>onChange(e.target.value)}/></div>;}
function ReasoningPanel({report,loading,error}:{report:ReasoningReport|null,loading:boolean,error:string}){
 return <section className="reasoning-panel" aria-label="里程碑思考强度"><h4>思考强度</h4>{error?<p role="status">{error}</p>:loading?<p role="status">正在读取思考配置记录…</p>:report&&<>{report.phases.map(phase=><section className="reasoning-phase" key={phase.phase}>
  <div className="reasoning-heading"><strong>{phase.title}</strong><small>{phase.scope==='step'?'本里程碑':'任务级 · 整个任务'}</small></div>
  <dl><dt>计划强度</dt><dd>{plannedLabel(phase)}</dd><dt>实际使用强度</dt><dd>{actualLabel(phase)}</dd><dt>选择理由</dt><dd>{phase.reasons.length?phase.reasons.join('；'):'尚无该阶段的选择理由记录。'}</dd></dl>
  {!!phase.requests.length&&<details><summary>查看各轮实际配置（{phase.requests.length}次）</summary><ul className="reasoning-requests">{phase.requests.map(r=><li key={r.event_seq}><time>{eventTime(r.time)}</time><span>第{r.turn??'?'}轮</span><b>{effortLabel(r.actual_effort)}</b>{r.revision!==null&&<small>路线 {r.revision}</small>}</li>)}</ul></details>}
 </section>)}<p className="reasoning-note">{report.note}</p></>}</section>;
}
function SettingsDialog({initialCategory,embedScreenshots,onEmbedScreenshots,prefs,state,onClose,onAppearance,onThinking,onBudget,onClear}:{initialCategory:string,embedScreenshots:boolean,onEmbedScreenshots:(value:boolean)=>void,prefs:Preferences,state:State|null,onClose:()=>void,onAppearance:(p:Partial<Preferences['appearance']>)=>void,onThinking:(v:string)=>void,onBudget:(seconds:number)=>Promise<void>,onClear:()=>Promise<void>}){
 const dialog=useRef<HTMLDialogElement>(null);
 const [category,setCategory]=useState(initialCategory);
 const [busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 const [budget,setBudget]=useState(String(prefs.task_budget_seconds));
 useEffect(()=>{dialog.current?.showModal();},[]);
 return <dialog ref={dialog} className="settings-dialog workbench-settings" aria-labelledby="workbench-settings-title" onCancel={onClose}><div className="dialog-heading"><h2 id="workbench-settings-title">设置</h2><button className="icon-button" aria-label="关闭设置" onClick={onClose}>×</button></div>
 <Tabs.Root className="settings-layout" value={category} onValueChange={setCategory}><Tabs.List className="settings-categories" aria-label="设置分类">{[['tasks','任务与思考'],['api','模型与 API'],['vm','虚拟机连接'],['qq','QQ 回复'],['knowledge','角色与技能'],['appearance','外观与流程图'],['export','图形导出'],['history','历史与数据'],['memory','记忆管理']].map(([value,label])=><Tabs.Trigger key={value} value={value}>{label}</Tabs.Trigger>)}</Tabs.List><div className="settings-panels"><Tabs.Content forceMount className="settings-panel" value="tasks" style={{display:category==='tasks'?undefined:'none'}}>
 <form className="setting-section" onSubmit={async e=>{e.preventDefault();setBusy(true);try{await onBudget(Number(budget));setNotice('任务时限已保存，新任务及下一轮续接生效。');}catch(error){setNotice(String(error));}finally{setBusy(false);}}}><h3>任务时限</h3><label className="setting-row">每轮倒计时（秒）<input type="number" min="1" max="86400" step="1" required value={budget} onChange={e=>setBudget(e.target.value)}/></label><p>默认300秒，可设置1–86400秒。修改不改变当前这一轮倒计时；新任务或继续任务时使用新值。到期停止新派发并汇报，不自动续时。</p><button type="submit" disabled={busy}>保存任务时限</button></form>
 <section className="setting-section"><h3>思考策略</h3><label className="setting-row">思考强度<select value={state?.thinking.adaptive?'auto':state?.thinking.reasoning_effort||'none'} onChange={e=>onThinking(e.target.value)}><option value="auto">自适应：由模型按计划和步骤选择</option><option value="none">手动：关闭</option><option value="low">手动：低</option><option value="high">手动：高</option><option value="max">手动：最高</option></select></label><p>自适应模式在首次规划和重新规划时选择执行与验收强度，也可按步骤调整。快速点击、输入等选关闭，复杂推理选合适强度。手动模式仅影响规划与验收，普通执行关闭思考。</p></section>
 </Tabs.Content><Tabs.Content forceMount className="settings-panel" value="appearance" style={{display:category==='appearance'?undefined:'none'}}>
 <section className="setting-section"><h3>外观</h3><label className="setting-row">深色模式<input type="checkbox" checked={prefs.appearance.dark} onChange={e=>onAppearance({dark:e.target.checked})}/></label><div className="setting-row"><span>主题颜色</span><div className="swatches">{['#8bc9c0','#7da9ee','#b69be9','#e8b785','#d98fa7'].map(c=><button key={c} className={prefs.appearance.accent===c?'chosen':''} style={{background:c}} aria-label={'主题颜色 '+c} onClick={()=>onAppearance({accent:c})}/>)}<input type="color" value={prefs.appearance.accent} aria-label="自定义主题颜色" onChange={e=>onAppearance({accent:e.target.value})}/></div></div></section>
 <section className="setting-section route-settings"><h3>流程连线与背景</h3>
 <label className="setting-row">连线粗细<div><input type="range" min="0.5" max="10" step="0.1" value={prefs.appearance.route_width} onChange={e=>onAppearance({route_width:Number(e.target.value)})}/><output>{prefs.appearance.route_width.toFixed(1)} px</output></div></label>
 <div className="setting-row"><span>连线颜色</span><ColorChoice label="连线颜色" value={prefs.appearance.route_color} fallback={prefs.appearance.dark?'#dce4ee':'#22354b'} onChange={route_color=>onAppearance({route_color})}/></div>
 <label className="setting-row">连线样式<select value={prefs.appearance.route_style} onChange={e=>onAppearance({route_style:e.target.value})}><option value="solid">实线</option><option value="dashed">虚线</option><option value="dotted">点线</option></select></label>
 <div className="setting-row"><span>背景颜色</span><ColorChoice label="路线背景颜色" value={prefs.appearance.route_background} fallback={prefs.appearance.dark?'#0c121c':'#edf2f5'} onChange={route_background=>onAppearance({route_background})}/></div>
 <label className="setting-row">背景花纹<select value={prefs.appearance.route_pattern} onChange={e=>onAppearance({route_pattern:e.target.value})}><option value="none">无花纹</option><option value="dots">圆点</option><option value="grid">网格</option><option value="diagonal">斜线</option></select></label>
 {prefs.appearance.route_pattern!=='none'&&<><div className="setting-row"><span>花纹颜色</span><ColorChoice label="花纹颜色" value={prefs.appearance.route_pattern_color} fallback={prefs.appearance.dark?'#8395ad':'#60768b'} onChange={route_pattern_color=>onAppearance({route_pattern_color})}/></div>
 <label className="setting-row">花纹间距<div><input type="range" min="8" max="80" step="1" value={prefs.appearance.route_pattern_size} onChange={e=>onAppearance({route_pattern_size:Number(e.target.value)})}/><output>{prefs.appearance.route_pattern_size} px</output></div></label>
 <label className="setting-row">花纹浓度<div><input type="range" min="0.02" max="0.8" step="0.02" value={prefs.appearance.route_pattern_opacity} onChange={e=>onAppearance({route_pattern_opacity:Number(e.target.value)})}/><output>{Math.round(prefs.appearance.route_pattern_opacity*100)}%</output></div></label></>}
 <p>设置会即时保存。规划尚未生成时不显示依赖连线。</p></section>
 </Tabs.Content><Tabs.Content forceMount className="settings-panel" value="api" style={{display:category==='api'?undefined:'none'}}>
 <React.Suspense fallback={<p>正在加载模型设置…</p>}><ModelProviders active={Boolean(state?.active_task)}/></React.Suspense>
 </Tabs.Content><Tabs.Content forceMount className="settings-panel" value="vm" style={{display:category==='vm'?undefined:'none'}}><VMSettings active={Boolean(state?.active_task)}/></Tabs.Content>
 <Tabs.Content className="settings-panel" value="qq"><QQReplySettings/></Tabs.Content>
 <Tabs.Content forceMount className="settings-panel" value="knowledge" style={{display:category==='knowledge'?undefined:'none'}}><AgentLibrary active={Boolean(state?.active_task)}/></Tabs.Content>
 <Tabs.Content forceMount className="settings-panel" value="export" style={{display:category==='export'?undefined:'none'}}><ExportLocation/><section className="setting-section"><h3>SVG 矢量图导出</h3><label className="setting-row">嵌入截图（默认开启）<input type="checkbox" checked={embedScreenshots} onChange={e=>onEmbedScreenshots(e.target.checked)}/></label><p>节点、文字和连线保持矢量，截图以原始图片嵌入文件，离线也可查看。关闭后仅导出结构和文字，可减小文件体积。此选项保存在本机当前客户端。</p><p>在任务图中选择“完整流程”或“当前展开视图”，点击“导出 SVG”。截图读取失败会停止导出并说明原因，不生成缺图文件。</p></section></Tabs.Content><Tabs.Content forceMount className="settings-panel" value="memory" style={{display:category==='memory'?undefined:'none'}}><MemoryAdmin/></Tabs.Content><Tabs.Content forceMount className="settings-panel" value="history" style={{display:category==='history'?undefined:'none'}}>
 <section className="setting-section"><h3>历史记录</h3><p>清空对话、路线图、模型会话及其检索/自动学习内容；手动角色、技能、API与外观设置保留。执行审计独立保留，不会撤销已经发生的外部操作。</p><button className="danger" disabled={Boolean(state?.active_task)||busy} onClick={async()=>{if(!window.confirm('确定清空全部对话、路线图和模型历史及相关检索/自动学习内容吗？此操作无法从界面撤销，手动配置会保留。'))return;setBusy(true);try{await onClear();}catch(e){setNotice(String(e));}finally{setBusy(false);}}}>删除历史记录</button></section></Tabs.Content></div></Tabs.Root>{notice&&<p className="settings-notice" role="status">{notice}</p>}</dialog>;
}

function App(){
 const [embedScreenshots,setEmbedScreenshots]=useState(()=>{try{return embedPreference(localStorage.getItem(exportPreferenceKey));}catch{return true;}});
 function saveExportPreference(value:boolean){setEmbedScreenshots(value);try{localStorage.setItem(exportPreferenceKey,String(value));}catch{reportError('导出选项已应用，但无法保存在本机。');}}
 const [state,setState]=useState<State|null>(null),[error,setError]=useState(''),[sending,setSending]=useState(false);
 const [pauseRequest,setPauseRequest]=useState<{task:string,run:string}|null>(null);
 const [controllerRequest,setControllerRequest]=useState<'pause'|'resume_controller'|null>(null);
 const [showMap,setShowMap]=useState(true);
 const [timeline,setTimeline]=useState(false),[creating,setCreating]=useState(false);
 const [collapsed,setCollapsed]=useState(false),[wide,setWide]=useState(false);
 const [category,setCategory]=useState('tasks'),[folded,fold]=useState<string[]>([]);
 const [panel,setPanel]=useState<'dock'|'float'|'expand'>('dock');
 const [details,setDetails]=useState(false);
 function settings(key:string){setCategory(key);setSettingsOpen(true);}

 const [chatOpen,setChatOpen]=useState(()=>window.innerWidth>1050);
 const [chatSize,setChatSize]=useState(()=>({width:loadPaneSize('chat',364,320,window.innerWidth-24),height:loadPaneSize('height',540,300,window.innerHeight-76)}));
 const [sidebarShare,setSidebarShare]=useState(()=>loadPaneSize('tasks',19,16,50));
 const [sidebarHeight,setSidebarHeight]=useState(170);
 useEffect(()=>{try{
   localStorage.setItem('acma.studio.tasks',String(sidebarShare));
   localStorage.setItem('acma.studio.chat',String(chatSize.width));
   localStorage.setItem('acma.studio.height',String(chatSize.height));
  }catch{/* Layout remains available in memory. */}},[sidebarShare,chatSize]);
 const [stacked,setStacked]=useState(()=>window.matchMedia('(max-width: 700px)').matches);
 const workbenchRef=useRef<HTMLElement>(null);
 const sidebarRef=useRef<HTMLElement>(null);
 const chatRef=useRef<HTMLElement>(null);
 const chatButton=useRef<HTMLButtonElement>(null);
 const composerRef=useRef<HTMLTextAreaElement>(null);
 const sidebarDrag=usePointerDrag<HTMLDivElement>();
 const chatDrag=usePointerDrag<HTMLButtonElement>();
 const [drafts,setDrafts]=useState<Record<string,Draft>>({}),[uploading,setUploading]=useState(false);
 const imageInput=useRef<HTMLInputElement>(null);
 const [connectionError,setConnectionError]=useState('');
 function reportError(e:unknown){if(e instanceof ConnectionError&&!e.mutation)setConnectionError(e.message);else setError(e instanceof Error?e.message:String(e));}
 const [selection,select]=useState<{task:string,step?:string,node?:string}|null>(null),[events,setEvents]=useState<Event[]>([]),[supplement,setSupplement]=useState(false),[query,setQuery]=useState(''),[matches,setMatches]=useState<any[]|null>(null);
 const [pickedNode,setPickedNode]=useState<GraphItem|null>(null);
 const [graphFocus,setGraphFocus]=useState<GraphFocus|null>(null),[linkedMessages,setLinkedMessages]=useState<string[]>([]);
 const [linkNotice,setLinkNotice]=useState<{message:string,text:string}|null>(null);
 const navigationSerial=useRef(0),pendingMessageFocus=useRef<string|null>(null);
 const [detailTab,setDetailTab]=useState('overview'),[reasoning,setReasoning]=useState<{key:string,data:ReasoningReport|null,error:string}>({key:'',data:null,error:''});
 const searchSerial=useRef(0);
 const [historyTasks,setHistoryTasks]=useState<Task[]>([]),[olderMessages,setOlderMessages]=useState<Message[]>([]);
 const messagePane=useRef<HTMLDivElement>(null);
 const appearanceValue=useRef(defaults.appearance),appearanceWrites=useRef<Promise<unknown>>(Promise.resolve()),appearanceRevision=useRef(0);
 const [viewedTask,setViewedTask]=useState<string|null>(null),[tick,setTick]=useState(Date.now());
 const jumpTask=useRef<string|null>(null),conversation=useRef<string|null>(null);
 useEffect(()=>{const timer=setInterval(()=>setTick(Date.now()),250);return()=>clearInterval(timer);},[]);
 useEffect(()=>{
  const media=window.matchMedia('(max-width: 700px)');
  const change=(event:MediaQueryListEvent)=>setStacked(event.matches);
  media.addEventListener('change',change);
  return()=>media.removeEventListener('change',change);
 },[]);

 const [prefs,setPrefs]=useState<Preferences>(defaults),[settingsOpen,setSettingsOpen]=useState(false),[historyOpen,setHistoryOpen]=useState(false);
 useEffect(()=>{api('preferences').then((p:Preferences)=>{p={...p,appearance:{...defaults.appearance,...p.appearance}};setPrefs(p);appearanceValue.current=p.appearance;}).catch(e=>reportError(e));},[]);
 async function appearance(patch:Partial<Appearance>){const value={...appearanceValue.current,...patch};appearanceValue.current=value;setPrefs(p=>({...p,appearance:value}));const revision=++appearanceRevision.current;const operation=appearanceWrites.current.catch(()=>{}).then(()=>api('preferences',{appearance:value}));appearanceWrites.current=operation;try{const saved=await operation;if(revision===appearanceRevision.current)setPrefs({...saved,appearance:appearanceValue.current});}catch(e){reportError(e);}}
 async function saveBudget(seconds:number){await appearanceWrites.current.catch(()=>{});const saved=await api('preferences',{task_budget_seconds:seconds});setPrefs({...saved,appearance:appearanceValue.current});}
 const pendingMessages=useRef(new Map<string,{id:string,text:string,images:string}>());
 const eventCache=useRef<{task:string,rows:Event[]}>({task:'',rows:[]});
 const allTasks=useMemo(()=>[...new Map([...historyTasks,...(state?.tasks||[])].map(t=>[t.id,t])).values()].sort((a,b)=>b.created.localeCompare(a.created)),[historyTasks,state?.tasks]);
 const allMessages=useMemo(()=>[...new Map([...olderMessages,...(state?.messages||[])].map(m=>[m.id,m])).values()].sort((a,b)=>a.time.localeCompare(b.time)),[olderMessages,state?.messages]);
 const refreshRead=useRef<ReturnType<typeof coalescedRead<State>>|null>(null);
 if(!refreshRead.current)refreshRead.current=coalescedRead(()=>api('state'),value=>{setState(value);setConnectionError('');},reportError);
 async function refresh(){await refreshRead.current!();}
 useEffect(()=>{refresh();const t=setInterval(()=>{if(!document.hidden)refresh();},1000);const visible=()=>{if(!document.hidden)refresh();};document.addEventListener('visibilitychange',visible);return()=>{clearInterval(t);document.removeEventListener('visibilitychange',visible);};},[]);
 useEffect(()=>{
  if(!state)return;
  if(conversation.current&&conversation.current!==state.conversation_id){
   searchSerial.current++;setHistoryTasks([]);setOlderMessages([]);setCreating(false);setDetails(false);select(null);setViewedTask(null);setEvents([]);setMatches(null);
   eventCache.current={task:'',rows:[]};pendingMessages.current.clear();setDrafts({});setSupplement(false);
   jumpTask.current=null;navigationSerial.current++;setGraphFocus(null);setLinkedMessages([]);
   setLinkNotice(null);pendingMessageFocus.current=null;setPauseRequest(null);
  }
  conversation.current=state.conversation_id;
 },[state?.conversation_id]);
 useEffect(()=>{if(details||!chatOpen||!pendingMessageFocus.current)return;const element=[...(messagePane.current?.querySelectorAll<HTMLElement>('[data-message-id]')||[])].find(e=>e.dataset.messageId===pendingMessageFocus.current);if(element){element.scrollIntoView({block:'center',behavior:'smooth'});pendingMessageFocus.current=null;}},[allMessages,linkedMessages,chatOpen,details]);
 useEffect(()=>{if(!jumpTask.current)return;const message=[...(messagePane.current?.querySelectorAll<HTMLElement>('[data-task]')||[])].find(e=>e.dataset.task===jumpTask.current);if(message){message.scrollIntoView({block:'center',behavior:'smooth'});jumpTask.current=null;}},[allMessages]);

 useEffect(()=>{let cancelled=false;if(!selection||!['process','evidence','cost'].includes(detailTab))return;if(eventCache.current.task!==selection.task)eventCache.current={task:selection.task,rows:[]};setEvents(eventCache.current.rows);async function load(){let rows=eventCache.current.rows;while(!cancelled){const after=rows.at(-1)?.event_seq||0;const page:Event[]=await api('events?task_id='+selection!.task+'&after='+after);rows=[...rows,...page];if(!cancelled){eventCache.current={task:selection!.task,rows};setEvents(rows);}if(page.length<300)break;}}load().catch(e=>{if(!cancelled)reportError(e);});return()=>{cancelled=true;};},[selection,state?.event_seq,detailTab]);
 useEffect(()=>{if(selection&&!allTasks.some(t=>t.id===selection.task))api('tasks/'+selection.task).then(t=>setHistoryTasks(old=>[...old,t])).catch(e=>reportError(e));},[selection,allTasks]);
 useEffect(()=>{const pane=messagePane.current;if(pane&&!linkedMessages.length&&!pendingMessageFocus.current)pane.scrollTop=pane.scrollHeight;},[state?.messages.length]);
 const mapTask=creating?undefined:allTasks.find(t=>t.id===(viewedTask||state?.active_task||state?.tasks[0]?.id));
 const mapTaskId=mapTask?.id;
 useEffect(()=>{if(!viewedTask&&mapTaskId)setViewedTask(mapTaskId);},[mapTaskId,viewedTask]);
 useEffect(()=>{
  if(!mapTaskId)return;
  let cancelled=false;
  api('tasks/'+encodeURIComponent(mapTaskId)+'/messages').then((rows:Message[])=>{
   if(!cancelled)setOlderMessages(old=>[...new Map([...old,...rows].map(m=>[m.id,m])).values()]);
  }).catch(error=>{if(!cancelled)reportError(error);});
  return()=>{cancelled=true;};
 },[mapTaskId,state?.conversation_id]);
 const visibleMessages=allMessages.filter(m=>m.task_id===mapTaskId);
 const routeFor=(id:string)=>state?.event_runtime?.routes.find(r=>r.task_id===id)||allTasks.find(t=>t.id===id)?.event_route;
 const taskState=(t:Task)=>routeFor(t.id)?.state||t.state;
 const activeTask=allTasks.find(t=>t.id===state?.active_task);
 const activeRoute=state?.active_task?routeFor(state.active_task):undefined;
 const latestHandoff=state?.scheduling?.latest_handoff;
 const handoffPending=!!latestHandoff&&!['目标已接手','交接未完成','目标恢复待核对'].includes(handoffStatus(latestHandoff));
 const paused=state?.controller==='paused'||(!!state?.active_run&&state.active_run===activeRoute?.active_run&&activeRoute.state==='paused_by_user');
 const pausePending=!!(pauseRequest&&state&&pauseRequestPending(pauseRequest,state,activeRoute));
 const pausing=state?.controller==='pause_requested'||pausePending||controllerRequest==='pause';
 const resuming=state?.controller==='resume_requested'||controllerRequest==='resume_controller';
 const canControl=!!state?.worker_ready&&!connectionError&&!controllerRequest&&!pausing&&!resuming;
 const canPause=!!state?.active_run&&state.active_run===activeRoute?.active_run&&
  ['running','reporting'].includes(activeRoute?.state||'')&&state.worker_ready&&!paused&&!pausing&&!connectionError;
 useEffect(()=>{
  if(!pauseRequest||!state)return;
  if(!pausePending)setPauseRequest(null);
 },[pauseRequest,state,pausePending]);
 const supplementTarget=mapTask&&openStates.has(taskState(mapTask))?mapTask.id:undefined;
 const draftKey=supplement&&mapTaskId?mapTaskId:'new';
 const {text,images}=drafts[draftKey]||emptyDraft;
 const updateDraft=(key:string,patch:Partial<Draft>)=>setDrafts(old=>({...old,[key]:{...(old[key]||emptyDraft),...patch}}));
 function openChat(focusComposer=false){
  setChatOpen(true);
  if(focusComposer)requestAnimationFrame(()=>composerRef.current?.focus());
 }
 function closeChat(){if(welcome)return;setDetails(false);
  setChatOpen(false);
  requestAnimationFrame(()=>chatButton.current?.focus());
 }
 function startNew(){
  navigationSerial.current++;pendingMessageFocus.current=null;setGraphFocus(null);setLinkedMessages([]);
  setWide(false);setCreating(true);select(null);setSupplement(false);setDetails(false);openChat(true);
 }
 function resizeSidebar(size:number){
  if(stacked)setSidebarHeight(clampSize(size,120,420));
  else setSidebarShare(clampSize(size,16,50));
 }
 function resizeChat(width:number,height:number){
  const maxWidth=panel==='dock'&&window.innerWidth>1050?Math.floor(window.innerWidth*.39):window.innerWidth-24,maxHeight=window.innerHeight-76;
  setChatSize({width:clampSize(width,Math.min(320,maxWidth),maxWidth),height:panel==='dock'?chatSize.height:clampSize(height,Math.min(300,maxHeight),maxHeight)});
 }
 const countdown=state?.active_task&&state.budget?.expires_at?Math.max(0,Math.ceil(state.budget.expires_at-tick/1000)):null;
 const task=allTasks.find(t=>t.id===selection?.task),step=task?.milestones.find(s=>s.id===selection?.step);
 const selectionKey=selection?selection.task+':'+(selection.step||''):'';
 useEffect(()=>{let cancelled=false;if(!selection)return;const key=selection.task+':'+(selection.step||'');api('tasks/'+encodeURIComponent(selection.task)+'/reasoning'+(selection.step?'?step_id='+encodeURIComponent(selection.step):'')).then((data:ReasoningReport)=>{if(!cancelled)setReasoning({key,data,error:''});}).catch(e=>{if(!cancelled)setReasoning({key,data:null,error:e instanceof Error?e.message:String(e)});});return()=>{cancelled=true;};},[selection,state?.event_seq]);
 const detailEvents=events.filter(e=>e.task_id===selection?.task&&(!selection?.step||e.step_id===selection.step||step?.evidence_ids?.includes(e.event_id||0)));
 const pictures=task?.artifacts.filter(a=>selection?.node&&pickedNode&&['action','observation','decision','evidence'].includes(pickedNode.kind)?pickedNode.artifact_ids.includes(a.id):!selection?.step||a.step_id===selection.step)||[];
 async function attach(files:File[]){
  if(uploading||sending||!files.length)return;
  const key=draftKey, epoch=state?.conversation_id;
  setUploading(true);
  try{
   if(images.length+files.length>4)throw Error('每条消息最多4张图片');
   const additions:Draft['images']=[];
   for(const file of files){
    if(!['image/png','image/jpeg','image/webp'].includes(file.type)||file.size>8*1024*1024)throw Error('请使用8MiB以内的PNG、JPEG或WebP图片');
    const data_url=await new Promise<string>((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result));reader.onerror=()=>reject(Error('图片读取失败'));reader.readAsDataURL(file);});
    additions.push(await api('uploads',{name:file.name,data_url}));
   }
   if(epoch===conversation.current)updateDraft(key,{images:[...images,...additions]});
  }catch(e){reportError(e);}finally{setUploading(false);if(imageInput.current)imageInput.current.value='';}
 }
 async function send(){
  if((!text.trim()&&!images.length)||sending||uploading||!state||connectionError||(supplement&&!supplementTarget))return;
  const key=draftKey, epoch=state.conversation_id, serial=navigationSerial.current;
  setSending(true);setError('');
  const signature=images.map(i=>i.id).join(',');
  let request=pendingMessages.current.get(key);
  if(request?.text!==text||request?.images!==signature){
   request={id:crypto.randomUUID(),text,images:signature};
   pendingMessages.current.set(key,request);
  }
  try{
   const response=await api('messages',{text,attachments:images.map(i=>i.id),supplement,client_id:request.id,conversation_id:epoch,target_task_id:supplement?supplementTarget:undefined});
   if(conversation.current===epoch){
    updateDraft(key,emptyDraft);pendingMessages.current.delete(key);
    if(serial===navigationSerial.current){
     navigationSerial.current++;setGraphFocus(null);setLinkedMessages([]);pendingMessageFocus.current=null;
     setLinkNotice(null);setCreating(false);setTimeline(false);setShowMap(true);setQuery('');setMatches(null);setHistoryOpen(false);setViewedTask(response.task_id);select(null);
    }
   }
   await refresh();
  }catch(e){reportError(e);}finally{setSending(false);}
 }
 async function pause(){
  if(!canPause||!state?.active_task||!state.active_run)return;
  setPauseRequest({task:state.active_task,run:state.active_run});
  try{
   await api('control/pause',{target_task_id:state.active_task,run_id:state.active_run});
  }catch(e){
   if(!(e instanceof ConnectionError))setPauseRequest(null);
   reportError(e);
  }finally{await refresh();}
 }
 async function toggleController(){
  if(!state||!canControl)return;
  if(state.controller==='running'&&state.active_task){await pause();return;}
  if(!['paused','running'].includes(state.controller))return;
  const command=state.controller==='paused'?'resume_controller':'pause';
  setControllerRequest(command);
  try{await api('control/'+command,{});}
  catch(e){reportError(e);}
  finally{await refresh();setControllerRequest(null);}
 }
 async function thinking(effort:string){try{await api('settings',{adaptive:effort==='auto',enabled:effort!=='none',effort:effort==='auto'||effort==='none'?'high':effort});refresh();}catch(e){reportError(e);}}
 async function jumpToTask(id:string){setCreating(false);setDetails(false);setWide(false);setQuery('');const epoch=conversation.current,serial=++navigationSerial.current;setGraphFocus(null);setLinkedMessages([]);pendingMessageFocus.current=null;setViewedTask(id);select(null);setHistoryOpen(false);searchSerial.current++;setMatches(null);try{const [task,rows]=await Promise.all([api('tasks/'+id),api('tasks/'+id+'/messages')]);if(epoch!==conversation.current||serial!==navigationSerial.current)return;setHistoryTasks(old=>[...old.filter(t=>t.id!==id),task]);jumpTask.current=id;setOlderMessages(old=>[...old,...rows]);}catch(e){if(serial===navigationSerial.current)reportError(e);}}
 async function locateMessage(m:Message){
  const forwarded=routeFor(m.task_id)?.forwarded_to_task_id;if(forwarded)m={...m,task_id:forwarded};
  const serial=++navigationSerial.current;setLinkNotice({message:m.id,text:'正在定位关联节点…'});setHistoryOpen(false);
  try{const [g,t]:[Workflow,Task]=await Promise.all([api('tasks/'+m.task_id+'/graph'),api('tasks/'+m.task_id)]);if(serial!==navigationSerial.current)return;
   const link=messageTargets(g,m.id),ids=link.node_ids;
   setHistoryTasks(old=>[...old.filter(oldTask=>oldTask.id!==t.id),t]);setViewedTask(m.task_id);setTimeline(false);setShowMap(true);jumpTask.current=null;
   setLinkedMessages([m.id]);setGraphFocus({task_id:m.task_id,node_ids:ids,serial});select(null);setPickedNode(null);
   setLinkNotice({message:m.id,text:link?.relation==='event'?`已关联 ${ids.length} 个节点，可在图中逐个定位`:link?.relation==='outcome'?'已定位任务结果':link?.relation==='step'?'此消息关联所属步骤':'此消息没有独立操作节点，已定位任务目标'});
  }catch(e){if(serial===navigationSerial.current){setLinkNotice({message:m.id,text:'定位失败，可点击重试'});reportError(e);}}
 }
 async function locateNode(node:GraphItem){
  if(!mapTask)return;setDetails(true);setWide(false);setChatOpen(true);const serial=++navigationSerial.current;setGraphFocus(null);setPickedNode(node);setDetailTab('overview');select({task:mapTask.id,step:node.step_id||undefined,node:node.id});
  try{let ids=node.message_ids;
   if(!ids){const g:Workflow=await api('tasks/'+mapTask.id+'/graph');ids=g.message_links?.filter(l=>l.node_ids.includes(node.id)).map(l=>l.message_id)||[];}
   if(serial!==navigationSerial.current)return;
   const rows:Message[]=await api('tasks/'+mapTask.id+'/messages');if(serial!==navigationSerial.current)return;
   if(!ids.length){const original=rows.find(m=>m.role==='user');if(original){ids=[original.id];setLinkNotice({message:original.id,text:'该节点没有独立对话消息，已定位所属任务原始请求'});}}
   setOlderMessages(old=>[...old,...rows]);setLinkedMessages(ids);pendingMessageFocus.current=ids[0]||null;
  }catch(e){if(serial===navigationSerial.current)reportError(e);}
 }
 async function clearHistory(){await api('history/clear',{confirm:true});setSettingsOpen(false);setHistoryOpen(false);await refresh();}
 const canonicalRuns=new Set(events.filter(e=>e.kind==='model_usage').map(e=>e.run_id));
 const costs=detailEvents.reduce((a,e)=>{a.seconds+=e.seconds||0;const u=e.kind==='model_usage'||(!canonicalRuns.has(e.run_id)&&['model_response','task_summary'].includes(e.kind))?e.usage||{}:{};a.input+=u.input_tokens||0;a.output+=u.output_tokens||0;a.hit+=u.input_token_details?.cache_read||0;if(e.kind==='model_response')a.calls++;return a;},{seconds:0,input:0,output:0,hit:0,calls:0});
 const listTasks=[...allTasks].sort((a,b)=>{
  const rank=(t:Task)=>t.id===state?.active_task?0:['needs_review','needs_human'].includes(taskState(t))?1:openStates.has(taskState(t))?2:3;
  return rank(a)-rank(b);
 });
 const visibleTasks:Task[]=historyOpen&&matches?matches:listTasks.filter(t=>t.goal.toLowerCase().includes(query.trim().toLowerCase()));
 const buckets=['当前执行','需要关注','等待与进行中','最近结束'];
 function bucket(t:Task){
  if(t.id===state?.active_task)return 0;
  const value=taskState(t);
  if(['needs_review','needs_human','blocked','error','interrupted','budget_exhausted','failed'].includes(value))return 1;
  return openStates.has(value)?2:3;
 }
 const welcome=creating||(!mapTask&&!viewedTask&&!state?.tasks.length);
 const showDetails=!!task&&details&&!welcome;
 const showPanel=welcome||chatOpen&&!wide;
 const chooseView=(index:number)=>{setTimeline(index===2);setShowMap(index===0);};
 const goHistory=()=>{searchSerial.current++;setCollapsed(false);setHistoryOpen(!historyOpen);setMatches(null);setQuery('');};

 const timeLeft=countdown===null?'':countdown===0?'本轮到时，正在汇报':String(Math.floor(countdown/60)).padStart(2,'0')+':'+String(countdown%60).padStart(2,'0');
 const liveLabel=connectionError?'状态已过期':!state?'正在连接':!state.worker_ready?'控制器未就绪':resuming?'恢复请求中':paused?'已暂停':pausing?'暂停请求中':activeTask?'执行中':handoffPending?'交接中':'空闲';
 return <div className={'app samg-app studio '+(prefs.appearance.dark?'dark':'light')} style={{'--accent':prefs.appearance.accent} as React.CSSProperties}>
  {error&&<div className="banner" role="alert">{error}<button onClick={()=>setError('')}>关闭</button></div>}
  {connectionError&&<div className="banner" role="status">{connectionError}<button onClick={()=>refresh()}>重新连接</button></div>}
  {state?.worker_error&&<div className="banner">{state.worker_error}</div>}
  <header className="workbench-header">
   <svg width="29" height="29" viewBox="0 0 32 32" aria-hidden="true"><path fill="#709fff" d="M1 27 14 4h5L6 27z"/><path fill="#457df8" d="m11 27 10-18 10 18h-7l-4-7-4 7z"/></svg><strong className="acma-brand">ACMA</strong><h1>调度工作台</h1>
   <div className="header-live" role="status" aria-label="Agent 实时状态">
    <span className={'pill '+(liveLabel==='执行中'?'live-running':'live-wait')}>{liveLabel}</span>
    {(activeTask||activeRoute?.goal||(!paused&&handoffPending&&latestHandoff))&&
     <button disabled={!state?.active_task} onClick={()=>state?.active_task&&void jumpToTask(state.active_task)} className="header-goal" title={activeTask?.goal||activeRoute?.goal||latestHandoff?.target_goal}>
      {activeTask?.goal||activeRoute?.goal||latestHandoff?.target_goal}
     </button>}
   </div>
   {!!timeLeft&&<span className="live-budget" aria-label={'本轮剩余 '+timeLeft}>{timeLeft}</span>}
   <button className="pause-button" onClick={toggleController}
    disabled={!canControl||!(state?.controller==='paused'||(state?.controller==='running'&&(!state.active_task||canPause)))}
    aria-label={resuming?'恢复请求已发送':pausing?'暂停请求已发送':state?.controller==='paused'?'恢复控制器':state?.active_task?'暂停当前执行任务 '+(activeTask?.goal||''):'暂停控制器'}>
    {resuming?'恢复中':pausing?'暂停中':state?.controller==='paused'?'恢复':'暂停'}
   </button>
   <span className="connection" title={connectionError?'连接中断':state?'服务已连接':'正在连接'}><i className={state?.worker_ready&&!connectionError?'online':''}/><span>{connectionError?'连接中断':state?'服务已连接':'正在连接'}</span></span>
   <button className="icon-button" aria-label="切换主题" onClick={()=>appearance({dark:!prefs.appearance.dark})}>{prefs.appearance.dark?<Sun size={18}/>:<Moon size={18}/>}</button>
   <button className="icon-button settings-trigger" onClick={()=>settings('tasks')} aria-label="设置"><Gear/></button>
  </header>
  <div style={{'--list-width':sidebarShare+'%','--list-height':sidebarHeight+'px'} as React.CSSProperties} className={['studio-body',collapsed||wide?'no-list':'',wide?'focus-mode':'',welcome?'welcome':''].join(' ')}>
   {!wide&&<nav className="rail" aria-label="工作台导航">
    <button title="工作台" aria-label="工作台" aria-pressed={!historyOpen} onClick={()=>{setCollapsed(false);searchSerial.current++;setHistoryOpen(false);setQuery('');setMatches(null);}}><PanelsTopLeft/></button>
    <button title="角色与技能" aria-label="角色与技能" onClick={()=>settings('knowledge')}><Boxes/></button>
    <button title="记忆管理" aria-label="记忆管理" onClick={()=>settings('memory')}><Brain/></button>
    <button title="模型与 API" aria-label="模型与 API" onClick={()=>settings('api')}><Cpu/></button>
    <button title="历史记录" aria-label="历史记录" aria-pressed={historyOpen} onClick={goHistory}><History/></button>
    <button title="系统设置" aria-label="系统设置" onClick={()=>settings('tasks')}><Settings/></button>
   </nav>}
  <main className="workbench"  ref={workbenchRef} style={{'--sidebar-share':sidebarShare+'%','--sidebar-height':sidebarHeight+'px'} as React.CSSProperties}>
   <aside ref={sidebarRef} id="workbench-tasks" className="task-sidebar" aria-label="任务列表">
    <div className="side-heading"><h2>{historyOpen?'历史记录':'任务中心'}</h2><button className="icon-button" aria-label="折叠任务" onClick={()=>setCollapsed(true)}><PanelLeft size={17}/></button></div>
    <button className="new-task-button" onClick={startNew}>＋ 新建任务</button>
    <form className="search" onSubmit={e=>{e.preventDefault();setHistoryOpen(true);
     const serial=++searchSerial.current;
     api('history?query='+encodeURIComponent(query)).then(rows=>{if(serial===searchSerial.current)setMatches(rows)}).catch(reportError);}}><input aria-label="搜索任务" placeholder="搜索任务" value={query} onChange={e=>{searchSerial.current++;setMatches(null);setQuery(e.target.value)}}/><button title="搜索全部历史">查找</button></form>
    <TaskListScroll>
     {buckets.map((group,index)=>{
      const items=visibleTasks.filter(t=>bucket(t)===index);
      if(!items.length)return null;
      const closed=folded.includes(group);
      return <section key={group} className={'queue-group group-'+index}>
       <button className="queue-title" aria-expanded={!closed} onClick={()=>fold(closed?folded.filter(g=>g!==group):[...folded,group])}>
        {closed?<ChevronRight size={14}/>:<ChevronDown size={14}/>}{group} <small>{items.length}</small>
       </button>
       {!closed&&items.map(t=>{
      const isActive=t.id===state?.active_task;
      const routeState=taskState(t);
      const wait=state?.event_runtime?.waits.find(w=>w.task_id===t.id);
      const label=t.qq?'QQ · '+t.qq.label:isActive&&pausing?'暂停请求中':isActive&&paused?'已暂停':status(routeState);
      const note=wait?.reason||(routeState==='yielded'?'已保留进度，等待恢复':taskStep(t)?.title);
      const steps=t.milestones?.filter(m=>!['cancelled','replaced'].includes(m.status))||[];
      const finished=steps.filter(m=>['completed','verified'].includes(m.status)).length;
      return <button className="task-row"  key={t.id} aria-pressed={t.id===mapTaskId} onClick={()=>void jumpToTask(t.id)}>
       <strong>{t.goal}</strong><span className={'pill '+(isActive&&!paused&&!pausing?'live-running':'')}>{label}</span>
       {note&&<small>{note}</small>}
       {isActive&&steps.length>0&&<span className="step-meter"><progress aria-label="已完成计划步骤" value={finished} max={steps.length}/>{finished}/{steps.length} 步</span>}
      </button>;
     })}</section>})}
     {!visibleTasks.length&&<p className="workbench-empty">{historyOpen?'没有匹配任务':'暂无任务'}</p>}
    </TaskListScroll>
   </aside>
   <div className="workbench-splitter" role="separator" tabIndex={0}
    aria-label="调整任务列表和计划区域" aria-controls="workbench-tasks workbench-plan"
    aria-orientation={stacked?'horizontal':'vertical'} aria-valuenow={stacked?sidebarHeight:Math.round(sidebarShare)}
    aria-valuemin={stacked?120:16} aria-valuemax={stacked?420:50}
    {...sidebarDrag.handlers}
    onPointerDown={event=>{
     const bounds=workbenchRef.current?.getBoundingClientRect();
     const sidebar=sidebarRef.current?.getBoundingClientRect();
     if(bounds&&sidebar)sidebarDrag.begin(event,(dx,dy)=>resizeSidebar(stacked?sidebar.height+dy:(sidebar.width+dx)*100/bounds.width));
    }}
    onKeyDown={event=>{
     const directions=stacked?['ArrowUp','ArrowDown']:['ArrowLeft','ArrowRight'];
     if(!directions.includes(event.key)&&event.key!=='Home')return;
     event.preventDefault();
     const delta=event.key===directions[0]?-1:1;
     resizeSidebar(event.key==='Home'?(stacked?170:22):(stacked?sidebarHeight+delta*16:sidebarShare+delta*2));
    }}><i aria-hidden="true"/></div>
   <div className="task-workspace" id="workbench-plan">
    <header className="viewed-task">
     {collapsed&&!wide&&<button className="icon-button" aria-label="展开任务" onClick={()=>setCollapsed(false)}><PanelLeft size={18}/></button>}
     <h2>{mapTask?.goal||'新任务'}</h2>
     {mapTask&&<span className="pill">{status(taskState(mapTask))}</span>}
     <button className="icon-button canvas-max" aria-label={wide?'还原画布':'全屏画布'} onClick={()=>setWide(!wide)}>{wide?<Minimize size={18}/>:<Maximize size={18}/>}</button>
     {!wide&&<button className="icon-button" aria-label="切换对话面板" onClick={()=>chatOpen?closeChat():openChat(true)}><PanelRight size={18}/></button>}
    </header>
     <section className="plan-pane" aria-label="任务计划">
      <div className="pane-heading view-switch">
       <button aria-pressed={showMap} onClick={()=>chooseView(0)}><Network/>执行路线图</button>
       <button aria-pressed={!showMap&&!timeline} onClick={()=>chooseView(1)}><List/>步骤列表</button>
       <button aria-pressed={timeline} onClick={()=>chooseView(2)}><Clock3/>时间线</button>
      </div>
      <div className="timeline plan-content" style={{...routeBackground(prefs.appearance),'--route-bg':prefs.appearance.route_background==='auto'?'var(--bg)':prefs.appearance.route_background} as React.CSSProperties}>
       {timeline&&mapTask?<RunTimeline key={mapTask.id} id={mapTask.id} seq={state?.event_seq} onSelect={locateNode}/>:showMap&&mapTask
        ? <div className="plan-graph"><MapBoundary key={mapTask.id}><WorkflowMap appearance={prefs.appearance} embedScreenshots={embedScreenshots} task={mapTask} eventSeq={(state?.event_seq||0)+':' + (mapTask.qq?.version||'')} focus={graphFocus} selected={selection?.node||(selection?.step?'step:'+selection.step:undefined)} onSelect={locateNode}/></MapBoundary></div>
        : mapTask?.milestones.length
          ? <ol className="plan-steps">{mapTask.milestones.map((milestone,index)=><li key={milestone.id}>
             <button aria-current={taskStep(mapTask)?.id===milestone.id?'step':undefined} onClick={()=>{setDetails(true);setWide(false);openChat();setPickedNode(null);setDetailTab('overview');select({task:mapTask.id,step:milestone.id});}}>
              <span className="step-index">{['completed','verified'].includes(milestone.status)?'✓':index+1}</span>
              <span><strong>{milestone.title}</strong><small>{status(milestone.status)}</small></span>
             </button>
            </li>)}</ol>
          : <p className="workbench-empty">暂无计划步骤。</p>}

      </div>
      <div className="plan-usage"><UsageMetrics usage={state?.usage}/></div>
     </section>
   </div>
  </main>
  <section ref={chatRef} id="workbench-conversation" className={'conversation conversation-float '+(welcome?'new-center':panel)} role="dialog" aria-labelledby="workbench-chat-title" hidden={!showPanel}
   style={{'--chat-width':chatSize.width+'px','--chat-height':chatSize.height+'px'} as React.CSSProperties}
   onKeyDown={event=>{if(event.key==='Escape'){event.stopPropagation();closeChat();}}}>
   <button type="button" className="chat-resize" aria-label="调整对话窗口大小"
    {...chatDrag.handlers}
    onPointerDown={event=>{
     const rect=chatRef.current?.getBoundingClientRect();
     if(rect)chatDrag.begin(event,(dx,dy)=>resizeChat(rect.width-dx,rect.height-dy));
    }}
    onKeyDown={event=>{
     const rect=chatRef.current?.getBoundingClientRect();
     if(!rect||!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;
     event.preventDefault();
     resizeChat(rect.width+(event.key==='ArrowLeft'?24:event.key==='ArrowRight'?-24:0),
      rect.height+(event.key==='ArrowUp'?24:event.key==='ArrowDown'?-24:0));
    }} />
   <div className="pane-heading chat-heading">
    <button id="workbench-chat-title" aria-pressed={!showDetails} onClick={()=>setDetails(false)}>对话</button>
    <button aria-pressed={showDetails} disabled={!mapTask} onClick={()=>{if(!task&&mapTask){setPickedNode(null);select({task:mapTask.id,step:taskStep(mapTask)?.id});setDetailTab('overview')}setDetails(true)}}>执行详情</button><span title={mapTask?.goal}>{mapTask?.goal||'新任务'}</span>
    <button className="icon-button" aria-label={panel==='float'?'停靠对话':'浮动对话'} onClick={()=>setPanel(panel==='float'?'dock':'float')}>{panel==='float'?<Pin size={16}/>:<ArrowUpRight size={16}/>}</button>
    <button className="icon-button" aria-label="展开或还原面板" onClick={()=>setPanel(panel==='expand'?'dock':'expand')}>{panel==='expand'?<Minimize size={16}/>:<Maximize size={16}/>}</button>
    <button className="icon-button" aria-label="关闭对话" onClick={closeChat}>×</button>
   </div>
    {task&&showDetails&&<aside className="detail dock-detail" role="dialog" aria-label="里程碑详情" key={selection?.task+':'+selection?.step}>
     <div className="detail-heading"><div><span className="eyebrow">{step?.id||task.id.slice(0,13)}</span><h3>{selection?.node&&pickedNode?pickedNode.title:step?.title||task.goal}</h3></div><button className="icon-button" aria-label="关闭里程碑详情" onClick={()=>{setDetails(false);select(null)}}>×</button></div>
     <Tabs.Root value={detailTab} onValueChange={setDetailTab}><Tabs.List>{[['overview','概览'],['captures','截图'],['evidence','完成证据'],['process','过程'],['cost','成本']].map(([v,l])=><Tabs.Trigger key={v} value={v}>{l}</Tabs.Trigger>)}</Tabs.List>
      <Tabs.Content value="overview">{selection?.node&&pickedNode&&pickedNode.kind!=='milestone'&&<section className="flow-node-detail"><small>{kindLabels[pickedNode.kind]||pickedNode.kind} · {pickedNode.source}</small><p>{pickedNode.summary}</p>{pickedNode.detail&&<p>{pickedNode.detail}</p>}{pickedNode.action_id&&<p>动作 ID　{pickedNode.action_id}</p>}{pickedNode.event_id&&<small>对应证据 #{pickedNode.event_id}</small>}</section>}<span className={'pill '+(selection?.node&&pickedNode?pickedNode.status:step?.status||task.state)}>{status(selection?.node&&pickedNode?pickedNode.status:step?.status||task.state)}</span><p>{step?.completion_condition||taskSummary(task)||'按实际反馈推进，计划不等于已完成。'}</p><p>{step?.reason||task.result?.reason||task.result?.error}</p><small>开始 {new Date(task.created).toLocaleString()}{task.finished&&' · 结束 '+new Date(task.finished).toLocaleString()}</small><ReasoningPanel report={reasoning.key===selectionKey?reasoning.data:null} loading={reasoning.key!==selectionKey||!reasoning.data&&!reasoning.error} error={reasoning.key===selectionKey?reasoning.error:''}/><TaskKnowledge taskId={task.id} stepId={selection?.step} eventSeq={events.length}/></Tabs.Content>
      <Tabs.Content value="captures">{pictures.length?pictures.map(p=><a key={p.id} href={'/api/artifacts/'+p.id} target="_blank" rel="noreferrer"><img alt="里程碑截图" src={'/api/artifacts/'+p.id}/><small>{new Date(p.time).toLocaleString()} · {({milestone:'里程碑边界',recovered:'历史截图（已恢复索引）',observation:'观察截图',diagnostic:'诊断截图',completion_review:'核验截图'}[p.kind]||'任务截图')}</small></a>):<p>暂无对应截图。尚未执行或采集不可用时不会用其他时刻图片替代。</p>}</Tabs.Content>
      <Tabs.Content value="evidence"><p>{step?.reason||taskSummary(task)||'暂无结论'}</p><small>证据编号：{step?.evidence_ids?.join('、')||'未关联'}</small>{detailEvents.filter(e=>e.kind==='agent_feedback'||e.kind==='completion_check').map(e=><details key={e.event_seq}><summary>#{e.event_id||e.event_seq} {e.tool||e.kind}</summary><pre>{JSON.stringify(e.result||e,null,2)}</pre></details>)}</Tabs.Content>
      <Tabs.Content value="process">{detailEvents.map(e=><details key={e.event_seq}><summary><time>{eventTime(e.time)}</time> {e.tool||e.kind}{e.seconds!==undefined&&` · ${e.seconds}s`}</summary><pre>{JSON.stringify(e,null,2)}</pre></details>)}</Tabs.Content>
      <Tabs.Content value="cost"><div className="metrics">{[['模型调用',costs.calls],['累计秒',costs.seconds.toFixed(2)],['输入 token',costs.input],['输出 token',costs.output],['缓存命中 token',costs.hit]].map(([l,v])=><div key={l}><small>{l}</small><b>{v}</b></div>)}</div><p>只展示实际返回的计量。累计工具/推理耗时与任务总用时不同。</p></Tabs.Content>
     </Tabs.Root>
    </aside>}
      {welcome&&<div className="welcome-title"><h2>今天需要完成什么？</h2>{collapsed&&<button onClick={()=>setCollapsed(false)}>展开任务中心</button>}{creating&&allTasks.length>0&&<button onClick={()=>{setCreating(false);openChat()}}>返回工作台</button>}</div>}
      <div className="messages" ref={messagePane} hidden={showDetails||welcome}>
       {mapTask?.qq&&<QQReceipt key={mapTask.id} delivery={mapTask.qq}/>}
       {visibleMessages.map(m=><article key={m.id} data-task={m.task_id} data-message-id={m.id} className={m.role+(linkedMessages.includes(m.id)?' linked-message':'')}><div className="message-meta">{m.role==='user'?'你':'ACMA'}<time>{new Date(m.time).toLocaleTimeString()}</time></div><MessageBody text={m.text}/>{!!m.screenshots?.length&&<div className="message-images screenshot-replies">{m.screenshots.map(p=><a key={p.id} href={p.url} target="_blank" rel="noreferrer"><img src={p.url} alt="Agent screenshot"/><small>{new Date(p.time).toLocaleString()} · {p.task_id===m.task_id?"本任务截图":"历史任务截图"}</small></a>)}</div>}{!!m.attachments?.length&&<div className="message-images">{m.attachments.map(id=><a key={id} href={'/api/uploads/'+id} target="_blank" rel="noreferrer"><img src={'/api/uploads/'+id} alt="用户附图"/></a>)}</div>}<button className="text-button" onClick={()=>locateMessage(m)}>查看关联节点 ↗</button>{linkNotice?.message===m.id&&<small className="message-link-notice" role="status">{linkNotice.text}</small>}</article>)}
       {!visibleMessages.length&&<p className="workbench-empty">{mapTask?'此任务暂无对话记录。':'输入目标以开始。'}</p>}
      </div>
      <div className="composer-area" hidden={showDetails}>
       <div className="task-controls">
        <label className="supplement"><input type="checkbox" checked={supplement} disabled={!mapTaskId||sending} onChange={e=>setSupplement(e.target.checked)}/>补充所选任务</label>
        <span className="draft-target">{supplement?mapTask?.goal||'未选择任务':'新任务'}</span>
       </div>
       {supplement&&!supplementTarget&&<p className="supplement-hint">当前任务无法接收补充，草稿已保留。</p>}
       <div className="composer" onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();void attach([...e.dataTransfer.files]);}}>{!!images.length&&<div className="attachment-previews">{images.map(i=><div key={i.id}><img src={i.url} alt={i.name}/><button type="button" aria-label={"移除 "+i.name} disabled={sending} onClick={()=>updateDraft(draftKey,{images:images.filter(v=>v.id!==i.id)})}>×</button></div>)}</div>}<textarea id="task-composer" ref={composerRef} aria-label={supplement?"补充任务":"新任务消息"} readOnly={sending} onPaste={e=>{const files=[...e.clipboardData.files].filter(f=>f.type.startsWith("image/"));if(files.length){e.preventDefault();void attach(files);}}} placeholder={supplement?'补充当前任务…':'输入消息或任务，也可粘贴图片…'} value={text} onChange={e=>updateDraft(draftKey,{text:e.target.value})} onKeyDown={e=>{if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();send();}}}/><div className="composer-bottom"><input ref={imageInput} type="file" accept="image/png,image/jpeg,image/webp" multiple hidden onChange={e=>void attach([...(e.target.files||[])])}/><button type="button" onClick={()=>imageInput.current?.click()} disabled={uploading||sending||images.length>=4}>{uploading?"上传中…":"＋ 图片"}</button><small>可粘贴或拖入截图 · Ctrl + Enter 发送</small><button className="primary" onClick={send} disabled={sending||uploading||(!text.trim()&&!images.length)||!state||!!connectionError||(supplement&&!supplementTarget)}>{sending?'提交中…':'发送 ↑'}</button></div></div>
      </div>
     </section>
  </div>
  <div className="studio-status">
   <HandoffBar handoff={latestHandoff} available={!!state?.scheduling}/>
   {mapTask&&<button className="log-link" title={'查看任务日志 · '+mapTask.goal} onClick={()=>{
    navigationSerial.current++;setPickedNode(null);setWide(false);setDetails(true);
    setDetailTab('process');select({task:mapTask.id});openChat();
   }}><Activity size={15}/>运行日志</button>}

  <button hidden={welcome||wide||chatOpen} type="button" className="chat-launcher primary" ref={chatButton} aria-expanded={chatOpen} aria-controls="workbench-conversation"
   onClick={()=>openChat(true)}>打开对话</button>
  </div>
  {settingsOpen&&<SettingsDialog initialCategory={category} embedScreenshots={embedScreenshots} onEmbedScreenshots={saveExportPreference} prefs={prefs} state={state} onClose={()=>setSettingsOpen(false)} onAppearance={appearance} onThinking={thinking} onBudget={saveBudget} onClear={clearHistory}/>}
 </div>;
}
createRoot(document.getElementById('root')!).render(<App/>);
