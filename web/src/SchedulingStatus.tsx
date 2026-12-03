import React from 'react';

export type Handoff = {
  source_goal_id: string | null;
  target_goal_id: string;
  source_goal: string | null;
  target_goal: string;
  phase: string;
  settled: number;
  wake_state: string | null;
  target_run_id: string | null;
  target_run_state: string | null;
  updated_at: string;
};

export function handoffStatus(handoff: Handoff) {
  if (handoff.phase === 'aborted') return '交接未完成';
  if (handoff.phase !== 'switch_committed') return '正在交接';
  if (!handoff.settled) return '等待交接确认';
  if (handoff.target_run_id) return '目标已接手';
  if (handoff.wake_state === 'ignored' || handoff.wake_state === 'failed') return '目标恢复待核对';
  return handoff.wake_state === 'claimed' || handoff.wake_state === 'handled'
    ? '已领取，等待开始'
    : '等待目标领取';
}

export function HandoffBar({handoff, available}: {handoff?: Handoff | null; available: boolean}) {
  return <footer className="handoff-bar">
    <strong>最近交接</strong>
    {handoff
      ? <span className="handoff-target">
          <span title={handoff.source_goal || '来源任务'}>{handoff.source_goal || '来源任务'}</span>
          <b aria-label="交接给">→</b>
          <span title={handoff.target_goal}>{handoff.target_goal}</span>
        </span>
      : <span>{available ? '暂无记录' : '当前服务未提供记录'}</span>}
  </footer>;
}
