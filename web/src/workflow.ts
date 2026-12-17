export type GraphItem={id:string,task_id?:string,kind:string,title:string,status:string,revision:number,step_id:string|null,summary:string,source?:string,artifact_ids:string[],event_seq?:number,event_time?:string,event_id?:number,action_id?:string,seconds?:number,thinking?:string,order?:number,detail?:string,provenance?:string,attempt_group?:string,attempt_number?:number,step_label?:string,timeline_order?:number,message_ids?:string[],step_stats?:{operations:number,seconds:number,summary:string},expanded?:boolean};
export type GraphLink={id:string,source:string,target:string,kind:string,label:string,planned?:boolean};
export type MessageLink={message_id:string,node_ids:string[],relation:string};
export type GraphFocus={task_id:string,node_ids:string[],serial:number};
export type Workflow={task_id:string,nodes:GraphItem[],edges:GraphLink[],step_count:number,operation_count:number,event_seq?:number,truncated?:boolean,omitted_operations?:number,warnings?:string[],note?:string,message_links?:MessageLink[]};
export function graphBelongsTo(graph:Workflow,taskId:string){return graph.task_id===taskId&&graph.nodes.every(n=>!n.task_id||n.task_id===taskId);}
export type PlannedStep={id:string,title:string,status:string,revision:number,created_revision?:number,depends_on?:string[],completion_condition?:string,route_order?:number};
export const kindLabels:Record<string,string>={goal:'用户目标',plan:'规划',replan:'重新规划',milestone:'计划步骤',operation:'操作目标',attempt:'操作尝试',decision:'模型决策',action:'执行动作',observation:'环境观察',evidence:'证据',assessment:'步骤判断',finish:'任务结果'};
export const graphStatuses:Record<string,string>={succeeded:'执行成功',timed_out:'已超时',waiting_event:'等待事件',waiting_continue:'等待继续',paused_by_user:'用户已暂停',reporting:'正在汇报',ignored:'无需处理',pending:'待执行',running:'进行中',in_progress:'进行中',completed:'已完成',recorded:'已记录',confirmed:'已确认',observed:'已读取',unverified:'效果待核对',unknown:'结果未知',refused:'未派发 / 被拒绝',failed:'失败',blocked:'受阻',cancelled:'已取消',replaced:'旧路线',verified:'核验通过',error:'错误',needs_review:'待核验',needs_human:'需要协助',budget_exhausted:'倒计时结束',interrupted:'已中断',historical:'历史记录',stopped:'已停止'};

export function plannedGraph(task:{id:string,goal:string,milestones:PlannedStep[]}):Workflow{
 const nodes:GraphItem[]=[{id:'goal',kind:'goal',title:'用户目标',status:'recorded',revision:1,step_id:null,summary:task.goal,source:'用户请求',artifact_ids:[]}];
 for(const s of task.milestones)nodes.push({id:'step:'+s.id,kind:'milestone',title:s.title,status:s.status,revision:s.created_revision||1,step_id:s.id,summary:s.completion_condition||'',source:'模型计划',artifact_ids:[],order:s.route_order});
 const ids=new Set(nodes.map(n=>n.id)),edges:GraphLink[]=[];
 for(const s of task.milestones)for(const parent of s.depends_on?.length?s.depends_on.map(id=>'step:'+id):['goal'])if(ids.has(parent))edges.push({id:parent+'>'+s.id,source:parent,target:'step:'+s.id,kind:'dependency',label:'规划依赖',planned:true});
 return {task_id:task.id,nodes:nodes.map(n=>({...n,task_id:task.id})),edges,step_count:task.milestones.length,operation_count:0};
}

export function nodeHeight(node:GraphItem){return node.step_stats?(node.artifact_ids.length?384:282):node.kind==='evidence'&&node.artifact_ids.length?256:156;}
export const workflowSpacing={column:560,evidence:64,branch:112};

// A timeline is a presentation projection, not a claim that chronology proves
// success. Raw dependency/feedback/evidence edges remain available separately.
export function layoutWorkflow(graph:Workflow,compact=false){
 const byId=new Map(graph.nodes.map(n=>[n.id,n]));
 const steps=graph.nodes.filter(n=>n.kind==='milestone').sort((a,b)=>(a.order??0)-(b.order??0)||a.id.localeCompare(b.id));
 const stepNames=new Map(steps.map((n,i)=>[n.step_id,`步骤 ${i+1} · ${n.title}`]));
 const operations=graph.nodes.filter(n=>['action','observation'].includes(n.kind));
 const firstSeq=new Map<string,number>();
 for(const n of operations)if(n.step_id)firstSeq.set(n.step_id,Math.min(firstSeq.get(n.step_id)??Infinity,n.event_seq??n.order??Infinity));
 const candidates=graph.nodes.filter(n=>['plan','replan','decision','action','observation'].includes(n.kind));
 const originalOrder=new Map(graph.nodes.map((n,i)=>[n.id,i]));
 const time=(n:GraphItem)=>n.event_seq??n.order??originalOrder.get(n.id)??0;
 // A step header is inserted before its first actual decision/action. Later
// visits retain the step badge without moving earlier work out of time order.
 const events=[...candidates];
 for(const step of steps)if(firstSeq.has(step.step_id!))events.push({...step,event_seq:Math.min(...candidates.filter(n=>n.step_id===step.step_id).map(time),firstSeq.get(step.step_id!)!)-.5});
 events.sort((a,b)=>time(a)-time(b)||(a.kind==='decision'?0:1)-(b.kind==='decision'?0:1)||(originalOrder.get(a.id)??0)-(originalOrder.get(b.id)??0));
 const future=steps.filter(s=>!firstSeq.has(s.step_id!));
 const visible=new Map<string,GraphItem&{position:{x:number,y:number},height:number}>(),edges:GraphLink[]=[];
 let col=0,previous:string|undefined;
 const placed=(n:GraphItem,x:number,y:number)=>{visible.set(n.id,{...n,step_label:n.step_id?stepNames.get(n.step_id):undefined,position:{x,y},height:nodeHeight(n)});};
 const connect=(source:string|undefined,target:string,kind:string,label:string,planned=false)=>{if(source&&source!==target)edges.push({id:`view:${source}>${target}:${kind}`,source,target,kind,label,planned});};
 const goals=graph.nodes.filter(n=>n.kind==='goal');
 for(const goal of goals){placed(goal,col++*workflowSpacing.column,0);previous=goal.id;}
 const failed=new Set(['refused','failed','error','unknown','unverified','timed_out','cancelled','stopped']);
 const decisionFor=new Map<string,string>();
 for(const e of graph.edges)if(byId.get(e.source)?.kind==='decision'){
  if(['action','observation'].includes(byId.get(e.target)?.kind||''))decisionFor.set(e.target,e.source);
  if(byId.get(e.target)?.kind==='attempt')for(const next of graph.edges.filter(x=>x.source===e.target&&['action','observation'].includes(byId.get(x.target)?.kind||'')))decisionFor.set(next.target,e.source);
 }
 for(const n of events){
  if(compact&&!['plan','replan','milestone'].includes(n.kind))continue;
  const side=['action','observation'].includes(n.kind)&&failed.has(n.status);
  placed({...n,timeline_order:col},col++*workflowSpacing.column,side?260:0);
  if(side)connect(decisionFor.get(n.id)||previous,n.id,'branch','未推进主流程');
  else{connect(previous,n.id,'timeline','时间顺序');previous=n.id;}
 }
 const outcome=graph.nodes.find(n=>n.kind==='finish');
 if(outcome){placed(outcome,col++*workflowSpacing.column,0);connect(previous,outcome.id,'timeline','任务结束记录');}
 // Future steps are promises, not executed events; keep them on a separate
// dashed planning rail once any actual work has been recorded.
 let plannedPrevious=outcome?undefined:previous;
 for(const n of future){placed(n,col++*workflowSpacing.column,operations.length?-280:0);connect(plannedPrevious,n.id,'dependency',n.status==='pending'?'尚未执行的计划顺序':'计划顺序／未展示执行记录',true);plannedPrevious=n.id;}
 if(!compact){
  const offsets=new Map<string,number>();
  for(const n of graph.nodes.filter(n=>['evidence','assessment'].includes(n.kind))){
   const attachment=graph.edges.find(e=>e.target===n.id&&['evidence','rejection'].includes(e.kind));
   const parent=attachment?.source||(n.kind==='assessment'&&n.step_id?'step:'+n.step_id:undefined);
   const owner=parent?visible.get(parent):undefined;
   if(!owner)continue;
   const y=offsets.get(parent!)??owner.position.y+owner.height+workflowSpacing.evidence;
   placed(n,owner.position.x,y);offsets.set(parent!,y+nodeHeight(n)+workflowSpacing.evidence);
   connect(parent,n.id,n.status==='refused'?'rejection':'evidence',n.kind==='assessment'?'当前步骤判断':'所属操作证据');
  }
 }
 const auxiliaryEdges=graph.edges.filter(e=>visible.has(e.source)&&visible.has(e.target)&&['feedback','supports','decision_reference','dependency','replan'].includes(e.kind));
 return {nodes:[...visible.values()],edges,auxiliaryEdges,cyclic:false};
}

export function defaultExpandedStep(graph:Workflow){
 const steps=graph.nodes.filter(n=>n.kind==='milestone');
 const active=steps.filter(n=>['running','in_progress'].includes(n.status));
 const latest=[...graph.nodes].filter(n=>['action','observation'].includes(n.kind)).sort((a,b)=>(b.event_seq??0)-(a.event_seq??0));
 for(const n of latest){const step=active.find(s=>s.step_id===n.step_id);if(step)return step.id;}
 if(active.length)return active[0].id;
 for(const n of latest){const step=steps.find(s=>s.step_id===n.step_id&&!['completed','cancelled','replaced'].includes(s.status));if(step)return step.id;}
 return null;
}

// Overview encodes plan dependencies. Only one selected step owns the local
// chronological subflow; its length never widens the milestone overview.
export function layoutOverview(graph:Workflow,expandedId:string|null){
 const byId=new Map(graph.nodes.map(n=>[n.id,n]));
 const steps=graph.nodes.filter(n=>n.kind==='milestone').sort((a,b)=>(a.order??0)-(b.order??0));
 const ids=new Set(steps.map(s=>s.id)),parents=new Map(steps.map(s=>[s.id,new Set<string>()]));
 for(const e of graph.edges){if(e.kind!=='dependency'||!ids.has(e.target))continue;const source=byId.get(e.source);const parent=source?.kind==='milestone'?source.id:source?.step_id?'step:'+source.step_id:undefined;
  if(parent&&ids.has(parent)&&parent!==e.target)parents.get(e.target)!.add(parent);
 }
 const depths=new Map<string,number>(),remaining=new Set(ids);let cyclic=false;
 while(remaining.size){let progress=false;for(const id of [...remaining]){const p=[...parents.get(id)!];if(p.every(x=>depths.has(x))){depths.set(id,p.length?Math.max(...p.map(x=>depths.get(x)!))+1:0);remaining.delete(id);progress=true;}}
  if(!progress){cyclic=true;for(const id of remaining)depths.set(id,depths.size);break;}
 }
 const positions=new Map<string,{x:number,y:number}>(),rows=new Map<number,number>();
 for(const s of steps){const depth=depths.get(s.id)??0,row=rows.get(depth)??0;positions.set(s.id,{x:(depth+1)*430,y:row*480});rows.set(depth,row+1);}
 const nodes:(GraphItem&{position:{x:number,y:number},height:number})[]=[],edges:GraphLink[]=[];
 const put=(n:GraphItem,position:{x:number,y:number})=>nodes.push({...n,position,height:nodeHeight(n)});
 const link=(source:string,target:string,kind:string,label='',planned=false)=>edges.push({id:`overview:${source}>${target}:${kind}`,source,target,kind,label,planned});
 const goal=graph.nodes.find(n=>n.kind==='goal');if(goal)put(goal,{x:0,y:0});
 for(const s of steps){const owned=graph.nodes.filter(n=>n.step_id===s.step_id&&['action','observation'].includes(n.kind));
  const assessment=graph.nodes.find(n=>n.kind==='assessment'&&n.step_id===s.step_id);
  const pictures=[...new Set([...s.artifact_ids,...graph.nodes.filter(n=>n.step_id===s.step_id&&n.kind==='evidence').flatMap(n=>n.artifact_ids)])].reverse();
  const messageIds=[...new Set(graph.nodes.filter(n=>n.step_id===s.step_id).flatMap(n=>n.message_ids||[]))];
  put({...s,expanded:s.id===expandedId,artifact_ids:pictures,message_ids:messageIds,step_stats:{operations:owned.length,seconds:owned.reduce((sum,n)=>sum+(n.seconds||0),0),summary:assessment?.summary||'暂无独立步骤判定记录'}},positions.get(s.id)!);
  const p=[...parents.get(s.id)!];for(const parent of p)link(parent,s.id,'dependency','步骤依赖',s.status==='pending');
  if(!p.length&&goal)link(goal.id,s.id,s.revision>1?'replan':'dependency',s.revision>1?'新路线':'计划入口',s.status==='pending');
 }
 const maxDepth=Math.max(0,...depths.values());
 const outcome=graph.nodes.find(n=>n.kind==='finish');if(outcome){put(outcome,{x:(maxDepth+2)*430,y:0});
  // A terminal task record is not proof that every planned step completed.
  if(goal)link(goal.id,outcome.id,'outcome_reference','任务终态记录');
 }
 const expanded=steps.find(s=>s.id===expandedId);
 if(expanded){
  const origin=positions.get(expanded.id)!,top=Math.max(0,...nodes.map(n=>n.position.y+n.height))+150;
  const owned=graph.nodes.filter(n=>n.step_id===expanded.step_id&&['decision','action','observation'].includes(n.kind)).sort((a,b)=>(a.event_seq??a.order??0)-(b.event_seq??b.order??0)||(a.kind==='decision'?0:1)-(b.kind==='decision'?0:1));
  let previous=expanded.id;const bad=new Set(['refused','failed','error','unknown','unverified','timed_out','cancelled','stopped']);
  owned.forEach((n,index)=>{const side=['action','observation'].includes(n.kind)&&bad.has(n.status),y=top+index*340;
   put({...n,step_label:expanded.title,timeline_order:index+1},{x:origin.x+(side?370:0),y});
   link(previous,n.id,previous===expanded.id?'detail_reference':side?'local_branch':'local_flow',side?'未推进主流程':'');if(!side)previous=n.id;
   let proofY=y;
   for(const e of graph.edges.filter(e=>e.source===n.id&&['evidence','rejection'].includes(e.kind))){const proof=byId.get(e.target);if(!proof)continue;
    put(proof,{x:origin.x+(side?740:370),y:proofY});proofY+=nodeHeight(proof)+64;link(n.id,proof.id,'local_evidence','所属操作证据');}
  });
 }
 const visible=new Set(nodes.map(n=>n.id));
 const auxiliaryEdges=[...edges.filter(e=>['outcome_reference','detail_reference'].includes(e.kind)),...graph.edges.filter(e=>visible.has(e.source)&&visible.has(e.target)&&['feedback','supports','decision_reference'].includes(e.kind))];
 return {nodes,edges:edges.filter(e=>!['outcome_reference','detail_reference'].includes(e.kind)),auxiliaryEdges,cyclic};
}


// Reuse the dependency levels from the detailed layout. Parallel branches
// share a row. Do not invent a dependency on a terminal result.
export function compactOverview(graph:Workflow){
 const layout=layoutOverview(graph,null);
 const levels=[...new Set(layout.nodes.map(n=>n.position.x))].sort((a,b)=>a-b);
 const nodes=levels.flatMap((level,row)=>{
  const siblings=layout.nodes.filter(n=>n.position.x===level).sort((a,b)=>a.position.y-b.position.y);
  return siblings.map((node,index)=>({...node,height:96,position:{
   x:(index-(siblings.length-1)/2)*328,y:row*154,
  }}));
 });
 return {...layout,nodes};
}

// A column records ownership and order, never an assertion that a tool succeeded.
export type DeliveryStages={stages:{title:string,actions?:{
 action_id:string,label:string,state:string,seconds:number|null,started?:string,finished?:string,tool?:string
}[]}[]};

export function stepColumns(graph:Workflow,delivery?:DeliveryStages){
 const headers=graph.nodes.filter(n=>n.kind==='milestone').sort((a,b)=>(a.order??0)-(b.order??0));
 const steps=new Map(headers.filter(n=>n.step_id).map(n=>[n.step_id,n]));
 const unassigned=headers.find(n=>n.id==='unassigned');
 const goal=graph.nodes.find(n=>n.kind==='goal');
 const finish=graph.nodes.find(n=>n.kind==='finish');
 const qq=graph.nodes.filter(n=>/^qq:\d+$/.test(n.id)).sort((a,b)=>Number(a.id.slice(3))-Number(b.id.slice(3)));
 const intake=qq.filter(n=>graph.edges.some(e=>e.source===n.id&&e.target==='goal'));
 const columns=[...intake,goal,...headers,finish,...qq.filter(n=>!intake.includes(n))].filter((n):n is GraphItem=>!!n);
 const buckets=new Map(columns.map(n=>[n.id,[] as GraphItem[]]));
 const ordered=(n:GraphItem)=>n.event_seq??n.order??Infinity;
 const rank=(n:GraphItem)=>['operation','decision','attempt','action','observation','evidence','assessment'].indexOf(n.kind);
 const actionIds=new Set(graph.nodes.map(n=>n.action_id).filter(Boolean));
 for(const n of graph.nodes){
  if(buckets.has(n.id))continue;
  const owner=(n.step_id?steps.get(n.step_id):undefined)||
   (['plan','replan'].includes(n.kind)?goal:unassigned)||goal;
  if(owner)buckets.get(owner.id)!.push(n);
  else {columns.push(n);buckets.set(n.id,[])}
 }
 for(const header of qq){
  const actions=delivery?.stages[Number(header.id.slice(3))]?.actions||[];
  for(const [index,action] of actions.entries()){
   if(action.action_id&&actionIds.has(action.action_id))continue;
   if(action.action_id)actionIds.add(action.action_id);
   buckets.get(header.id)!.push({
    id:'qq-action:'+(action.action_id||header.id+':'+index),task_id:graph.task_id,kind:'action',
    title:action.label,status:action.state,step_id:null,revision:1,order:index,
    source:'QQ 动作账本',action_id:action.action_id,artifact_ids:[],
    summary:action.tool||action.label,detail:[action.started,action.finished].filter(Boolean).join(' · '),
    seconds:action.seconds??undefined,event_time:action.started||action.finished
   });
  }
 }
 const nodes:(GraphItem&{position:{x:number,y:number},height:number})[]=[];
 const edges:GraphLink[]=[];
 const operations=(n:GraphItem)=>n.kind==='action'||n.kind==='observation'&&!qq.includes(n);
 const heads=columns.map((header,col)=>{
  const body=buckets.get(header.id)!;
  body.sort((a,b)=>ordered(a)-ordered(b)||rank(a)-rank(b));
  const count=body.filter(operations).length;
  const name=header.kind==='milestone'&&header.step_id?'步骤 '+(headers.indexOf(header)+1)+' · '+header.title:header.title;
  let y=0,previous:GraphItem|undefined;
  for(const item of [header,...body]){
   const height=nodeHeight(item);
   const step_label=item===header?(count?count+' 个动作':undefined):name;
   nodes.push({...item,step_label,position:{x:col*358,y},height});
   if(previous){
    const refusal=item.status==='refused'&&item.kind==='evidence';
    edges.push({id:'column:'+previous.id+'>'+item.id,source:previous.id,target:item.id,
     kind:refusal?'rejection':'local_flow',label:''});
   }
   previous=item;y+=height+58;
  }
  return {id:header.id,name,count};
 });
 const keys=new Set(edges.map(e=>e.source+'>'+e.target));
 for(const e of graph.edges){
  if(buckets.has(e.source)&&buckets.has(e.target)&&e.kind==='dependency'){
   keys.add(e.source+'>'+e.target);edges.push({...e,label:''});
  }
 }
 const auxiliaryEdges=graph.edges.filter(e=>!keys.has(e.source+'>'+e.target));
 return {nodes,edges,auxiliaryEdges,cyclic:false,heads};
}
