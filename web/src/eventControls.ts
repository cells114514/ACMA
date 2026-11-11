export type TaskRoute={task_id:string,state:string,version:number,goal?:string,active_run?:string,event_id?:string,forwarded_to_task_id?:string,recoverable?:boolean};
export function continuationBody(taskId:string,route:TaskRoute|undefined,requestId:string){
 if(!route||route.task_id!==taskId)throw new Error('续接目标与任务不匹配，请刷新对应任务');
 if(route.recoverable===false)throw new Error('此旧任务没有恢复快照，请先提出只读核对目标');
 if(!['waiting_continue','needs_review','waiting_event'].includes(route.state))throw new Error('该任务当前不能续接');
 return {version:route.version,request_id:requestId};
}
