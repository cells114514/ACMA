import React,{useEffect,useState} from 'react';
import {api} from './api';
import {graphBelongsTo,graphStatuses,kindLabels,type GraphItem,type Workflow} from './workflow';

export function loadPaneSize(key:string,fallback:number,min:number,max:number){
 try{
  const value=Number(localStorage.getItem('acma.studio.'+key));
  if(Number.isFinite(value)&&value>=min)return Math.min(max,value);
 }catch{/* Storage is optional. */}
 return fallback;
}

export function RunTimeline({id,seq,onSelect}:{id:string,seq?:number,onSelect:(item:GraphItem)=>void}){
 const [items,setItems]=useState<GraphItem[]|null>(null);
 const [error,setError]=useState('');
 useEffect(()=>{
  let stale=false;
  api('tasks/'+encodeURIComponent(id)+'/graph?full=true').then((graph:Workflow)=>{
   if(stale)return;
   if(!graphBelongsTo(graph,id)){setError('回执与当前任务不匹配。');setItems(null);return;}
   setItems(graph.nodes.filter(n=>n.event_seq!=null).sort((a,b)=>a.event_seq!-b.event_seq!));
   setError(graph.truncated?'服务只返回了部分事件。':'');
  }).catch(()=>{if(!stale)setError('时间线读取失败，已显示的记录可能过期。')});
  return()=>{stale=true};
 },[id,seq]);
 return <div className="run-timeline">
  {error&&<p role="status">{error}</p>}
  {!error&&!items?.length&&<p>{items?'暂无已记录的执行事件':'正在读取执行事件…'}</p>}
  {items?.map(n=><button key={n.id} onClick={()=>onSelect(n)}>
   <small>#{n.event_seq}　{kindLabels[n.kind]||n.kind}　{n.event_time||''}</small>
   <strong>{n.title}</strong><span>{graphStatuses[n.status]||n.status}</span>
  </button>)}
 </div>
}
