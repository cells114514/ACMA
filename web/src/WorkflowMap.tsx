import React,{useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {ReactFlow,ReactFlowProvider,Handle,Position,MarkerType,Controls,applyNodeChanges,useNodesState,type NodeChange,type Node,type NodeProps,type ReactFlowInstance} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import {api} from './api';
import {Waypoints,Layers,Flag,Target,ChevronDown} from 'lucide-react';
import {compactOverview,plannedGraph,graphBelongsTo,stepColumns,type DeliveryStages,layoutOverview,defaultExpandedStep,kindLabels,graphStatuses,type Workflow,type GraphItem,type PlannedStep,type GraphFocus} from './workflow';
import {curveStroke,type RouteAppearance} from './route';
import {statusColor,nodePalette,nodeColorKey,parseNodeColors,validNodeColor} from './nodeColors';
import {makeSvg,screenshotData} from './svgExport';

type FlowNode=Node<GraphItem&Record<string,unknown>&{onExpand?:()=>void,nodeColor?:string},'trace'>;
function TraceNode({data,selected}:NodeProps<FlowNode>){
 const stateColor=statusColor(data.status),color=validNodeColor(data.nodeColor)?data.nodeColor:stateColor;
 if(data.compact){
  const Icon=data.kind==='goal'?Target:data.kind==='finish'?Flag:data.step_stats?.operations?Waypoints:Layers;
  return <div className={'compact-node '+(selected?'selected ':'')+data.status} style={{background:data.nodeColor,color:data.nodeColor?'white':undefined}} title={data.summary||data.title}>
   <Handle type="target" position={Position.Top}/>
   <Icon size={24} aria-hidden="true"/>
   <div><strong>{data.kind==='goal'?data.summary||data.title:data.title}</strong>
    <small><i style={{background:stateColor}}/>{graphStatuses[data.status]||data.status}
     {data.step_stats&&' · '+data.step_stats.operations+' 次操作'}
    </small></div>
   {data.onExpand&&<button className="nodrag nopan" title="展开步骤" aria-label={'展开步骤 '+data.title} onClick={e=>{e.stopPropagation();data.onExpand?.()}}><ChevronDown size={16}/></button>}
   <Handle type="source" position={Position.Bottom}/>
  </div>;
 }
 return <div className={'trace-node kind-'+data.kind+' state-'+data.status+(selected?' selected':'')} style={{'--trace-color':stateColor,'--trace-fill':color} as React.CSSProperties}>
  <Handle type="target" position={Position.Left}/><Handle id="evidence-in" type="target" position={Position.Top}/><Handle id="feedback-in" type="target" position={Position.Bottom} style={{left:'35%'}}/><div className="trace-node-top"><span>{kindLabels[data.kind]||data.kind}</span><small className="node-state-badge">{graphStatuses[data.status]||data.status}</small></div>
  <strong>{data.title}</strong><p>{data.summary||'等待真实执行记录'}</p>
  {data.step_label&&<div className="trace-context" title={data.step_label}>{data.step_label}{data.attempt_number?' · 尝试 '+data.attempt_number:''}</div>}
  {data.step_stats&&<><div className="trace-step-stats">{data.step_stats.operations} 次操作 · 工具累计 {data.step_stats.seconds.toFixed(1)}s</div><div className="trace-step-result" title={data.step_stats.summary}>{data.step_stats.summary}</div><button className="trace-expand nodrag nopan" onClick={e=>{e.stopPropagation();data.onExpand?.();}}>{data.expanded?'收起步骤':'展开步骤'} {data.expanded?'▴':'▾'}</button></>}
  {(data.kind==='evidence'||data.step_stats)&&!!data.artifact_ids.length&&<div className="trace-preview"><img loading="lazy" draggable={false} alt="已登记的客户机截图" src={'/api/artifacts/'+encodeURIComponent(data.artifact_ids[0])}/><span>{data.artifact_ids.length>1?data.artifact_ids.length+'张截图':'实际截图'}</span></div>}
  <div className="trace-node-foot"><span title={data.event_time?'日志记录时间；节点间距不代表耗时比例':undefined}>{data.event_time?new Date(data.event_time).toLocaleTimeString('zh-CN',{hour12:false}):data.timeline_order!==undefined?'顺序 '+data.timeline_order:data.source||'执行记录'}</span>{data.seconds!==undefined&&<span>{data.seconds.toFixed(2)}s</span>}</div><Handle type="source" position={Position.Right}/><Handle id="evidence-out" type="source" position={Position.Bottom}/><Handle id="feedback-out" type="source" position={Position.Bottom} style={{left:'65%'}}/>
 </div>;
}
const nodeTypes={trace:TraceNode};
type Props={task:{id:string,goal:string,state:string,milestones:PlannedStep[],qq?:DeliveryStages}|undefined,eventSeq:number|string,selected?:string,focus?:GraphFocus|null,appearance:RouteAppearance,embedScreenshots?:boolean,onSelect:(node:GraphItem)=>void};

function Canvas({task,eventSeq,selected,focus,appearance,embedScreenshots=true,onSelect}:Props){
 const [loaded,setLoaded]=useState<Workflow|null>(null),[error,setError]=useState(''),[mode,setMode]=useState<'overview'|'timeline'>('overview'),[follow,setFollow]=useState(true);
 const [manualStep,setManualStep]=useState<string|null>(null);
 const [colors,setColors]=useState<Record<string,string>>(()=>{try{return parseNodeColors(localStorage.getItem(nodeColorKey(task?.id||'')));}catch{return {};}});
 const [colorMenu,setColorMenu]=useState(false),[colorNotice,setColorNotice]=useState('');
 const [exporting,setExporting]=useState(false),[exportMode,setExportMode]=useState('full'),[exportNotice,setExportNotice]=useState('');
 useEffect(()=>{
  if(!exportNotice.startsWith('SVG已生成'))return;
  const timer=setTimeout(()=>setExportNotice(''),3500);
  return()=>clearTimeout(timer);
 },[exportNotice]);
 async function exportSvg(){if(!task||!layout)return;setExporting(true);setExportNotice('');try{
  const g:Workflow=exportMode==='full'?await api('tasks/'+encodeURIComponent(task.id)+'/graph?full=true'):graph!;
  if(!graphBelongsTo(g,task.id))throw Error('任务图归属不匹配，导出已取消');
  if(exportMode==='full'&&g.truncated)throw Error('服务尚不支持完整图导出，请启动新版服务，或选择当前展开视图。');
  const snapshot=exportMode==='full'?{...stepColumns(g,task.qq),auxiliaryEdges:[]}:{nodes:nodes.map(n=>({...n.data,position:{...n.position},height:n.data.compact?(n.data.step_stats?282:156):Number(n.style?.height)||156})),edges:layout.edges,auxiliaryEdges:layout.auxiliaryEdges.filter(e=>selected&&(e.source===selected||e.target===selected))};
  const images=embedScreenshots?await screenshotData(snapshot.nodes.flatMap(n=>n.artifact_ids)):{};
  const svg=makeSvg({title:task.goal,nodes:snapshot.nodes,edges:[...snapshot.edges,...snapshot.auxiliaryEdges],colors,images,embed:embedScreenshots,lineColor:appearance.route_color==='auto'?'#738399':appearance.route_color,lineWidth:appearance.route_width,lineStyle:appearance.route_style});
  const url=URL.createObjectURL(new Blob([svg],{type:'image/svg+xml;charset=utf-8'})),link=document.createElement('a');link.href=url;link.download='ACMA-'+task.id+'-'+(exportMode==='full'?'完整流程':'当前视图')+'.svg';document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);setExportNotice('SVG已生成，截图'+(embedScreenshots?'已嵌入':'未嵌入')+'。运行中任务导出的是本次读取时的记录。');
 }catch(e){setExportNotice(e instanceof Error?e.message:String(e));}finally{setExporting(false);}}
 function paint(color?:string){if(!selected||!task||color!==undefined&&!validNodeColor(color))return;
  const next={...colors};if(color)next[selected]=color;else delete next[selected];setColors(next);
  try{localStorage.setItem(nodeColorKey(task.id),JSON.stringify(next));setColorNotice('');}catch{setColorNotice('本次染色已显示，但本机存储不可用，刷新后可能丢失。');}
 }
 const columnView=useRef(false);
 columnView.current=mode==='timeline';
 function frameGraph(){
  const el=viewport.current,flow=instance.current;
  if(!el||!flow)return;
  if(!columnView.current){flow.fitView({padding:.15,maxZoom:1});return}
  const cards=flow.getNodes();
  if(!cards.length)return;
  const left=Math.min(...cards.map(n=>n.position.x)),right=Math.max(...cards.map(n=>n.position.x))+286;
  const top=Math.min(...cards.map(n=>n.position.y));
  const zoom=Math.max(el.clientWidth<520 ? .68 : .56,Math.min(1,(el.clientWidth-36)/(right-left)));
  flow.setViewport({x:Math.max(18,(el.clientWidth-(right-left)*zoom)/2)-left*zoom,y:20-top*zoom,zoom});
 }
 const viewport=useRef<HTMLDivElement>(null);
 const instance=useRef<ReactFlowInstance<FlowNode>|null>(null),initial=useRef(false),previousCount=useRef(0);
 const positionKey='acma.graph-positions.v1:'+task?.id;
 const positions=useRef<Record<string,{x:number,y:number}>>({});
 const [positionNotice,setPositionNotice]=useState('');
 useEffect(()=>{
  try{
   const stored=JSON.parse(localStorage.getItem(positionKey)||'{}');
   positions.current=Object.fromEntries(Object.entries(stored).filter(([,point])=>{
    const p=point as {x:number,y:number};
    return p&&Number.isFinite(p.x)&&Number.isFinite(p.y);
   }).slice(-5000)) as typeof positions.current;
  }catch{positions.current={};}
 },[positionKey]);
 function savePositions(){
  try{localStorage.setItem(positionKey,JSON.stringify(positions.current));setPositionNotice('')}
  catch{setPositionNotice('本次排版仅在当前页面有效。')}
 }

 const [dragging,setDragging]=useState(false),[layoutVersion,setLayoutVersion]=useState(0);
 const [nodes,setNodes]=useNodesState<FlowNode>([]);
 useEffect(()=>{
  const element=viewport.current;
  if(!element)return;
  let frame=0;
  const observer=new ResizeObserver(()=>{
   cancelAnimationFrame(frame);
   frame=requestAnimationFrame(()=>{
    if(element.clientWidth&&element.clientHeight)frameGraph();
   });
  });
  observer.observe(element);
  return()=>{observer.disconnect();cancelAnimationFrame(frame)};
 },[]);
 const appliedFocus=useRef<number|null>(null),[focusIndex,setFocusIndex]=useState(0);
 const pendingExpand=useRef<string|null>(null);
 const focusIds=useMemo(()=>new Set(focus?.task_id===task?.id?focus?.node_ids:[]),[focus,task?.id]);
 useEffect(()=>{initial.current=false;previousCount.current=0;setLoaded(null);setError('');setFollow(true);},[task?.id]);
 useEffect(()=>{let cancelled=false;if(!task)return;api('tasks/'+encodeURIComponent(task.id)+'/graph'+(mode==='timeline'?'?full=true':'')).then((g:Workflow)=>{if(!cancelled){setLoaded(g);setError('');}}).catch(e=>{if(!cancelled)setError(e instanceof Error?e.message:String(e));});return()=>{cancelled=true;};},[task?.id,eventSeq,mode]);
 const latestGraph=useMemo(()=>loaded&&task&&graphBelongsTo(loaded,task.id)?loaded:task?plannedGraph(task):null,[loaded,task]);
 const [graph,setGraph]=useState<Workflow|null>(null);
 // Freeze live graph reconciliation during a gesture. React Flow owns the
 // position/dimensions/dragging changes until the gesture finishes.
 useEffect(()=>{if(!dragging)setGraph(latestGraph);},[latestGraph,dragging]);
 const expandedStep=manualStep;
 const previousExpanded=useRef<string|null>(null);
 useEffect(()=>{if(previousExpanded.current&&expandedStep===null&&mode==='overview')pendingExpand.current='goal';previousExpanded.current=expandedStep;},[expandedStep,mode]);
 const compact=mode==='overview'&&!expandedStep;
 const scope=compact?'compact:':mode==='overview'?'overview:'+(expandedStep||'collapsed')+':':'columns-v1:';
 const columns=useMemo(()=>graph&&mode==='timeline'?stepColumns(graph,task?.qq):null,[graph,mode,task?.qq]);
 const layout=useMemo(()=>columns||(graph?(compact?compactOverview(graph):layoutOverview(graph,expandedStep)):null),[graph,columns,expandedStep,compact]);
 const stroke=curveStroke(appearance);
 useEffect(()=>{if(dragging)return;setNodes(previous=>{const byId=new Map(previous.map(n=>[n.id,n]));return layout?.nodes.map(n=>({
  ...byId.get(n.id),id:n.id,type:'trace' as const,position:positions.current[scope+n.id]||n.position,
  data:{...n,compact,nodeColor:colors[n.id],onExpand:mode==='overview'&&n.kind==='milestone'?()=>{setFollow(false);const id=expandedStep===n.id?null:n.id;pendingExpand.current=id||'goal';setManualStep(id);}:undefined},selected:selected===n.id||focusIds.has(n.id),style:{width:286,height:n.height},dragging:false,
 }))||[];});},[layout,selected,scope,expandedStep,dragging,layoutVersion,setNodes,focusIds,colors]);
 const changeNodes=useCallback((changes:NodeChange<FlowNode>[])=>{
  for(const c of changes)if(c.type==='position'&&c.position)positions.current[scope+c.id]=c.position;
  setNodes(previous=>applyNodeChanges(changes,previous));
 },[scope,setNodes]);
 const edges=useMemo(()=>{if(!layout)return [];const links=[...layout.edges,...layout.auxiliaryEdges.filter(e=>selected&&(e.source===selected||e.target===selected))];const seen=new Set<string>();return links.filter(e=>{const k=e.source+'>'+e.target;if(seen.has(k))return false;seen.add(k);return true;}).map(e=>({id:e.id,source:e.source,target:e.target,type:'default',pathOptions:{curvature:.3},label:compact||e.kind==='timeline'?'':e.label,
  sourceHandle:compact?undefined:['evidence','rejection','branch','local_flow','local_branch'].includes(e.kind)?'evidence-out':e.kind==='feedback'?'feedback-out':undefined,targetHandle:compact?undefined:['evidence','rejection','branch','local_flow'].includes(e.kind)?'evidence-in':e.kind==='feedback'?'feedback-in':undefined,
  markerEnd:{type:MarkerType.ArrowClosed,width:15,height:15,color:e.kind==='feedback'||e.kind==='rejection'?'#e78383':e.kind==='supports'?'#50b7a5':stroke.stroke},
  style:{...stroke,stroke:e.kind==='feedback'||e.kind==='rejection'?'#e78383':e.kind==='supports'?'#50b7a5':stroke.stroke,strokeDasharray:e.kind==='feedback'||e.kind==='rejection'?'5 5':e.planned?'6 6':stroke.strokeDasharray},
  labelStyle:{fill:'var(--muted)',fontSize:10},labelBgStyle:{fill:'var(--panel)'},labelBgPadding:[5,3] as [number,number],
 }));},[layout,appearance,selected,compact]);
 function center(id:string,zoom=.9){const n=nodes.find(n=>n.id===id);if(n&&instance.current)instance.current.setCenter(n.position.x+143,n.position.y+90,{zoom,duration:220});}
 useEffect(()=>{if(!pendingExpand.current)return;
  if(pendingExpand.current==='goal'){if(expandedStep===null&&nodes.some(n=>n.data.expanded))return;
   const overview=nodes.filter(n=>['goal','milestone','finish'].includes(n.data.kind));if(!overview.length||!instance.current)return;
   instance.current.fitView({nodes:overview,padding:.2,minZoom:.2,maxZoom:.9,duration:220});pendingExpand.current=null;return;}
  const header=nodes.find(n=>n.id===pendingExpand.current&&n.data.expanded);if(!header)return;
  const first=nodes.find(n=>n.data.step_id===header.data.step_id&&['decision','action','observation'].includes(n.data.kind));
  center(first?.id||header.id);pendingExpand.current=null;
 },[nodes]);
 const relatedNodes=(graph?.nodes||[]).filter(n=>focusIds.has(n.id)&&!['operation','attempt'].includes(n.kind));
 useEffect(()=>{if(!focus||focus.task_id!==task?.id||appliedFocus.current===focus.serial*1000+focusIndex)return;
  const target=relatedNodes[focusIndex]||relatedNodes[0];if(!target||!instance.current)return;
  if(mode==='overview'&&target.step_id&&expandedStep!=='step:'+target.step_id){setManualStep('step:'+target.step_id);return;}
  if(!nodes.some(n=>n.id===target.id)){if(mode==='overview'&&!target.step_id)setMode('timeline');return;}
  appliedFocus.current=focus.serial*1000+focusIndex;initial.current=true;previousCount.current=nodes.length;setFollow(false);center(target.id);
 },[focus,nodes,mode,expandedStep,focusIndex,task?.id]);
 useEffect(()=>{setFocusIndex(0);},[focus?.serial]);
 useEffect(()=>{if(!nodes.length||!instance.current)return;if(!initial.current){initial.current=true;requestAnimationFrame(frameGraph);}
  if(follow&&task?.state==='running'&&nodes.length>previousCount.current){const active=[...nodes].filter(n=>['action','observation'].includes(n.data.kind)).sort((a,b)=>(a.data.event_seq||0)-(b.data.event_seq||0)).at(-1);if(active)center(active.id);else if(compact)instance.current.fitView({padding:.15,maxZoom:1});}
  previousCount.current=nodes.length;
 },[nodes,follow,task?.state]);
 if(!task)return <div className="empty">发送一个目标，规划节点将在这里展开</div>;
 return <div className="workflow-map"><div className="workflow-caption"><div><h2>{task.goal}</h2><small>{mode==='overview'?'上方：步骤依赖总览 · 下方：单步骤时间过程 · 证据附于操作右侧':'完整时间线 · 每个步骤纵向展开'}</small></div><span className="pill">{graphStatuses[task.state]||task.state}</span></div>
  <div className="workflow-toolbar"><div className="workflow-tools"><button onClick={()=>{setFollow(false);setExportNotice('');initial.current=false;setMode(mode==='overview'?'timeline':'overview');}}>{mode==='overview'?'完整流程':'步骤总览'}</button>{mode==='overview'&&<button onClick={()=>{setFollow(false);const target=expandedStep?null:(selected&&graph?.nodes.find(n=>n.id===selected&&n.kind==='milestone')?.id||graph&&defaultExpandedStep(graph)||graph?.nodes.find(n=>n.kind==='milestone')?.id||null);
  pendingExpand.current=target||'goal';setManualStep(target);}}>{expandedStep?'折叠全部步骤':'展开当前步骤'}</button>}<button onClick={()=>instance.current?.fitView({padding:.18,duration:250})}>总览</button><button onClick={()=>{positions.current={};savePositions();initial.current=false;setLayoutVersion(v=>v+1);}}>恢复排版</button><button onClick={()=>{setFollow(true);const active=[...nodes].reverse().find(n=>n.data.kind==='finish'||['action','observation'].includes(n.data.kind));center(active?.id||'goal');}}>定位进度</button><label><input type="checkbox" checked={follow} onChange={e=>setFollow(e.target.checked)}/>跟随执行</label>{relatedNodes.length>0&&<button onClick={()=>{const i=(focusIndex+1)%relatedNodes.length;setFocusIndex(i);appliedFocus.current=null;}}>关联节点 {Math.min(focusIndex+1,relatedNodes.length)}/{relatedNodes.length} ↗</button>}</div>
  <div className="node-color-control"><button disabled={!selected} onClick={()=>setColorMenu(v=>!v)}>节点染色</button>{colorMenu&&<div className="node-color-menu"><strong>{nodes.find(n=>n.id===selected)?.data.title||'请选择一个节点'}</strong><p>绿色、红色和黄色用于正常／错误／未验证；染色不改变节点状态。</p><div role="group" aria-label="自定义节点颜色">{nodePalette.map(p=><button key={p.color} disabled={!selected} aria-label={p.name} aria-pressed={!!selected&&colors[selected]===p.color} title={p.name} style={{background:p.color}} onClick={()=>paint(p.color)}>{p.name}</button>)}</div><button disabled={!selected||!colors[selected]} onClick={()=>paint()}>恢复状态颜色</button><small>颜色仅保存在本机当前客户端，按任务独立记录。</small>{colorNotice&&<p role="status">{colorNotice}</p>}</div>}</div>
  <div className="graph-export-control"><select aria-label="SVG导出范围" value={exportMode} disabled={exporting} onChange={e=>setExportMode(e.target.value)}><option value="full">完整流程</option><option value="view">当前展开视图</option></select><button disabled={exporting||!layout?.nodes.length} onClick={exportSvg}>{exporting?'正在导出…':'导出 SVG'}</button>{exportNotice&&<p role="status">{exportNotice}</p>}</div>
  </div>
  {columns&&<div className="column-index" aria-label="流程列导航">
   <strong>共 {columns.heads.reduce((sum,h)=>sum+h.count,0)} 个动作</strong>
   {columns.heads.map(h=><button key={h.id} title={h.name} onClick={()=>{
    const n=nodes.find(n=>n.id===h.id);
    if(!n||!viewport.current)return;
    setFollow(false);
    instance.current?.setViewport({x:viewport.current.clientWidth/2-(n.position.x+143)*.92,y:18-n.position.y*.92,zoom:.92},{duration:200});
   }}>{h.name}{h.count>0?' · '+h.count:''}</button>)}
  </div>}
  <div className="workflow-canvas" ref={viewport}><ReactFlow<FlowNode> nodes={nodes} edges={edges} nodeTypes={nodeTypes} onInit={value=>{instance.current=value;if(nodes.length){requestAnimationFrame(frameGraph);initial.current=true;}}}
    onNodeClick={(_,n)=>onSelect(n.data)} onNodeDragStart={()=>{setDragging(true);setFollow(false);}} onNodeContextMenu={(event,n)=>{event.preventDefault();onSelect(n.data);setColorMenu(true)}}
    onNodeDragStop={(_,n,group)=>{
     for(const item of [...group,n])positions.current[scope+item.id]=item.position;
     savePositions();setDragging(false);
    }}
    onNodesChange={changeNodes}
    onMoveStart={event=>{if(event)setFollow(false);}} nodesDraggable nodesConnectable={false} minZoom={.12} maxZoom={1.6} panOnScroll={!!columns} zoomOnScroll={!columns} onlyRenderVisibleElements={false} proOptions={{hideAttribution:false}} aria-label="任务有向流程图"><Controls showInteractive={false} position="bottom-left"/></ReactFlow></div>
  <div className="workflow-legend"><span>{mode==='overview'?compact?'步骤依赖':'步骤卡：结果 / 操作数 / 工具耗时':'逐列查看 · 从上到下按记录顺序排列'}</span><span>证据附于对应操作</span><small>展开按钮查看过程 · 拖拽调整位置 · 消息关联自动展开所属步骤</small></div>
  {positionNotice&&<div className="workflow-notice" role="status">{positionNotice}</div>}
  {(error||graph?.truncated||layout?.cyclic||graph?.warnings?.length)?<div className="workflow-notice" role="status">{error?'执行图暂未读取，当前先显示已知计划。'+error:graph?.truncated?'仅展示最近'+graph.operation_count+'条操作，完整审计保留在过程页。':layout?.cyclic?'历史关联存在环，已保持节点可见。':graph?.warnings?.[0]}</div>:null}
 </div>;
}
export function WorkflowMap(props:Props){return <ReactFlowProvider key={props.task?.id||'empty'}><Canvas {...props}/></ReactFlowProvider>;}
