export type TaskRoute={task_id:string,state:string,version:number,goal?:string,active_run?:string,event_id?:string,forwarded_to_task_id?:string,recoverable?:boolean};
export type Handoff = {
 source_goal_id:string|null;target_goal_id:string;source_goal:string|null;target_goal:string;
 phase:string;settled:number;wake_state:string|null;target_run_id:string|null;
 target_run_state:string|null;updated_at:string;
};

export function handoffStatus(handoff: Handoff) {
 if(handoff.phase==='aborted')return '交接未完成';
 if(handoff.phase!=='switch_committed')return '正在交接';
 if(!handoff.settled)return '等待交接确认';
 if(['error','failed','needs_review','interrupted','cancelled'].includes(handoff.target_run_state||''))return '目标恢复待核对';
 if(handoff.target_run_id)return '目标已接手';
 if(['ignored','failed','expired','cancelled','superseded'].includes(handoff.wake_state||''))return '目标恢复待核对';
 return ['claimed','handled'].includes(handoff.wake_state||'')?'已领取，等待开始':'等待目标领取';
}

export function pauseRequestPending(request:{task:string,run:string},
 state:{active_task?:string,active_run?:string,controller:string},route?:TaskRoute) {
 if(state.active_task!==request.task||state.active_run!==request.run||state.controller==='paused')return false;
 return !(route?.task_id===request.task&&route.active_run===request.run&&route.state==='paused_by_user');
}

export function continuationBody(taskId:string,route:TaskRoute|undefined,requestId:string){
 if(!route||route.task_id!==taskId)throw new Error('续接目标与任务不匹配，请刷新对应任务');
 if(route.recoverable===false)throw new Error('此旧任务没有恢复快照，请先提出只读核对目标');
 if(!['waiting_continue','needs_review','waiting_event'].includes(route.state))throw new Error('该任务当前不能续接');
 return {version:route.version,request_id:requestId};
}
