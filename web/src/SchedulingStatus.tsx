import React from 'react';
import {handoffStatus,type Handoff} from './eventControls';

export function HandoffBar({handoff, available}: {handoff?: Handoff | null; available: boolean}) {
  return <footer className="handoff-bar">
    <strong>最近交接</strong>
    {handoff
      ? <span className="handoff-target">
          <span title={handoff.source_goal || '来源任务'}>{handoff.source_goal || '来源任务'}</span>
          <b aria-label="交接给">→</b>
          <span title={handoff.target_goal}>{handoff.target_goal}</span>
          <span className="handoff-status" role="status">{handoffStatus(handoff)}</span>
        </span>
      : <span>{available ? '暂无记录' : '当前服务未提供记录'}</span>}
  </footer>;
}
