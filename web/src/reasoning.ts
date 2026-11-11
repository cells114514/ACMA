export type ReasoningRequest={event_seq:number,time:string|number,turn:number|null,step_id:string|null,revision:number|null,planned_effort:string,actual_effort:string};
export type ReasoningPhase={phase:string,title:string,scope:string,planned:{effort:string,source:string,revision:number|null}[],actual:{effort:string,calls:number}[],reasons:string[],requests:ReasoningRequest[]};
export type ReasoningReport={task_id:string,step_id:string|null,phases:ReasoningPhase[],note:string};
export function effortLabel(value:string|undefined){return ({none:'关闭',low:'低',high:'高',max:'最高',inherit:'继承整体设置',unknown:'未记录'} as Record<string,string>)[value||'unknown']||'未记录';}
export function plannedLabel(phase:ReasoningPhase){return phase.planned.length?phase.planned.map(p=>effortLabel(p.effort)+'（'+p.source+(p.revision?' · 路线 '+p.revision:'')+'）').join('；'):'未记录';}
export function actualLabel(phase:ReasoningPhase){return phase.actual.length?phase.actual.map(p=>effortLabel(p.effort)+' · '+p.calls+'次请求').join('；'):'尚无请求记录';}
